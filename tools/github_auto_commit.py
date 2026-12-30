#!/usr/bin/env python3
"""GitHub 仓库自动同步/提交脚本。

凭据从 ~/.workbuddy/mcp.json 中读取，脚本本身不保存明文 token。
默认仓库：xiuxiuxiu775520/my-first-repo，分支 main。

用法示例：
  python github_auto_commit.py tree
  python github_auto_commit.py sync ./docs -m "更新文档"
  python github_auto_commit.py sync ./docs --dry-run
  python github_auto_commit.py sync ./src --prefix src
  python github_auto_commit.py sync ./my-folder --delete
  python github_auto_commit.py watch ./my-folder --interval 10
"""

import argparse
import base64
import hashlib
import json
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

OWNER = 'xiuxiuxiu775520'
REPO = 'my-first-repo'
BRANCH = 'main'
API = 'https://api.github.com'
TOKEN_FILE = Path.home() / '.workbuddy' / 'mcp.json'
IGNORE = {'.git', '.workbuddy', '__pycache__', '.DS_Store', 'node_modules', '.venv', 'venv'}


def get_token():
    try:
        cfg = json.loads(TOKEN_FILE.read_text(encoding='utf-8'))
        auth = cfg['mcpServers']['github']['headers']['Authorization']
    except Exception as e:
        raise RuntimeError(f'无法从 {TOKEN_FILE} 读取 GitHub 凭据: {e}')
    return auth.split(' ', 1)[1].strip() if auth.lower().startswith('bearer ') else auth.strip()


def api(method, path, data=None):
    body = json.dumps(data).encode('utf-8') if data is not None else None
    headers = {
        'Authorization': 'Bearer ' + get_token(),
        'Accept': 'application/vnd.github+json',
        'User-Agent': 'workbuddy-gh-auto-commit',
        'X-GitHub-Api-Version': '2022-11-28',
    }
    if body is not None:
        headers['Content-Type'] = 'application/json'
    req = urllib.request.Request(API + path, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            txt = r.read().decode('utf-8')
            return json.loads(txt) if txt.strip() else {}
    except urllib.error.HTTPError as e:
        raise RuntimeError(f'GitHub API {method} {path} 失败: HTTP {e.code} {e.read().decode()[:300]}')


def blob_sha(content: bytes) -> str:
    return hashlib.sha1(b'blob ' + str(len(content)).encode() + b'\x00' + content).hexdigest()


def remote_tree():
    ref = api('GET', f'/repos/{OWNER}/{REPO}/git/ref/heads/{BRANCH}')
    base_commit = ref['object']['sha']
    commit = api('GET', f'/repos/{OWNER}/{REPO}/git/commits/{base_commit}')
    tree = api('GET', f'/repos/{OWNER}/{REPO}/git/trees/{commit["tree"]["sha"]}?recursive=1')
    files = {item['path']: item['sha'] for item in tree.get('tree', []) if item['type'] == 'blob'}
    return base_commit, commit['tree']['sha'], files


def local_files(local_path, prefix=''):
    p = Path(local_path)
    if not p.exists():
        raise FileNotFoundError(f'本地路径不存在: {local_path}')
    prefix = prefix.strip('/')
    if p.is_file():
        rel = f'{prefix}/{p.name}' if prefix else p.name
        return {rel: p}
    result = {}
    for f in sorted(p.rglob('*')):
        if not f.is_file():
            continue
        parts = f.relative_to(p).parts
        if any(part in IGNORE for part in parts):
            continue
        rel = f.relative_to(p).as_posix()
        result[f'{prefix}/{rel}' if prefix else rel] = f
    return result


def print_tree(files):
    print(f'{OWNER}/{REPO}/  (分支: {BRANCH})')
    root = {}
    for path in files:
        parts = path.split('/')
        node = root
        for part in parts[:-1]:
            node = node.setdefault(part, {})
        node[parts[-1]] = None

    def render(node, indent='  '):
        for name in sorted(node, key=lambda n: (node[n] is None, n.lower())):
            child = node[name]
            if child is None:
                print(indent + name)
            else:
                print(indent + name + '/')
                render(child, indent + '  ')

    render(root)


def sync(local_path, message=None, prefix='', dry_run=False, delete=False):
    base_commit, base_tree, remote = remote_tree()
    local = local_files(local_path, prefix)

    adds, updates, deletes = [], [], []
    for rel, f in local.items():
        sha = blob_sha(f.read_bytes())
        if rel in remote:
            if remote[rel] != sha:
                updates.append(rel)
        else:
            adds.append(rel)
    if delete:
        deletes = [rel for rel in remote if rel not in local]

    print(f'检测到变更：新增 {len(adds)}，修改 {len(updates)}，删除 {len(deletes)}')
    for r in adds:
        print('  +', r)
    for r in updates:
        print('  ~', r)
    for r in deletes:
        print('  -', r)

    if not (adds or updates or deletes):
        print('无变更，无需提交。')
        return None
    if dry_run:
        print('[dry-run] 仅预览，未实际提交。')
        return None

    entries = []
    for rel in adds + updates:
        content = local[rel].read_bytes()
        blob = api('POST', f'/repos/{OWNER}/{REPO}/git/blobs', {
            'content': base64.b64encode(content).decode('ascii'),
            'encoding': 'base64',
        })
        entries.append({'path': rel, 'mode': '100644', 'type': 'blob', 'sha': blob['sha']})
    for rel in deletes:
        entries.append({'path': rel, 'mode': '100644', 'type': 'blob', 'sha': None})

    new_tree = api('POST', f'/repos/{OWNER}/{REPO}/git/trees', {
        'base_tree': base_tree,
        'tree': entries,
    })
    changed = adds + updates + deletes
    msg = message or 'Auto commit: ' + ', '.join(changed[:5]) + (' ...' if len(changed) > 5 else '')
    new_commit = api('POST', f'/repos/{OWNER}/{REPO}/git/commits', {
        'message': msg,
        'tree': new_tree['sha'],
        'parents': [base_commit],
    })
    api('PATCH', f'/repos/{OWNER}/{REPO}/git/refs/heads/{BRANCH}', {'sha': new_commit['sha']})
    print('提交成功:', new_commit['sha'][:12], '-', msg)
    print('提交链接:', new_commit['html_url'])
    return new_commit['sha']


def watch(local_path, interval=10, message=None, prefix='', delete=False):
    print(f'开始监听 {local_path}，每 {interval} 秒检查一次；按 Ctrl+C 停止。')
    last = None
    while True:
        try:
            cur = {rel: blob_sha(f.read_bytes()) for rel, f in local_files(local_path, prefix).items()}
            if last is None:
                last = cur
                print(f'已建立基线（{len(cur)} 个文件），等待改动...')
            elif cur != last:
                print('\n检测到本地改动，正在同步...')
                sync(local_path, message=message, prefix=prefix, delete=delete)
                last = cur
        except Exception as e:
            print('监听出错:', e, file=sys.stderr)
        time.sleep(interval)


def main():
    parser = argparse.ArgumentParser(description='GitHub 仓库自动同步与提交')
    sub = parser.add_subparsers(dest='cmd', required=True)

    sub.add_parser('tree', help='列出远端仓库目录树')

    p_sync = sub.add_parser('sync', help='同步本地文件或目录并自动提交')
    p_sync.add_argument('path', help='本地文件或目录路径')
    p_sync.add_argument('-m', '--message', help='提交信息（默认自动生成）')
    p_sync.add_argument('--prefix', default='', help='上传到仓库中的目录前缀，如 src')
    p_sync.add_argument('--dry-run', action='store_true', help='仅预览变更，不提交')
    p_sync.add_argument('--delete', action='store_true', help='删除远端多余文件（默认不删）')

    p_watch = sub.add_parser('watch', help='监听本地目录，改动后自动提交')
    p_watch.add_argument('path', help='本地目录路径')
    p_watch.add_argument('-i', '--interval', type=int, default=10, help='检查间隔秒数，默认 10')
    p_watch.add_argument('-m', '--message', help='提交信息')
    p_watch.add_argument('--prefix', default='', help='上传到仓库中的目录前缀')
    p_watch.add_argument('--delete', action='store_true', help='删除远端多余文件')

    args = parser.parse_args()
    if args.cmd == 'tree':
        _, _, remote = remote_tree()
        print_tree(remote)
    elif args.cmd == 'sync':
        sync(args.path, args.message, args.prefix, args.dry_run, args.delete)
    elif args.cmd == 'watch':
        watch(args.path, args.interval, args.message, args.prefix, args.delete)


if __name__ == '__main__':
    try:
        main()
    except Exception as e:
        print('错误:', e, file=sys.stderr)
        sys.exit(1)
