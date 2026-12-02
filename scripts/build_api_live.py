#!/usr/bin/env python3
"""Generate api/v1 list/MVP snapshots from the public CloudBase library.

Single-event detail is served live by functions/api/v1/events/[id].js; the
list endpoints (events / mvps / index) are static snapshots because Cloudflare
Pages Functions on the Free plan only allow 10 ms CPU per request.

Run: python scripts/build_api_live.py
"""

import json
import math
import sys
import urllib.request
import uuid
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import build_api  # noqa: E402

ROOT = build_api.ROOT
OUT_DIR = build_api.OUT_DIR
EVENTS_DIR = build_api.EVENTS_DIR
SITE_URL = build_api.SITE_URL
API_VERSION = build_api.API_VERSION

ENV_ID = 'naraka-standings-d4eaz76c7a10f42'
REGION = 'ap-shanghai'
CB_BASE = f'https://{ENV_ID}.{REGION}.tcb-api.tencentcloudapi.com'
SDK_VERSION = '@cloudbase/js-sdk/2.28.6'
DEVICE_ID = '6f1c0a2d8e3b4f5a9c7d0e1f2a3b4c5d'


def post_json(url, body, headers, timeout=40):
    data = body.encode('utf-8') if isinstance(body, str) else body
    req = urllib.request.Request(url, data=data, method='POST', headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as res:
        return json.loads(res.read().decode('utf-8'))


def sign_in():
    headers = {
        'Content-Type': 'text/plain;charset=UTF-8',
        'x-request-id': uuid.uuid4().hex,
        'x-device-id': DEVICE_ID,
        'X-SDK-Version': SDK_VERSION,
        'Origin': SITE_URL,
        'Referer': SITE_URL + '/',
    }
    data = post_json(f'{CB_BASE}/auth/v1/signin/anonymously?client_id={ENV_ID}', '{}', headers)
    token = data.get('access_token')
    if not token:
        raise RuntimeError('CloudBase anonymous sign-in returned no token')
    return token


def cb_query(token, collection, payload):
    body = {
        'action': 'database.queryDocument',
        'dataVersion': '2020-01-10',
        'env': ENV_ID,
        'collectionName': collection,
        **payload,
        'access_token': token,
    }
    headers = {
        'Content-Type': 'application/json;charset=UTF-8',
        'X-TCB-Region': REGION,
        'X-SDK-Version': SDK_VERSION,
        'x-seqid': uuid.uuid4().hex[:14],
        'Origin': SITE_URL,
        'Referer': SITE_URL + '/',
    }
    data = post_json(f'{CB_BASE}/web?env={ENV_ID}', json.dumps(body), headers)
    if data.get('code') or not isinstance(data.get('data', {}).get('list'), list):
        raise RuntimeError('CloudBase query failed: ' + json.dumps(data, ensure_ascii=False)[:300])
    return data['data']['list']


def fetch_all(token, collection, projection, page_size, cap_pages=50):
    out = []
    offset = 0
    for _ in range(cap_pages):
        page = cb_query(token, collection, {
            'queryType': 'WHERE', 'limit': page_size, 'offset': offset, 'projection': projection,
        })
        out.extend(page)
        if len(page) < page_size:
            break
        offset += page_size
    return out


def cloud_ms(value):
    if value is None:
        return None
    if isinstance(value, dict):
        value = value.get('$date')
    try:
        n = float(value)
    except (TypeError, ValueError):
        return None
    return n if math.isfinite(n) else None


def iso_from_ms(value):
    ms = cloud_ms(value)
    if ms is None:
        return None
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).isoformat(timespec='milliseconds').replace('+00:00', 'Z')


def parse_event(value):
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return None
    if isinstance(value, dict):
        return value
    return None


def raw_score(ev):
    competitors = ev.get('competitors') if isinstance(ev.get('competitors'), list) else []
    matches = ev.get('matches') if isinstance(ev.get('matches'), list) else []
    filled = 0
    mvp = 0
    finished = 0
    for m in matches:
        if not isinstance(m, dict):
            continue
        if m.get('finished'):
            finished += 1
        if m.get('mvp'):
            mvp += 1
        for r in (m.get('results') or {}).values():
            if not isinstance(r, dict):
                continue
            if r.get('kills') is not None and r.get('kills') != '':
                filled += 1
            if r.get('placement') is not None and r.get('placement') != '':
                filled += 1
    return (len(competitors) > 0, filled, mvp, finished, len(matches), len(competitors))


def main():
    if hasattr(sys.stdout, 'reconfigure'):
        sys.stdout.reconfigure(encoding='utf-8')

    token = sign_in()
    docs = fetch_all(token, 'published_events', {
        '_id': 1, 'eventId': 1, 'folder': 1, 'order': 1, 'rev': 1,
        'updatedAt': 1, 'publishedAt': 1, 'event': 1,
    }, 20)
    vis_docs = fetch_all(token, 'published_event_visibility', {
        '_id': 1, 'hidden': 1, 'tags': 1, 'order': 1,
    }, 100)
    vis_map = {str(v.get('_id')): v for v in vis_docs if v and v.get('_id')}

    grouped = {}
    for doc in docs:
        if not doc or not doc.get('_id'):
            continue
        vis = vis_map.get(str(doc['_id'])) or {}
        if vis.get('hidden'):
            continue
        ev = parse_event(doc.get('event'))
        if not ev:
            continue
        event_id = str(doc.get('eventId') or ev.get('id') or '')
        if not event_id:
            continue
        grouped.setdefault(event_id, []).append((doc, ev, vis))

    chosen = {}
    for event_id, items in grouped.items():
        def score(item):
            doc, ev, vis = item
            order = vis.get('order', doc.get('order'))
            try:
                order_n = float(order) if order is not None else 0.0
            except (TypeError, ValueError):
                order_n = 0.0
            return raw_score(ev) + (order_n, float(doc.get('rev') or 0))
        chosen[event_id] = max(items, key=score)

    items = []
    for event_id, (doc, raw, vis) in chosen.items():
        ev = build_api.normalize_event(raw)
        if not ev['competitors']:
            continue
        visibility_tags = [t for t in (vis.get('tags') or []) if isinstance(t, str) and t]
        folder = visibility_tags[0] if visibility_tags else (doc.get('folder') or '未分组')
        updated_at = iso_from_ms(doc.get('updatedAt'))
        published_at = iso_from_ms(doc.get('publishedAt'))
        try:
            order = float(vis.get('order') if vis.get('order') is not None else doc.get('order'))
        except (TypeError, ValueError):
            order = 0.0
        payload, summary, mvps = build_api.build_event_payload(ev, None, updated_at, folder)

        doc_id = str(doc.get('_id'))
        event_id_field = str(doc.get('eventId') or ev['id'])
        library = {
            'docId': doc_id,
            'folder': str(doc.get('folder') or ''),
            'tags': visibility_tags,
            'rev': int(doc.get('rev') or 0),
            'publishedAt': published_at,
            'order': order,
        }
        payload['event']['sourceFile'] = None
        payload['event']['updatedAt'] = updated_at
        payload['event']['eventId'] = event_id_field
        payload['event']['docId'] = doc_id
        payload['event']['library'] = library
        summary['sourceFile'] = None
        summary['updatedAt'] = updated_at
        summary['eventId'] = event_id_field
        summary['docId'] = doc_id
        summary['libraryTags'] = visibility_tags
        summary['rev'] = library['rev']
        summary['publishedAt'] = published_at
        summary['order'] = order
        summary['apiUrl'] = f'{SITE_URL}/api/v1/events/{doc_id}.json'
        summary['aiUrl'] = f'{SITE_URL}/api/v1/events/{doc_id}.json?view=ai'

        for entry in mvps:
            entry['eventId'] = event_id_field
            entry['eventNameEn'] = summary.get('nameEn', '')
            entry['folder'] = folder
        items.append({
            'doc_id': doc_id, 'order': order, 'updatedAt': updated_at,
            'name': summary['name'], 'summary': summary, 'payload': payload,
            'mvps': mvps, 'raw': raw,
        })

    items.sort(key=lambda x: (
        x['order'],
        datetime.fromisoformat((x['updatedAt'] or '1970-01-01T00:00:00Z').replace('Z', '+00:00')).timestamp(),
        x['name'],
    ), reverse=True)

    generated = datetime.now(tz=timezone.utc).replace(microsecond=0).isoformat().replace('+00:00', 'Z')
    summaries = []
    all_mvps = []
    pending = []
    for item in items:
        payload = item['payload']
        payload['generatedAt'] = generated
        summaries.append(item['summary'])
        all_mvps.extend(item['mvps'])
        for match in payload.get('matches', []):
            mvp = match.get('mvp')
            if mvp and mvp.get('pending'):
                pending.append({
                    'eventId': item['summary']['eventId'],
                    'eventName': item['summary']['name'],
                    'eventNameEn': item['summary']['nameEn'],
                    'mode': item['summary']['mode'],
                    'modeLabel': item['summary']['modeLabel'],
                    'folder': item['summary']['folder'],
                    'matchId': match['id'],
                    'matchNumber': match['number'],
                    'matchLabel': match['label'],
                    'map': match['map'],
                    'type': match['type'],
                    'label': mvp['label'],
                    'gamePoints': mvp.get('gamePoints'),
                    'tiedCompetitorIds': mvp.get('tiedCompetitorIds', []),
                })

    order_of = {}
    for idx, summary in enumerate(summaries):
        order_of[summary['eventId']] = idx
    all_mvps.sort(key=lambda m: (order_of.get(m['eventId'], 999), m['matchNumber']))
    pending.sort(key=lambda m: (order_of.get(m['eventId'], 999), m['matchNumber']))

    folders = []
    seen = set()
    for summary in summaries:
        name = summary['folder']
        if name in seen:
            continue
        seen.add(name)
        members = [s for s in summaries if s['folder'] == name]
        newest = max(members, key=lambda s: build_api.iso_key(s.get('updatedAt')))
        folders.append({
            'name': name, 'count': len(members), 'updatedAt': newest['updatedAt'],
            'eventIds': [s['id'] for s in members],
        })

    total_matches = sum(len(item['payload'].get('matches', [])) for item in items)
    events_doc = {
        'apiVersion': API_VERSION, 'generatedAt': generated, 'siteUrl': SITE_URL,
        'source': 'cloudbase-snapshot', 'count': len(summaries),
        'folders': folders, 'events': summaries,
    }
    mvps_doc = {
        'apiVersion': API_VERSION, 'generatedAt': generated, 'source': 'cloudbase-snapshot',
        'count': len(all_mvps), 'mvps': all_mvps,
        'pendingCount': len(pending), 'pending': pending,
    }
    index_doc = {
        'api': 'jiestandings',
        'apiVersion': API_VERSION,
        'generatedAt': generated,
        'siteUrl': SITE_URL,
        'basePath': '/api/v1',
        'source': 'cloudbase-snapshot',
        'counts': {
            'events': len(summaries),
            'matches': total_matches,
            'mvps': len(all_mvps),
            'pendingMvps': len(pending),
            'soloEvents': sum(1 for s in summaries if s['mode'] == 'solo'),
            'trioEvents': sum(1 for s in summaries if s['mode'] == 'trio'),
        },
        'endpoints': {
            'events': '/api/v1/events.json',
            'event': '/api/v1/events/{docId}.json',
            'mvps': '/api/v1/mvps.json',
        },
        'notes': [
            '单场详情 /api/v1/events/{docId}.json 由 Pages Function 实时读取 CloudBase。',
            '赛事列表、MVP 汇总和本文件是从 CloudBase 生成的快照（Cloudflare 免费版 CPU 限制）。',
            '公开库更新后，运行 python scripts/build_api_live.py 再部署即可刷新快照。',
            '隐藏赛事和没有参赛者的空壳赛事不会返回。',
        ],
    }

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    EVENTS_DIR.mkdir(parents=True, exist_ok=True)
    for old in EVENTS_DIR.glob('*.json'):
        old.unlink()

    for item in items:
        path = EVENTS_DIR / (item['doc_id'] + '.json')
        path.write_text(json.dumps(item['payload'], ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    (OUT_DIR / 'events.json').write_text(
        json.dumps(events_doc, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    (OUT_DIR / 'mvps.json').write_text(
        json.dumps(mvps_doc, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    (OUT_DIR / 'index.json').write_text(
        json.dumps(index_doc, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')

    print('已从 CloudBase 生成 %d 个赛事、%d 场比赛、%d 条 MVP（待裁定 %d）→ %s' % (
        len(summaries), total_matches, len(all_mvps), len(pending), OUT_DIR.relative_to(ROOT)))
    return 0


if __name__ == '__main__':
    sys.exit(main())
