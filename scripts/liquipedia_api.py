#!/usr/bin/env python3
"""Read-only Liquipedia (Naraka wiki) API client for local exploration.

Follows Liquipedia's API terms:
- custom User-Agent with contact info
- gzip responses
- at most 1 request per 2 seconds (action=parse: 1 per 30 seconds)
- local response cache (default 1 hour)

Writing/editing is intentionally not supported.

Examples:
  python scripts/liquipedia_api.py siteinfo
  python scripts/liquipedia_api.py search "NBPL 2026 Autumn"
  python scripts/liquipedia_api.py page "NBPL/2026/Autumn/Trios/Finals"
  python scripts/liquipedia_api.py pages "NBPL/2026/Autumn/Trios/Finals" "NBPL/2026/Spring/Trios/Finals"
  python scripts/liquipedia_api.py category "Category:Tournaments"
  python scripts/liquipedia_api.py api action=query meta=siteinfo
"""

import argparse
import gzip
import hashlib
import html
import http.client
import json
import os
import re
import sys
import tempfile
import time
import urllib.parse
import zlib
from pathlib import Path

DEFAULT_WIKI = 'naraka'
DEFAULT_UA = 'jieStandings/1.0 (https://jiestandings.com/; 2317040021@qq.com)'
API_HOST = 'liquipedia.net'
MIN_INTERVAL = 2.0
PARSE_INTERVAL = 30.0
DEFAULT_TTL = 3600
WRITE_ACTIONS = {
    'edit', 'editsection', 'createaccount', 'clientlogin', 'login', 'logout',
    'userrights', 'delete', 'move', 'upload', 'rollback', 'block', 'protect',
    'patrol', 'review', 'import', 'emailuser', 'managetags', 'stabilize',
}


def cache_dir() -> Path:
    base = os.environ.get('LOCALAPPDATA') or tempfile.gettempdir()
    path = Path(base) / 'jiestandings_liquipedia_cache'
    path.mkdir(parents=True, exist_ok=True)
    return path


def load_state() -> dict:
    path = cache_dir() / 'state.json'
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except Exception:
        return {}


def save_state(state: dict) -> None:
    path = cache_dir() / 'state.json'
    try:
        path.write_text(json.dumps(state), encoding='utf-8')
    except Exception:
        pass


def strip_html(text: str) -> str:
    return html.unescape(re.sub(r'<[^>]*>', '', text or ''))


class LiquipediaClient:
    def __init__(self, wiki: str, user_agent: str, timeout: float, cache_ttl: int, no_cache: bool):
        self.wiki = wiki
        self.user_agent = user_agent
        self.timeout = timeout
        self.cache_ttl = cache_ttl
        self.no_cache = no_cache
        self.conn = None
        self.state = load_state()

    def close(self):
        if self.conn:
            try:
                self.conn.close()
            except Exception:
                pass
            self.conn = None

    def _cache_path(self, params: dict) -> Path:
        key = self.wiki + '?' + urllib.parse.urlencode(sorted(params.items()))
        digest = hashlib.sha256(key.encode('utf-8')).hexdigest()
        return cache_dir() / (digest + '.json')

    def _wait(self, is_parse: bool):
        now = time.time()
        wait = 0.0
        last = float(self.state.get('last_request') or 0)
        wait = max(wait, MIN_INTERVAL - (now - last))
        if is_parse:
            last_parse = float(self.state.get('last_parse') or 0)
            wait = max(wait, PARSE_INTERVAL - (now - last_parse))
        if wait > 0:
            print('（等待 %.1f 秒，遵守 Liquipedia 限流）' % wait, file=sys.stderr)
            time.sleep(wait)

    def _mark(self, is_parse: bool):
        now = time.time()
        self.state['last_request'] = now
        if is_parse:
            self.state['last_parse'] = now
        save_state(self.state)

    def _connection(self) -> http.client.HTTPSConnection:
        if not self.conn:
            self.conn = http.client.HTTPSConnection(API_HOST, timeout=self.timeout)
        return self.conn

    def api(self, params: dict, refresh: bool = False) -> dict:
        params = dict(params)
        action = params.get('action', 'query')
        if action in WRITE_ACTIONS:
            raise SystemExit('这个工具是只读的，不发送写操作：action=%s' % action)
        params.setdefault('format', 'json')
        params.setdefault('formatversion', '2')

        cache_path = self._cache_path(params)
        if not self.no_cache and not refresh and cache_path.exists():
            age = time.time() - cache_path.stat().st_mtime
            if age <= self.cache_ttl:
                try:
                    return json.loads(cache_path.read_text(encoding='utf-8'))
                except Exception:
                    pass

        is_parse = action == 'parse'
        attempts = 0
        while True:
            attempts += 1
            if attempts > 4:
                raise SystemExit('请求多次失败，已停止。')
            self._wait(is_parse)
            query = urllib.parse.urlencode(params, doseq=True)
            path = '/%s/api.php?%s' % (self.wiki, query)
            headers = {
                'User-Agent': self.user_agent,
                'Accept': 'application/json',
                'Accept-Encoding': 'gzip',
                'Connection': 'keep-alive',
            }
            try:
                conn = self._connection()
                conn.request('GET', path, headers=headers)
                resp = conn.getresponse()
                body = resp.read()
                self._mark(is_parse)
                encoding = (resp.getheader('Content-Encoding') or '').lower()
                if encoding == 'gzip':
                    body = gzip.decompress(body)
                elif encoding == 'deflate':
                    body = zlib.decompress(body)
            except (http.client.HTTPException, OSError) as exc:
                self.close()
                self._mark(is_parse)
                if attempts >= 4:
                    raise SystemExit('网络错误：%s' % exc)
                print('网络错误，重试：%s' % exc, file=sys.stderr)
                time.sleep(2)
                continue

            if resp.status in (429, 503):
                retry_after = resp.getheader('Retry-After')
                try:
                    wait = float(retry_after)
                except (TypeError, ValueError):
                    wait = MIN_INTERVAL * attempts
                wait = min(max(wait, MIN_INTERVAL), 120)
                self.close()
                print('服务器限流（HTTP %s），等待 %.0f 秒后重试。' % (resp.status, wait), file=sys.stderr)
                time.sleep(wait)
                continue
            if resp.status == 406:
                raise SystemExit('服务器要求 gzip 请求（HTTP 406）。')
            if resp.status != 200:
                snippet = body.decode('utf-8', 'replace')[:300]
                raise SystemExit('HTTP %s：%s' % (resp.status, snippet))
            text = body.decode('utf-8', 'replace')
            try:
                data = json.loads(text)
            except ValueError:
                raise SystemExit('接口返回的不是 JSON：%s' % text[:300])
            if isinstance(data, dict) and data.get('error'):
                err = data['error']
                raise SystemExit('API 错误：%s（%s）' % (err.get('info') or err.get('code'), err.get('code')))
            if not self.no_cache:
                try:
                    cache_path.write_text(json.dumps(data, ensure_ascii=False), encoding='utf-8')
                except Exception:
                    pass
            return data


def page_contents(data: dict) -> list:
    pages = (((data.get('query') or {}).get('pages')) or [])
    results = []
    for page in pages:
        revisions = page.get('revisions') or []
        content = ''
        if revisions:
            slots = revisions[0].get('slots') or {}
            main = slots.get('main') or {}
            content = main.get('content') or main.get('*') or ''
            if not content:
                content = revisions[0].get('content') or revisions[0].get('*') or ''
        results.append({
            'title': page.get('title'),
            'missing': bool(page.get('missing')),
            'timestamp': (revisions[0].get('timestamp') if revisions else None),
            'content': content,
        })
    return results


def cmd_siteinfo(client, args):
    data = client.api({'action': 'query', 'meta': 'siteinfo'}, refresh=args.refresh)
    info = ((data.get('query') or {}).get('general')) or {}
    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return 0
    print('站点：%s' % info.get('sitename'))
    print('主页：%s' % info.get('mainpage'))
    print('MediaWiki：%s / PHP %s' % (info.get('generator'), info.get('phpversion')))
    print('语言：%s' % info.get('lang'))
    return 0


def cmd_search(client, args):
    params = {
        'action': 'query', 'list': 'search', 'srsearch': args.query,
        'srlimit': min(max(1, args.limit), 50), 'srnamespace': args.namespace,
        'sroffset': max(0, args.offset),
    }
    data = client.api(params, refresh=args.refresh)
    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return 0
    search = (data.get('query') or {}).get('search') or []
    hits = ((data.get('query') or {}).get('searchinfo') or {}).get('totalhits')
    print('命中约 %s 条，显示 %d 条：' % (hits if hits is not None else '?', len(search)))
    for item in search:
        print('- %s' % item.get('title'))
        snippet = strip_html(item.get('snippet') or '')
        if snippet:
            print('    %s' % snippet[:220])
    return 0


def fetch_pages(client, titles, refresh):
    chunks = [titles[i:i + 50] for i in range(0, len(titles), 50)]
    out = []
    for chunk in chunks:
        data = client.api({
            'action': 'query', 'prop': 'revisions', 'rvslots': 'main',
            'rvprop': 'content|timestamp|comment', 'titles': '|'.join(chunk),
            'redirects': '1',
        }, refresh=refresh)
        out.extend(page_contents(data))
    return out


def cmd_page(client, args):
    titles = args.titles
    if args.out and len(titles) != 1:
        raise SystemExit('--out 只能配合单个页面使用；多个页面请用 --out-dir。')
    if args.out_dir and len(titles) == 1:
        raise SystemExit('单个页面请用 --out。')
    pages = fetch_pages(client, titles, args.refresh)
    if args.json:
        print(json.dumps(pages, ensure_ascii=False, indent=2))
        return 0
    if args.out_dir:
        out_dir = Path(args.out_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        for page in pages:
            if page['missing']:
                print('跳过不存在的页面：%s' % page['title'], file=sys.stderr)
                continue
            safe = re.sub(r'[^A-Za-z0-9._-]+', '_', page['title'] or 'page')
            path = out_dir / (safe + '.wiki')
            path.write_text(page['content'], encoding='utf-8')
            print('已保存 %s → %s' % (page['title'], path))
        return 0
    if args.out:
        if not pages:
            raise SystemExit('没有取到页面内容。')
        page = pages[0]
        if page['missing']:
            raise SystemExit('页面不存在：%s' % page['title'])
        Path(args.out).write_text(page['content'], encoding='utf-8')
        print('已保存 %s → %s' % (page['title'], args.out))
        return 0
    for index, page in enumerate(pages):
        if len(pages) > 1:
            if index:
                print()
            print('===== %s =====' % page['title'])
        if page['missing']:
            print('（页面不存在）', file=sys.stderr)
            continue
        sys.stdout.write(page['content'])
        if not page['content'].endswith('\n'):
            sys.stdout.write('\n')
    return 0


def cmd_category(client, args):
    data = client.api({
        'action': 'query', 'list': 'categorymembers',
        'cmtitle': args.category, 'cmlimit': min(max(1, args.limit), 500),
        'cmsort': 'sortkey',
    }, refresh=args.refresh)
    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return 0
    members = (data.get('query') or {}).get('categorymembers') or []
    print('%s：%d 项' % (args.category, len(members)))
    for item in members:
        print('- %s' % item.get('title'))
    return 0


def cmd_api(client, args):
    params = {}
    for pair in args.params:
        if '=' not in pair:
            raise SystemExit('参数格式应为 key=value：%s' % pair)
        key, value = pair.split('=', 1)
        params[key] = value
    data = client.api(params, refresh=args.refresh)
    print(json.dumps(data, ensure_ascii=False, indent=2))
    return 0


def add_common_flags(subparser):
    # Allow --json / --refresh / --no-cache after the subcommand as well.
    subparser.add_argument('--json', action='store_true', default=argparse.SUPPRESS, help=argparse.SUPPRESS)
    subparser.add_argument('--refresh', action='store_true', default=argparse.SUPPRESS, help=argparse.SUPPRESS)
    subparser.add_argument('--no-cache', action='store_true', default=argparse.SUPPRESS, help=argparse.SUPPRESS)


def build_parser():
    parser = argparse.ArgumentParser(description='Liquipedia（Naraka wiki）只读 API 工具')
    parser.add_argument('--wiki', default=DEFAULT_WIKI, help='wiki 代号，默认 naraka')
    parser.add_argument('--user-agent', default=os.environ.get('LIQUIPEDIA_USER_AGENT', DEFAULT_UA),
                        help='自定义 User-Agent（需包含联系方式）')
    parser.add_argument('--timeout', type=float, default=60, help='HTTP 超时秒数（Liquipedia 页面内容有时较慢）')
    parser.add_argument('--cache-ttl', type=int, default=DEFAULT_TTL, help='缓存有效期秒数，默认 3600')
    parser.add_argument('--no-cache', action='store_true', help='不读写本地缓存')
    parser.add_argument('--refresh', action='store_true', help='忽略缓存，强制请求')
    parser.add_argument('--json', action='store_true', help='输出原始 JSON')
    sub = parser.add_subparsers(dest='command', required=True)

    p = sub.add_parser('siteinfo', help='站点基本信息（连通性测试）')
    add_common_flags(p)
    p.set_defaults(func=cmd_siteinfo)

    p = sub.add_parser('search', help='搜索页面')
    p.add_argument('query')
    p.add_argument('--limit', type=int, default=10)
    p.add_argument('--offset', type=int, default=0)
    p.add_argument('--namespace', type=int, default=0)
    add_common_flags(p)
    p.set_defaults(func=cmd_search)

    p = sub.add_parser('page', help='读取一个或多个页面的 wikitext')
    p.add_argument('titles', nargs='+')
    p.add_argument('--out', help='单个页面保存到这个文件')
    p.add_argument('--out-dir', help='多个页面分别保存到这个目录')
    add_common_flags(p)
    p.set_defaults(func=cmd_page)

    p = sub.add_parser('pages', help='同 page（多个页面）')
    p.add_argument('titles', nargs='+')
    p.add_argument('--out-dir', help='多个页面分别保存到这个目录')
    add_common_flags(p)
    p.set_defaults(func=lambda client, args: cmd_page(client, _with_out(args)))

    p = sub.add_parser('category', help='列出分类成员')
    p.add_argument('category')
    p.add_argument('--limit', type=int, default=50)
    add_common_flags(p)
    p.set_defaults(func=cmd_category)

    p = sub.add_parser('api', help='只读原始 API 参数，例如 api action=query meta=siteinfo')
    p.add_argument('params', nargs='+')
    add_common_flags(p)
    p.set_defaults(func=cmd_api)
    return parser


def _with_out(args):
    if not hasattr(args, 'out'):
        args.out = None
    return args


def main():
    if hasattr(sys.stdout, 'reconfigure'):
        sys.stdout.reconfigure(encoding='utf-8')
        sys.stderr.reconfigure(encoding='utf-8')
    parser = build_parser()
    args = parser.parse_args()
    if not re.fullmatch(r'[A-Za-z0-9_-]+', args.wiki):
        raise SystemExit('wiki 代号不合法：%s' % args.wiki)
    client = LiquipediaClient(args.wiki, args.user_agent, args.timeout, args.cache_ttl, args.no_cache)
    try:
        return args.func(client, args)
    finally:
        client.close()


if __name__ == '__main__':
    sys.exit(main())
