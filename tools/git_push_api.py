#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""用 GitHub REST API 推送仓库，不需要 git 协议。

沙箱 / 公司网络里 github.com:443 常常不可达，api.github.com 也可能抖动，所以这个脚本：

  - 走 REST API，不依赖 git 客户端与 ssh；
  - 文本文件全部内联在一棵 tree 里，把调用次数压到 3~4 次；
  - 大文件（图片、音频、ZIP）才单独建 blob；
  - 每次请求都有指数退避重试，且统一走 curl。

之所以用 curl 而不是 urllib/requests：本机 HTTPS 出口是带自签 CA 的代理
（CN=zeroproxy.local），Python 的 ssl 上下文默认不认这张证书，而 curl 读系统 CA。

用法：
    export GITHUB_PUBLISH_TOKEN=...
    python3 tools/git_push_api.py --repo oc-house --branch main
    python3 tools/git_push_api.py --repo oc-house --branch main --text-only
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import subprocess
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
API = 'https://api.github.com'
UA = 'OCHouse-Publisher/1.0'

SKIP_DIRS = {'.git', '.dart_tool', 'build', '.gradle', 'dist', '__pycache__', '.idea'}
SKIP_FILES = {'local.properties', 'pack/pack.json', '.DS_Store'}
SKIP_SUFFIX = ('.pyc', '.iml', '.log', '.tmp', '.part')
SKIP_PREFIX = ('android/app/src/main/java/io/flutter/plugins/',)

INLINE_LIMIT = 256 * 1024
REQUEST_PAYLOAD_LIMIT = 8 * 1024 * 1024


def token():
    t = os.environ.get('GITHUB_PUBLISH_TOKEN') or os.environ.get('GITHUB_TOKEN')
    if not t:
        print('错误：缺少 GITHUB_PUBLISH_TOKEN', file=sys.stderr)
        sys.exit(1)
    return t.strip()


def redact(text):
    for key in ('GITHUB_PUBLISH_TOKEN', 'GITHUB_TOKEN'):
        v = os.environ.get(key)
        if v and len(v) > 8:
            text = text.replace(v, '<redacted>')
    return text


def call(method, path, body=None, timeout=90, retries=8):
    url = path if path.startswith('http') else API + path
    tmp = '/tmp/ochouse_api_%d.json' % os.getpid()
    payload_path = None
    cmd = ['curl', '-sS', '-m', str(timeout), '-o', tmp, '-w', '%{http_code}',
           '-X', method, url,
           '-H', 'Authorization: Bearer ' + token(),
           '-H', 'Accept: application/vnd.github+json',
           '-H', 'X-GitHub-Api-Version: 2022-11-28',
           '-H', 'User-Agent: ' + UA]
    if body is not None:
        payload_path = '/tmp/ochouse_payload_%d.json' % os.getpid()
        with open(payload_path, 'w', encoding='utf-8') as fp:
            json.dump(body, fp)
        cmd += ['-H', 'Content-Type: application/json', '--data-binary', '@' + payload_path]

    try:
        for attempt in range(retries):
            proc = subprocess.run(cmd, capture_output=True, text=True)
            code = (proc.stdout or '').strip()
            if code in ('200', '201', '204'):
                data = None
                if os.path.exists(tmp):
                    raw = open(tmp, encoding='utf-8').read()
                    if raw.strip():
                        try:
                            data = json.loads(raw)
                        except Exception:
                            data = {'raw': raw[:500]}
                return int(code), data
            detail = ''
            if os.path.exists(tmp):
                detail = open(tmp, encoding='utf-8', errors='replace').read()[:400]
            err = redact((proc.stderr or '') + ' ' + detail)
            if code in ('400', '401', '403', '404', '409', '422'):
                return int(code), {'error': err}
            wait = min(2 ** attempt, 20)
            print('    重试 %d/%d（HTTP %s），%ds 后再试' % (attempt + 1, retries, code or '000', wait), flush=True)
            time.sleep(wait)
        return 0, {'error': '多次重试后仍然失败'}
    finally:
        for p in (tmp, payload_path):
            if p and os.path.exists(p):
                try:
                    os.remove(p)
                except OSError:
                    pass


def collect(root, text_only=False):
    out = []
    for base, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
        for name in files:
            full = os.path.join(base, name)
            rel = os.path.relpath(full, root).replace(os.sep, '/')
            if rel in SKIP_FILES or name.endswith(SKIP_SUFFIX) or rel.startswith(SKIP_PREFIX):
                continue
            if text_only and os.path.getsize(full) > INLINE_LIMIT:
                continue
            out.append((rel, full))
    out.sort()
    return out


def is_text(path):
    try:
        with open(path, 'rb') as fp:
            head = fp.read(4096)
        if b'\x00' in head:
            return False
        head.decode('utf-8')
        return True
    except Exception:
        return False


def ensure_repo(owner, repo, dry_run):
    code, data = call('GET', '/repos/%s/%s' % (owner, repo), retries=5)
    if code == 200:
        print('  仓库已存在：%s/%s' % (owner, repo))
        return True
    if code == 404:
        if dry_run:
            print('  [dry-run] 将创建 %s/%s' % (owner, repo))
            return True
        print('  创建仓库 %s/%s' % (owner, repo))
        code, data = call('POST', '/user/repos', {
            'name': repo,
            'description': 'OC屋 — 壳 + 云资源包的 Android 应用（GPL-3.0）',
            'homepage': 'https://%s.github.io/%s/' % (owner, repo),
            'private': False,
            'has_issues': True,
            'has_wiki': False,
            'auto_init': False,
        })
        if code not in (200, 201):
            print('创建失败 HTTP %s：%s' % (code, data), file=sys.stderr)
            sys.exit(1)
        time.sleep(4)
        return True
    print('读取仓库失败 HTTP %s：%s' % (code, data), file=sys.stderr)
    sys.exit(1)


def seed_if_empty(owner, repo, branch, dry_run=False):
    """新建的仓库没有任何提交时，Git Data API 会拒绝建 blob（409 Git Repository is empty）。
    先用 Contents API 落一个初始文件，把仓库"解锁"。"""
    code, _ = call('GET', '/repos/%s/%s/git/ref/heads/%s' % (owner, repo, branch), retries=3)
    if code == 200:
        return False
    if dry_run:
        print('  [dry-run] 仓库为空，将先写一个初始提交')
        return True
    print('  仓库还是空的，先落一个初始提交')
    code, data = call('PUT', '/repos/%s/%s/contents/README.md' % (owner, repo), {
        'message': '初始化仓库',
        'content': base64.b64encode('# OC屋\n'.encode('utf-8')).decode('ascii'),
        'branch': branch,
    })
    if code not in (200, 201):
        print('初始化提交失败 HTTP %s：%s' % (code, data), file=sys.stderr)
        sys.exit(1)
    time.sleep(3)
    return True


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--owner', default=os.environ.get('OC_HOUSE_OWNER', 'chumianyi'))
    ap.add_argument('--repo', required=True)
    ap.add_argument('--branch', default='main')
    ap.add_argument('--message', default='')
    ap.add_argument('--text-only', action='store_true', help='只推小文件（跳过图片音频）')
    ap.add_argument('--dry-run', action='store_true')
    args = ap.parse_args()

    files = collect(ROOT, text_only=args.text_only)
    total = sum(os.path.getsize(p) for _, p in files)
    print('待推送 %d 个文件，%.1f MB' % (len(files), total / 1048576.0))

    ensure_repo(args.owner, args.repo, args.dry_run)
    seed_if_empty(args.owner, args.repo, args.branch, args.dry_run)
    if args.dry_run:
        for rel, full in files[:12]:
            print('   %-52s %8d' % (rel, os.path.getsize(full)))
        print('   …')
        return

    inline_nodes = []
    blob_jobs = []
    budget = 0
    for rel, full in files:
        size = os.path.getsize(full)
        if size <= INLINE_LIMIT and is_text(full):
            if budget + size > REQUEST_PAYLOAD_LIMIT:
                blob_jobs.append((rel, full))
                continue
            with open(full, encoding='utf-8') as fp:
                inline_nodes.append({'path': rel, 'mode': '100644', 'type': 'blob', 'content': fp.read()})
            budget += size
        else:
            blob_jobs.append((rel, full))

    print('→ 内联文本 %d 个（%.0f KB），单独上传 %d 个大文件'
          % (len(inline_nodes), budget / 1024.0, len(blob_jobs)))

    blob_nodes = []
    for idx, (rel, full) in enumerate(blob_jobs, 1):
        with open(full, 'rb') as fp:
            raw = fp.read()
        code, data = call('POST', '/repos/%s/%s/git/blobs' % (args.owner, args.repo), {
            'content': base64.b64encode(raw).decode('ascii'),
            'encoding': 'base64',
        })
        if code not in (200, 201):
            print('  blob 失败 %s HTTP %s：%s' % (rel, code, data), file=sys.stderr)
            sys.exit(1)
        blob_nodes.append({'path': rel, 'mode': '100644', 'type': 'blob', 'sha': data['sha']})
        print('  [%d/%d] %s' % (idx, len(blob_jobs), rel), flush=True)

    nodes = inline_nodes + blob_nodes

    base_tree = None
    parents = []
    code, ref = call('GET', '/repos/%s/%s/git/ref/heads/%s' % (args.owner, args.repo, args.branch), retries=5)
    if code == 200:
        parents = [ref['object']['sha']]
        code, base = call('GET', '/repos/%s/%s/git/commits/%s' % (args.owner, args.repo, parents[0]))
        if code == 200:
            base_tree = base['tree']['sha']

    print('→ 构建目录树（%d 个节点）' % len(nodes))
    body = {'tree': nodes}
    if base_tree:
        body['base_tree'] = base_tree
    code, tree = call('POST', '/repos/%s/%s/git/trees' % (args.owner, args.repo), body, timeout=180)
    if code not in (200, 201):
        print('建 tree 失败 HTTP %s：%s' % (code, tree), file=sys.stderr)
        sys.exit(1)

    msg = args.message or 'OC屋：同步源码 %s' % time.strftime('%Y-%m-%d %H:%M')
    code, commit = call('POST', '/repos/%s/%s/git/commits' % (args.owner, args.repo), {
        'message': msg,
        'tree': tree['sha'],
        'parents': parents,
    })
    if code not in (200, 201):
        print('建 commit 失败 HTTP %s：%s' % (code, commit), file=sys.stderr)
        sys.exit(1)

    if parents:
        code, res = call('PATCH', '/repos/%s/%s/git/refs/heads/%s' % (args.owner, args.repo, args.branch), {
            'sha': commit['sha'], 'force': True,
        })
    else:
        code, res = call('POST', '/repos/%s/%s/git/refs' % (args.owner, args.repo), {
            'ref': 'refs/heads/' + args.branch, 'sha': commit['sha'],
        })
    if code not in (200, 201):
        print('更新分支失败 HTTP %s：%s' % (code, res), file=sys.stderr)
        sys.exit(1)

    print('完成：https://github.com/%s/%s/tree/%s' % (args.owner, args.repo, args.branch))
    print('提交：%s' % commit['sha'][:10])


if __name__ == '__main__':
    main()
