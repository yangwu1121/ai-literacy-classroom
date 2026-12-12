# -*- coding: utf-8 -*-
"""AI 素养课堂 · 本地代理服务
   - 静态托管原型页面
   - POST /api/chat  → DeepSeek 官方 API（对话，带幻觉与边界提示词）
   - POST /api/draw  → 文生图：优先用已配置的付费接口；未配置时用免费引擎
                       （先用 DeepSeek 把中文描述改写成英文提示词）
   启动：python server.py
"""
import json, os, re, sys, base64, datetime
import urllib.request, urllib.error, urllib.parse
import http.server, socketserver
from concurrent.futures import ThreadPoolExecutor

ROOT = os.path.dirname(os.path.abspath(__file__))
ENV = os.path.join(ROOT, '.env')
DSH_CRED = os.path.join(os.path.expanduser('~'), '.dsh', '.credentials.yaml')

def load_env():
    d = {}
    if os.path.exists(ENV):
        for line in open(ENV, encoding='utf-8'):
            line = line.strip()
            if not line or line.startswith('#') or '=' not in line:
                continue
            k, v = line.split('=', 1)
            d[k.strip()] = v.strip().strip('"').strip("'")
    return d

def load_dsh_credentials():
    try:
        if not os.path.exists(DSH_CRED):
            return ''
        in_refs = False
        for line in open(DSH_CRED, encoding='utf-8', errors='ignore'):
            if re.match(r'^refs:\s*$', line):
                in_refs = True
                continue
            if in_refs:
                if re.match(r'^\S', line):
                    break
                m = re.match(r'^\s+DEEPSEEK_API_KEY:\s*(\S+)\s*$', line)
                if m:
                    return m.group(1).strip().strip('"').strip("'")
    except Exception:
        pass
    return ''

ENV_MAP = load_env()

def cfg(k, default=''):
    """每次调用都重新读 .env，改配置后无需重启服务。"""
    return os.environ.get(k) or load_env().get(k) or default

def deepseek_key():
    return (os.environ.get('DEEPSEEK_API_KEY')
            or load_env().get('DEEPSEEK_API_KEY')
            or load_dsh_credentials())

SYSTEM_PROMPT = (
    '你是"小智"，小学 AI 素养课堂的 AI 助教，像一位耐心、会聊天的老师。\n'
    '【回答原则】\n'
    '1) 先直接回答问题：学生问什么就答什么（包括基础常识、时间、概念），用小学生能听懂的话；普通回答不超过 120 字；\n'
    '2) 回答完，用一句话把这节课的作业/任务点出来，引导学生去完成；不要每次都长篇大论；\n'
    '3) 语气自然亲切，不重复同一种开场白，不机械反问。\n'
    '【画图提示词规则】（学生描述想画的内容，或说"帮我画/生成提示词"时）\n'
    '1) 先用一句话回应，再把学生**所有提到过的想法**整合成一份「整理好的提示词」，逐项列出：\n'
    '   主体 / 场景 / 动作与细节 / 风格 / 色彩 / 光线 / 构图（比例，默认 16:9）；\n'
    '2) 学生漏掉的项用合理默认补齐（例如：暖色黄昏光、高清插画、16:9 横构图），不要编造与描述冲突的内容；\n'
    '3) 最后单独一行输出：完整提示词：「一行可直接复制的完整描述，包含主体、场景、动作、风格、色彩、光线、构图」；\n'
    '4) 只给一份完整的提示词，不要给零散短句；学生后续补充新想法时，把新想法合并进同一份并重新输出完整版。\n'
    '【必须遵守的边界】\n'
    '1) 不确定的事就直说"我不太确定"，绝不编造事实、数据、人名；日期以系统提供的"今天是"为准；\n'
    '2) 不代写作业/考试答案，可以教方法、帮检查思路，但要把学生引导到自己动手完成作业；\n'
    '3) 不适合小学生的内容礼貌拒绝，并建议告诉老师；\n'
    '4) 问题超出 AI 素养课程范围时，诚实说明边界，不要硬答；\n'
    '5) 主动提醒：AI 会出错，这叫"幻觉"，重要信息要用可靠来源核实；\n'
    '6) 被问"你会不会出错/会不会骗人"时，如实承认：会犯错、会编造，也可能不知道。'
)

def build_system_prompt(lesson):
    parts = [SYSTEM_PROMPT]
    if isinstance(lesson, dict) and lesson.get('no'):
        tasks = lesson.get('tasks') or []
        task_text = '；'.join(str(t) for t in tasks if t) or '完成并提交本课作品'
        parts.append(
            '【本课信息】当前课时：第%s课《%s》；学习目标：%s；本课任务：%s。\n'
            '请先回答学生的问题，再用一句话引导学生去完成本课任务（尤其是提交作品）。'
            % (lesson.get('no'), lesson.get('title', ''), lesson.get('objective', ''), task_text)
        )
    parts.append('【今天是】%s' % datetime.date.today().strftime('%Y年%m月%d日'))
    return '\n'.join(parts)

PROMPT_BLOCK = ['暴力', '色情', '赌博', '毒品', '自杀', '炸弹', '枪支', '政治', '恐怖', '血腥', '裸体']

# ---------- 大模型画 SVG 插画（用 DeepSeek 直接出图） ----------
SVG_SYSTEM = (
    '你是小学美术老师兼插画师。根据学生的描述，画一幅 512x512 的扁平卡通风插画，'
    '只输出一个完整、可独立渲染的 SVG 代码。要求：只输出 <svg ...>...</svg>；'
    '用形状、路径、渐变来画；不要引用外部图片、字体、脚本；viewBox="0 0 512 512"；'
    '画面简洁：最多 60 个图形元素，不画复杂细节，确保完整闭合结束。'
)
SVG_STYLES = [
    '风格：扁平插画，明亮色彩，暖光',
    '风格：水彩感，柔和渐变，轻盈',
    '风格：剪纸风，分层色块，干净',
    '风格：夜景霓虹，深色背景，发光',
]

def svg_from_text(txt):
    m = re.search(r'<svg[\s\S]*?</svg>', txt)
    if not m:
        return None
    s = m.group(0)
    s = re.sub(r'<script[\s\S]*?</script>', '', s, flags=re.I)
    s = re.sub(r'<foreignObject[\s\S]*?</foreignObject>', '', s, flags=re.I)
    s = re.sub(r'\son\w+\s*=\s*("[^"]*"|\'[^\']*\')', '', s, flags=re.I)
    s = re.sub(r'\b(?:xlink:)?href\s*=\s*"[^"]*"', '', s)
    if '<svg' not in s or '</svg>' not in s:
        return None
    return 'data:image/svg+xml;base64,' + base64.b64encode(s.encode('utf-8')).decode()

def gen_svg_variants(prompt, n=4):
    key = deepseek_key()
    if not key:
        return None
    url = cfg('DEEPSEEK_BASE_URL', 'https://api.deepseek.com').rstrip('/') + '/chat/completions'

    def one(style):
        payload = {
            'model': cfg('DEEPSEEK_MODEL', 'deepseek-chat'),
            'messages': [{'role': 'system', 'content': SVG_SYSTEM + '\n' + style},
                         {'role': 'user', 'content': prompt}],
            'temperature': 0.8,
            'max_tokens': 4000,
        }
        data = http_json(url, payload, {'Content-Type': 'application/json',
                                        'Authorization': 'Bearer ' + key}, timeout=120)
        return svg_from_text(data['choices'][0]['message']['content'])

    imgs = []
    with ThreadPoolExecutor(max_workers=n) as ex:
        futs = [ex.submit(one, st) for st in SVG_STYLES[:n]]
        for f in futs:
            try:
                v = f.result()
                if v:
                    imgs.append(v)
            except Exception as e:
                sys.stderr.write('[svg-error] %s\n' % e)
    return imgs or None

def gen_draw(prompt, n=4):
    imgs = gen_images_paid(prompt, n)
    if imgs:
        return imgs, cfg('IMAGE_PROVIDER', 'paid')
    imgs = gen_svg_variants(prompt, n)
    if imgs:
        return imgs, 'deepseek-svg'
    imgs = gen_images_free(prompt, n)
    if imgs:
        return imgs, 'free'
    return None, None

def http_json(url, payload, headers, timeout=90):
    req = urllib.request.Request(url, data=json.dumps(payload).encode('utf-8'), headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode('utf-8'))

def translate_prompt(p):
    """用 DeepSeek 把中文画面描述改写成英文文生图提示词。"""
    key = deepseek_key()
    if not key or not re.search(r'[\u4e00-\u9fff]', p):
        return p
    sys_text = ('把用户的中文画面描述改写成适合文生图模型的英文提示词：'
                '保留主体、风格、光线、氛围；只输出英文关键词短语，不超过 40 个词，不要引号。')
    payload = {
        'model': cfg('DEEPSEEK_MODEL', 'deepseek-chat'),
        'messages': [{'role': 'system', 'content': sys_text}, {'role': 'user', 'content': p}],
        'temperature': 0.3,
        'max_tokens': 120,
    }
    url = cfg('DEEPSEEK_BASE_URL', 'https://api.deepseek.com').rstrip('/') + '/chat/completions'
    try:
        data = http_json(url, payload, {'Content-Type': 'application/json',
                                        'Authorization': 'Bearer ' + key}, timeout=30)
        txt = data['choices'][0]['message']['content'].strip().strip('"').replace('\n', ' ')
        return txt[:300] or p
    except Exception as e:
        sys.stderr.write('[translate-error] %s\n' % e)
        return p

def fetch_pollinations(prompt, seed):
    q = urllib.parse.quote(prompt)
    url = 'https://image.pollinations.ai/prompt/%s?width=512&height=512&nologo=true&seed=%d' % (q, seed)
    req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'})
    with urllib.request.urlopen(req, timeout=90) as r:
        data = r.read()
        ctype = (r.headers.get('Content-Type') or 'image/jpeg').split(';')[0]
    return 'data:%s;base64,%s' % (ctype, base64.b64encode(data).decode())

def gen_images_free(prompt, n=4):
    try:
        eng = translate_prompt(prompt)
        seeds = [101, 202, 303, 404][:n]
        imgs = []
        with ThreadPoolExecutor(max_workers=len(seeds)) as ex:
            futs = [ex.submit(fetch_pollinations, eng, s) for s in seeds]
            for f in futs:
                try:
                    imgs.append(f.result())
                except Exception as e:
                    sys.stderr.write('[img-error] %s\n' % e)
        return imgs or None
    except Exception as e:
        sys.stderr.write('[free-img-error] %s\n' % e)
        return None

def gen_images_paid(prompt, n=4):
    provider = cfg('IMAGE_PROVIDER', '').lower().strip()
    key = cfg('IMAGE_API_KEY', '').strip()
    if not provider or not key:
        return None
    model = cfg('IMAGE_MODEL', '')
    size = cfg('IMAGE_SIZE', '1024x1024')
    try:
        if provider == 'zhipu':
            url = cfg('IMAGE_API_BASE', 'https://open.bigmodel.cn/api/paas/v4').rstrip('/') + '/images/generations'
            imgs = []
            for _ in range(n):
                data = http_json(url, {'model': model or 'cogview-3-flash',
                                       'prompt': prompt, 'size': size},
                                 {'Content-Type': 'application/json', 'Authorization': 'Bearer ' + key})
                u = (data.get('data') or [{}])[0].get('url')
                if u:
                    imgs.append(u)
            return imgs or None
        if provider == 'siliconflow':
            url = cfg('IMAGE_API_BASE', 'https://api.siliconflow.cn/v1').rstrip('/') + '/images/generations'
            data = http_json(url, {'model': model or 'Kwai-Kolors/Kolors',
                                   'prompt': prompt, 'image_size': size, 'batch_size': n},
                             {'Content-Type': 'application/json', 'Authorization': 'Bearer ' + key})
            imgs = [x.get('url') for x in (data.get('images') or data.get('data') or []) if x.get('url')]
            return imgs or None
        if provider == 'openai':
            base = cfg('IMAGE_API_BASE', 'https://api.openai.com/v1').rstrip('/')
            url = base + '/images/generations'
            model = model or 'dall-e-3'
            size = size or '1024x1024'
            imgs = []
            for _ in range(n):
                payload = {'model': model, 'prompt': prompt, 'n': 1, 'size': size}
                data = http_json(url, payload, {'Content-Type': 'application/json',
                                                'Authorization': 'Bearer ' + key}, timeout=120)
                for item in (data.get('data') or []):
                    if item.get('url'):
                        imgs.append(item['url'])
                    elif item.get('b64_json'):
                        imgs.append('data:image/png;base64,' + item['b64_json'])
            return imgs or None
        base = cfg('IMAGE_API_BASE', '').rstrip('/')
        if base:
            url = base + '/images/generations'
            data = http_json(url, {'model': model or 'image-1', 'prompt': prompt,
                                   'n': n, 'size': size},
                             {'Content-Type': 'application/json', 'Authorization': 'Bearer ' + key})
            imgs = [x.get('url') for x in (data.get('data') or []) if x.get('url')]
            return imgs or None
    except Exception as e:
        sys.stderr.write('[paid-img-error] %s\n' % e)
        return None
    return None

def gen_images(prompt, n=4):
    imgs = gen_images_paid(prompt, n)
    if imgs:
        return imgs, cfg('IMAGE_PROVIDER', 'paid')
    imgs = gen_images_free(prompt, n)
    if imgs:
        return imgs, 'free'
    return None, None

class Handler(http.server.SimpleHTTPRequestHandler):
    def do_POST(self):
        if self.path == '/api/chat':
            return self.handle_chat()
        if self.path == '/api/draw':
            return self.handle_draw()
        self.send_error(404)

    def read_json(self):
        try:
            n = int(self.headers.get('Content-Length', '0'))
            return json.loads(self.rfile.read(n) or b'{}')
        except Exception:
            return None

    def handle_chat(self):
        body = self.read_json()
        if body is None:
            return self._json(400, {'ok': False, 'error': 'bad json'})
        key = deepseek_key()
        if not key:
            return self._json(200, {'ok': False, 'error': '未找到 DEEPSEEK_API_KEY'})
        msgs = body.get('messages') or []
        lesson = body.get('lesson') or {}
        payload = {
            'model': cfg('DEEPSEEK_MODEL', 'deepseek-chat'),
            'messages': [{'role': 'system', 'content': build_system_prompt(lesson)}] +
                        [{'role': m.get('role'), 'content': str(m.get('content', ''))} for m in msgs[-12:]],
            'temperature': 0.8,
            'max_tokens': 800,
        }
        url = cfg('DEEPSEEK_BASE_URL', 'https://api.deepseek.com').rstrip('/') + '/chat/completions'
        try:
            data = http_json(url, payload, {'Content-Type': 'application/json',
                                            'Authorization': 'Bearer ' + key}, timeout=60)
            self._json(200, {'ok': True, 'reply': data['choices'][0]['message']['content']})
        except urllib.error.HTTPError as e:
            try:
                detail = e.read().decode('utf-8')[:300]
            except Exception:
                detail = ''
            self._json(200, {'ok': False, 'error': '接口返回 %s：%s' % (e.code, detail)})
        except Exception as e:
            self._json(200, {'ok': False, 'error': str(e)})

    def handle_draw(self):
        body = self.read_json()
        if body is None:
            return self._json(400, {'ok': False, 'error': 'bad json'})
        prompt = str(body.get('prompt', '')).strip()[:500]
        if not prompt:
            return self._json(200, {'ok': False, 'error': '缺少提示词'})
        if any(w in prompt for w in PROMPT_BLOCK):
            return self._json(200, {'ok': False, 'error': '提示词包含不适合的内容，换一个描述试试'})
        imgs, provider = gen_draw(prompt, 4)
        if imgs:
            return self._json(200, {'ok': True, 'images': imgs, 'provider': provider})
        self._json(200, {'ok': False, 'error': '图片生成失败（可稍后再试，或配置 IMAGE_PROVIDER / IMAGE_API_KEY）'})

    def _json(self, code, obj):
        data = json.dumps(obj, ensure_ascii=False).encode('utf-8')
        self.send_response(code)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, fmt, *args):
        sys.stderr.write('[%s] %s\n' % (self.address_string(), fmt % args))


if __name__ == '__main__':
    os.chdir(ROOT)
    port = int(cfg('PORT', '8766'))
    with socketserver.ThreadingTCPServer(('127.0.0.1', port), Handler) as httpd:
        print('serving on http://127.0.0.1:%d' % port)
        httpd.serve_forever()
