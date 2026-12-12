# -*- coding: utf-8 -*-
"""把 AI 素养课堂项目上传到 GitHub（无需安装 git）。

用法：
    set GITHUB_TOKEN=github_pat_xxx
    python upload_to_github.py [--repo ai-literacy-classroom] [--private]

依赖：仅 Python 标准库。使用 GitHub Git Data API：
    blobs -> tree -> commit -> ref（支持中文文件名与大文件）。
"""
import base64
import json
import os
import sys
import time
import urllib.error
import urllib.request

API = 'https://api.github.com'
ROOT = os.path.dirname(os.path.abspath(__file__))
SKIP_DIRS = {'.git', '__pycache__', 'node_modules', '.build'}
SKIP_FILES = {'.env', '.DS_Store', 'Thumbs.db'}


def token():
    t = os.environ.get('GITHUB_TOKEN', '').strip()
    if not t:
        sys.stderr.write('请先设置环境变量 GITHUB_TOKEN（GitHub → Settings → Developer settings → Tokens）\n')
        sys.exit(1)
    return t


def call(method, path, payload=None, tok=None):
    url = API + path
    data = None
    headers = {'User-Agent': 'ai-literacy-uploader', 'Accept': 'application/vnd.github+json'}
    if tok:
        headers['Authorization'] = 'Bearer ' + tok
    if payload is not None:
        data = json.dumps(payload).encode('utf-8')
        headers['Content-Type'] = 'application/json'
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            body = r.read().decode('utf-8')
            return r.status, (json.loads(body) if body else None)
    except urllib.error.HTTPError as e:
        body = ''
        try:
            body = e.read().decode('utf-8')[:400]
        except Exception:
            pass
        return e.code, body


def collect_files():
    files = []
    for dirpath, dirnames, filenames in os.walk(ROOT):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        for name in filenames:
            if name in SKIP_FILES:
                continue
            full = os.path.join(dirpath, name)
            rel = os.path.relpath(full, ROOT).replace('\\', '/')
            files.append((rel, full))
    return sorted(files)


def main():
    tok = token()
    repo_name = 'ai-literacy-classroom'
    private = True
    args = sys.argv[1:]
    while args:
        a = args.pop(0)
        if a == '--repo' and args:
            repo_name = args.pop(0)
        elif a == '--private':
            private = True
        elif a == '--public':
            private = False

    status, user = call('GET', '/user', tok=tok)
    if status != 200:
        sys.stderr.write('读取 GitHub 账号失败：%s %s\n' % (status, user))
        sys.exit(1)
    owner = user['login']
    print('GitHub 账号：', owner)

    status, repo = call('GET', '/repos/%s/%s' % (owner, repo_name), tok=tok)
    if status == 200:
        print('仓库已存在：', repo['html_url'])
    else:
        status, repo = call('POST', '/user/repos', {
            'name': repo_name,
            'private': private,
            'description': '中小学 AI 素养教育方案与原型：PRD、进校方案、业务洽谈 PPT、可运行原型',
            'auto_init': False,
        }, tok=tok)
        if status not in (201, 200):
            sys.stderr.write('创建仓库失败：%s %s\n' % (status, repo))
            sys.exit(1)
        print('仓库已创建：', repo['html_url'])

    files = collect_files()
    print('待上传文件：%d 个' % len(files))

    # 空仓库无法创建 blob（409 Git Repository is empty），先用 Contents API 建一个初始提交
    status, commits = call('GET', '/repos/%s/%s/commits?per_page=1' % (owner, repo_name), tok=tok)
    parent = None
    if status == 200 and isinstance(commits, list) and commits:
        parent = commits[0]['sha']
    else:
        init_content = base64.b64encode(b'# init\n').decode('ascii')
        status, res = call('PUT', '/repos/%s/%s/contents/.init' % (owner, repo_name),
                           {'message': 'init empty repo', 'content': init_content}, tok=tok)
        if status not in (200, 201):
            sys.stderr.write('初始化空仓库失败：%s %s\n' % (status, res))
            sys.exit(1)
        parent = res['commit']['sha']
        print('空仓库已初始化，父提交：', parent[:8])

    tree = []
    for rel, full in files:
        with open(full, 'rb') as f:
            content = base64.b64encode(f.read()).decode('ascii')
        status, blob = call('POST', '/repos/%s/%s/git/blobs' % (owner, repo_name),
                            {'content': content, 'encoding': 'base64'}, tok=tok)
        if status not in (201, 200):
            sys.stderr.write('上传 %s 失败：%s %s\n' % (rel, status, blob))
            sys.exit(1)
        tree.append({'path': rel, 'mode': '100644', 'type': 'blob', 'sha': blob['sha']})
        print('  [ok] ' + rel)
        time.sleep(0.05)

    status, tree_res = call('POST', '/repos/%s/%s/git/trees' % (owner, repo_name),
                            {'tree': tree}, tok=tok)
    if status not in (201, 200):
        sys.stderr.write('创建 tree 失败：%s %s\n' % (status, tree_res))
        sys.exit(1)

    status, commit = call('POST', '/repos/%s/%s/git/commits' % (owner, repo_name), {
        'message': 'initial commit: AI 素养课堂 方案与原型',
        'tree': tree_res['sha'],
        'parents': [parent],
    }, tok=tok)
    if status not in (201, 200):
        sys.stderr.write('创建 commit 失败：%s %s\n' % (status, commit))
        sys.exit(1)

    status, ref = call('POST', '/repos/%s/%s/git/refs' % (owner, repo_name),
                       {'ref': 'refs/heads/main', 'sha': commit['sha']}, tok=tok)
    if status not in (201, 200):
        status, ref = call('PATCH', '/repos/%s/%s/git/refs/heads/main' % (owner, repo_name),
                           {'sha': commit['sha'], 'force': True}, tok=tok)
        if status not in (200, 201):
            sys.stderr.write('更新 main 分支失败：%s %s\n' % (status, ref))
            sys.exit(1)

    print('\n[DONE] 上传完成：%s' % repo['html_url'])


if __name__ == '__main__':
    main()
