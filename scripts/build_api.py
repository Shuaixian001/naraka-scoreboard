#!/usr/bin/env python3
"""Offline fallback generator for api/v1 from the exports in 赛事数据/.

The primary snapshot generator is scripts/build_api_live.py (CloudBase).
Running this file overwrites the live snapshots; pass --force-local to allow it.
"""

import json
import math
import os
import re
import subprocess
import sys
from datetime import datetime, timezone
from functools import cmp_to_key
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = ROOT / '赛事数据'
OUT_DIR = ROOT / 'api' / 'v1'
EVENTS_DIR = OUT_DIR / 'events'

SITE_URL = 'https://jiestandings.com'
API_VERSION = 1
MAX_RANK = 48
WUDAO_MAP = '火罗国'
TAG_COLORS = ['#2b7fd4', '#d9622a', '#1f9d5a', '#b8790a', '#8b5cf6', '#d93b3b',
              '#0891b2', '#a16207', '#4f46e5', '#0f766e', '#be185d', '#475569']
TIE_KEYS = {'carry', 'kills', 'bestScore', 'bestKills', 'firstScore', 'firstPlace',
            'lastScore', 'lastKills', 'lastPlace', 'topN'}
TIE_DEF_DIR = {'carry': 'desc', 'kills': 'desc', 'bestScore': 'desc', 'bestKills': 'desc',
               'firstScore': 'desc', 'firstPlace': 'asc', 'lastScore': 'desc',
               'lastKills': 'desc', 'lastPlace': 'asc', 'topN': 'desc'}
MATCH_TIE_KEYS = {'kill', 'killNum', 'place'}
MODE_LABEL = {'solo': '单排', 'trio': '三排'}
TYPE_LABEL = {'tianti': '天人', 'wudao': '武道'}


def out(obj):
    sys.stdout.write(obj + '\n')


def js_round(x):
    return math.floor(x + 0.5) if x >= 0 else math.ceil(x - 0.5)


def T(v):
    try:
        n = float(v)
    except (TypeError, ValueError):
        return 0
    if not math.isfinite(n):
        return 0
    return js_round(n * 10)


def num(v):
    try:
        n = float(v)
    except (TypeError, ValueError):
        return None
    return n if math.isfinite(n) else None


def pts(t):
    return t / 10


def norm_hex(v):
    s = str(v if v is not None else '').strip().lower()
    if re.fullmatch(r'#[0-9a-f]{3}', s):
        s = '#' + s[1] + s[1] + s[2] + s[2] + s[3] + s[3]
    return s if re.fullmatch(r'#[0-9a-f]{6}', s) else None


def next_tag_color(tags):
    used = {t['color'] for t in tags}
    for c in TAG_COLORS:
        if c not in used:
            return c
    return TAG_COLORS[len(tags) % len(TAG_COLORS)]


def default_placement(mode):
    tiers = [[1, 2.5], [2, 1], [3, 0.5], [4, 0.5]] if mode == 'solo' else [[1, 4], [2, 2], [3, 1], [4, 1]]
    table = {str(i): 0 for i in range(1, MAX_RANK + 1)}
    for place, value in tiers:
        table[str(place)] = value
    return table


def default_wudao_placement(mode):
    tiers = [[1, 2], [2, 1], [3, 0.5], [4, 0.5]] if mode == 'solo' else [[1, 8], [2, 4], [3, 2], [4, 2]]
    table = {str(i): 0 for i in range(1, MAX_RANK + 1)}
    for place, value in tiers:
        table[str(place)] = value
    return table


def default_kill_coef():
    return {str(i): 1 for i in range(1, MAX_RANK + 1)}


def default_match_point(mode):
    return {
        'enabled': False,
        'threshold': 16 if mode == 'solo' else 36,
        'maxMatches': 8,
        'bonusEnabled': True,
        'bonusStep': 0.5 if mode == 'solo' else 1,
        'sameGameCanWin': False,
        'championOverride': None,
    }


def default_tie_break(mode):
    points = [{'k': 'carry', 'dir': 'asc'}]
    if mode != 'trio':
        points.append({'k': 'firstScore', 'dir': 'asc'})
    points += [
        {'k': 'kills', 'dir': 'desc'},
        {'k': 'bestScore', 'dir': 'desc'},
        {'k': 'bestKills', 'dir': 'desc'},
        {'k': 'lastScore', 'dir': 'desc'},
        {'k': 'lastKills', 'dir': 'desc'},
        {'k': 'lastPlace', 'dir': 'asc'},
    ]
    return {'points': points, 'mp': [{'k': 'carry', 'dir': 'asc'}]}


def default_match_tie():
    return [{'k': 'kill', 'dir': 'desc'}, {'k': 'place', 'dir': 'asc'}]


def normalize_scoring(raw, mode):
    raw = raw if isinstance(raw, dict) else {}
    kp = num(raw.get('killPoints'))
    kill_points = kp if kp is not None and kp >= 0 else 1

    def table(key, factory):
        src = raw.get(key) if isinstance(raw.get(key), dict) else {}
        out_tbl = {}
        base = factory(mode)
        for i in range(1, MAX_RANK + 1):
            v = num(src.get(str(i)))
            out_tbl[str(i)] = v if v is not None else 0
        if not src:
            out_tbl = {str(i): float(v) for i, v in base.items()}
        return out_tbl

    placement = table('placement', default_placement)
    wudao = table('wudaoPlacement', default_wudao_placement)
    coef_src = raw.get('killCoef') if isinstance(raw.get('killCoef'), dict) else {}
    coef = {}
    for i in range(1, MAX_RANK + 1):
        v = num(coef_src.get(str(i)))
        coef[str(i)] = v if v is not None and v >= 0 else 1
    return {'killPoints': kill_points, 'placement': placement,
            'wudaoPlacement': wudao, 'killCoef': coef}


def normalize_tie_break(raw, mode):
    default = default_tie_break(mode)
    if not isinstance(raw, dict):
        return default
    result = {}
    for branch in ('points', 'mp'):
        rules = raw.get(branch)
        if not isinstance(rules, list):
            result[branch] = [dict(x) for x in default[branch]]
            continue
        cleaned = []
        for r in rules:
            if not isinstance(r, dict) or r.get('k') not in TIE_KEYS:
                continue
            item = {'k': r['k'], 'dir': r['dir'] if r.get('dir') in ('asc', 'desc')
                    else TIE_DEF_DIR[r['k']]}
            if r['k'] == 'topN':
                n = num(r.get('n'))
                item['n'] = max(1, min(MAX_RANK, math.floor(n) if n is not None else 8))
            cleaned.append(item)
        result[branch] = cleaned
    legacy = [{'k': 'firstScore', 'dir': 'asc'}, {'k': 'kills', 'dir': 'desc'}]
    if result['points'] == legacy:
        result['points'] = [dict(x) for x in default['points']]
    return result


def normalize_match_tie(raw):
    default = default_match_tie()
    if not isinstance(raw, list):
        return default
    dir_default = {x['k']: x['dir'] for x in default} | {'killNum': 'desc'}
    seen = set()
    cleaned = []
    for r in raw:
        if not isinstance(r, dict) or r.get('k') not in MATCH_TIE_KEYS or r['k'] in seen:
            continue
        seen.add(r['k'])
        cleaned.append({'k': r['k'], 'dir': r['dir'] if r.get('dir') in ('asc', 'desc')
                        else dir_default[r['k']]})
    return cleaned


def normalize_event(raw):
    mode = 'trio' if raw.get('mode') == 'trio' else 'solo'
    ev = {
        'id': str(raw.get('id') or ''),
        'name': str(raw.get('name') or '未命名赛事'),
        'nameEn': str(raw.get('nameEn') or '').strip()[:120],
        'mode': mode,
        'notes': str(raw.get('notes') or ''),
        'notesEn': str(raw.get('notesEn') or ''),
        'locked': bool(raw.get('locked')),
        'manualOrder': [x for x in (raw.get('manualOrder') or []) if isinstance(x, str)],
        'scoring': normalize_scoring(raw.get('scoring'), mode),
        'matchPoint': normalize_match_point(raw.get('matchPoint'), mode),
        'tieBreak': normalize_tie_break(raw.get('tieBreak'), mode),
        'matchTie': normalize_match_tie(raw.get('matchTie')),
    }

    competitors = []
    for c in raw.get('competitors') or []:
        if not isinstance(c, dict) or not c.get('id'):
            continue
        name = c.get('name')
        if name == 'BWG.Bgreen':
            name = 'BWG.Bgeen'
        members = [m for m in (c.get('members') or []) if isinstance(m, str)]
        members = ['Bgeen' if m == 'Bgreen' else m for m in members]
        logo = c.get('logo') if isinstance(c.get('logo'), str) else None
        if logo and logo.startswith('assets/'):
            logo = SITE_URL.rstrip('/') + '/' + logo
        carry = num(c.get('carry'))
        competitors.append({
            'id': str(c['id']),
            'name': str(name or ''),
            'tag': (str(c.get('tag')).strip() or None) if c.get('tag') else None,
            'logo': logo,
            'members': members,
            'group': (str(c.get('group')).strip() or None) if c.get('group') else None,
            'carry': carry if carry is not None and carry >= 0 else 0,
        })

    tags = []
    seen_tags = set()
    for t in raw.get('tags') or []:
        if not isinstance(t, dict) or not isinstance(t.get('name'), str):
            continue
        name = t['name'].strip()
        if not name or name in seen_tags:
            continue
        seen_tags.add(name)
        tags.append({'name': name, 'color': norm_hex(t.get('color')) or next_tag_color(tags)})
    for c in competitors:
        if c['tag'] and c['tag'] not in seen_tags:
            seen_tags.add(c['tag'])
            tags.append({'name': c['tag'], 'color': next_tag_color(tags)})

    groups = []
    for g in raw.get('groups') or []:
        if isinstance(g, str) and g.strip() and g.strip() not in groups:
            groups.append(g.strip())
    for c in competitors:
        if c['group'] and c['group'] not in groups:
            groups.append(c['group'])

    matches = []
    for idx, m in enumerate(raw.get('matches') or []):
        if not isinstance(m, dict):
            continue
        mtype = 'wudao' if m.get('type') == 'wudao' else 'tianti'
        mmap = str(m.get('map') or '').strip() or (WUDAO_MAP if mtype == 'wudao' else None)
        mgroups = []
        for g in m.get('groups') or []:
            if isinstance(g, str) and g and g not in mgroups:
                mgroups.append(g)
        for g in mgroups:
            if g not in groups:
                groups.append(g)
        results = {}
        for cid, r in (m.get('results') or {}).items():
            if not isinstance(r, dict):
                continue
            kills = None
            if r.get('kills') is not None and r.get('kills') != '':
                n = num(r.get('kills'))
                kills = max(0, math.floor(n)) if n is not None else 0
            placement = None
            if r.get('placement') is not None and r.get('placement') != '':
                n = num(r.get('placement'))
                if n is not None:
                    placement = math.floor(n)
            if kills is not None or placement is not None:
                results[str(cid)] = {'kills': kills, 'placement': placement}
        mvp = None
        if isinstance(m.get('mvp'), dict) and isinstance(m['mvp'].get('compId'), str) and m['mvp']['compId']:
            member = m['mvp'].get('member')
            mvp = {'compId': m['mvp']['compId'],
                   'member': member if isinstance(member, str) and member else None}
        matches.append({
            'id': str(m.get('id') or ''),
            'name': str(m.get('name') or ''),
            'type': mtype,
            'map': mmap,
            'groups': mgroups,
            'results': results,
            'mvp': mvp,
            'topPick': m.get('topPick') if isinstance(m.get('topPick'), str) and m.get('topPick') else None,
            'manualOrder': [x for x in (m.get('manualOrder') or []) if isinstance(x, str)],
            'finished': bool(m.get('finished')),
        })

    ev['competitors'] = competitors
    ev['tags'] = tags
    ev['groups'] = groups
    ev['matches'] = matches
    return ev


def normalize_match_point(raw, mode):
    default = default_match_point(mode)
    if not isinstance(raw, dict):
        return default
    mp = {
        'enabled': bool(raw.get('enabled')),
        'threshold': default['threshold'],
        'maxMatches': 8,
        'bonusEnabled': raw.get('bonusEnabled') is not False,
        'bonusStep': default['bonusStep'],
        'sameGameCanWin': bool(raw.get('sameGameCanWin')),
        'championOverride': None,
    }
    th = num(raw.get('threshold'))
    if th is not None and th > 0:
        mp['threshold'] = th
    mx = num(raw.get('maxMatches'))
    if mx is not None and mx > 0:
        mp['maxMatches'] = math.floor(mx)
    st = num(raw.get('bonusStep'))
    if st is not None and st >= 0:
        mp['bonusStep'] = st
    ov = raw.get('championOverride')
    if isinstance(ov, dict) and isinstance(ov.get('compId'), str):
        mp['championOverride'] = {'compId': ov['compId']}
    return mp


def participates(match, comp):
    if not match['groups']:
        return True
    return comp['group'] is not None and comp['group'] in match['groups']


def better_game(a, b):
    if a['totalT'] != b['totalT']:
        return a['totalT'] > b['totalT']
    if a['killT'] != b['killT']:
        return a['killT'] > b['killT']
    pa = 9999 if a['placement'] is None else a['placement']
    pb = 9999 if b['placement'] is None else b['placement']
    return pa < pb


def tie_value(row, key, n=None):
    games = row['games']

    def first():
        for g in games:
            if g['participated'] and g['hasResult']:
                return g
        return None

    def last():
        for g in reversed(games):
            if g['participated'] and g['hasResult']:
                return g
        return None

    if key == 'carry':
        return row['carryT']
    if key == 'kills':
        return row['killTotal']
    if key == 'bestScore':
        return row['bestT']
    if key == 'bestKills':
        return row['bestKills']
    if key == 'firstScore':
        g = first()
        return g['totalT'] if g else None
    if key == 'firstPlace':
        g = first()
        return g['placement'] if g and g['placement'] is not None else None
    if key == 'lastScore':
        g = last()
        return g['totalT'] if g else None
    if key == 'lastKills':
        g = last()
        return g['kills'] if g else None
    if key == 'lastPlace':
        g = last()
        return g['placement'] if g and g['placement'] is not None else None
    if key == 'topN':
        m = n or 8
        played = False
        count = 0
        for g in games:
            if not g['participated'] or not g['hasResult']:
                continue
            played = True
            if g['placement'] is not None and g['placement'] <= m:
                count += 1
        return count if played else None
    return None


def cmp_rows(a, b, rules):
    if b['totalT'] != a['totalT']:
        return b['totalT'] - a['totalT']
    for r in rules or []:
        av = tie_value(a, r['k'], r.get('n'))
        bv = tie_value(b, r['k'], r.get('n'))
        if av == bv:
            continue
        if av is None:
            return 1
        if bv is None:
            return -1
        return (av - bv) if r.get('dir') == 'asc' else (bv - av)
    return 0


def compute_standings(ev):
    mp = ev['matchPoint']
    scoring = ev['scoring']
    kill_pt_t = T(scoring['killPoints'])
    place_t = {i: T(scoring['placement'][str(i)]) for i in range(1, MAX_RANK + 1)}
    wudao_t = {i: T(scoring['wudaoPlacement'][str(i)]) for i in range(1, MAX_RANK + 1)}
    coef_t = {i: T(scoring['killCoef'][str(i)]) for i in range(1, MAX_RANK + 1)}
    step_t = T(mp['bonusStep'])
    th_t = T(mp['threshold'])
    using_mp = mp['enabled']
    matches = ev['matches']

    match_metas = [{
        'id': m['id'], 'index': i, 'bestT': None, 'topPick': None, 'topId': None,
        'tiedIds': [], 'decidedChampionId': None, 'championId': None,
    } for i, m in enumerate(matches)]

    rows = []
    for comp in ev['competitors']:
        carry_t = T(comp['carry'])
        cum_t = carry_t
        games_since_open = 0
        opened_at = -1 if (using_mp and carry_t >= th_t) else None
        opened_match_id = None
        kill_total = place_total_t = bonus_total_t = 0
        best_t = best_kills = last_t = 0
        played = 0
        games = []
        for i, m in enumerate(matches):
            is_wudao = m['type'] == 'wudao'
            if not participates(m, comp):
                games.append({
                    'matchId': m['id'], 'matchIndex': i, 'participated': False, 'hasResult': False,
                    'wudao': is_wudao, 'kills': 0, 'placement': None,
                    'killT': 0, 'placeT': 0, 'bonusT': 0, 'coefT': T(1), 'totalT': 0,
                    'cumT': cum_t, 'openedBefore': opened_at is not None,
                    'openedAfter': opened_at is not None,
                })
                continue
            r = m['results'].get(comp['id'], {})
            has_kills = (not is_wudao) and r.get('kills') is not None
            has_place = r.get('placement') is not None
            has_result = has_place if is_wudao else (has_kills or has_place)
            opened_before = opened_at is not None
            if opened_before:
                games_since_open += 1
            bonus_t = games_since_open * step_t if (using_mp and mp['bonusEnabled'] and opened_before) else 0
            kills = r['kills'] if has_kills else 0
            placement = r['placement'] if has_place else None
            coef = coef_t.get(placement, T(1)) if placement is not None else T(1)
            kill_t = js_round(kills * kill_pt_t * coef / 10) if has_result else 0
            table = wudao_t if is_wudao else place_t
            place_pt = table.get(placement, 0) if placement is not None else 0
            total_t = kill_t + place_pt + bonus_t
            cum_t += total_t
            opened_after = opened_before
            if using_mp and not opened_before and cum_t >= th_t:
                opened_at = i
                opened_match_id = m['id']
                opened_after = True
            if has_result:
                played += 1
                kill_total += kills
                place_total_t += place_pt
                bonus_total_t += bonus_t
                last_t = total_t
                if total_t > best_t or (total_t == best_t and kills > best_kills):
                    best_t = total_t
                if kills > best_kills:
                    best_kills = kills
            games.append({
                'matchId': m['id'], 'matchIndex': i, 'participated': True, 'hasResult': has_result,
                'wudao': is_wudao, 'kills': kills, 'placement': placement,
                'killT': kill_t, 'placeT': place_pt, 'bonusT': bonus_t, 'coefT': coef,
                'totalT': total_t, 'cumT': cum_t, 'openedBefore': opened_before,
                'openedAfter': opened_after,
            })
        rows.append({
            'id': comp['id'], 'comp': comp, 'group': comp['group'], 'games': games,
            'played': played, 'carryT': carry_t, 'totalT': cum_t,
            'killTotal': kill_total, 'placeTotalT': place_total_t, 'bonusTotalT': bonus_total_t,
            'bestT': best_t, 'bestKills': best_kills, 'lastT': last_t,
            'openedAtIndex': opened_at, 'openedMatchId': opened_match_id,
            'rank': 0, 'tied': False, 'isChampion': False,
        })

    by_id = {r['id']: r for r in rows}
    tie_rules = (ev['tieBreak']['mp'] if mp['enabled'] else ev['tieBreak']['points'])
    pos_of = {cid: i for i, cid in enumerate(ev['manualOrder'])}

    def cmp_full(a, b):
        c = cmp_rows(a, b, tie_rules)
        if c != 0:
            return c
        pa, pb = pos_of.get(a['id']), pos_of.get(b['id'])
        if pa is None and pb is None:
            return 0
        if pa is None:
            return 1
        if pb is None:
            return -1
        return pa - pb

    rows.sort(key=cmp_to_key(cmp_full))

    champ_id = None
    touched_ids = set()
    tie_groups = []

    def same_rank(a, b):
        if champ_id and (a['id'] == champ_id or b['id'] == champ_id):
            return False
        return cmp_rows(a, b, tie_rules) == 0 and a['id'] not in touched_ids and b['id'] not in touched_ids

    def layout():
        nonlocal touched_ids, tie_groups
        touched_ids = set()
        tie_groups = []
        i = 0
        while i < len(rows):
            if rows[i]['id'] == champ_id:
                i += 1
                continue
            j = i
            while (j + 1 < len(rows) and rows[j + 1]['id'] != champ_id
                   and cmp_rows(rows[j + 1], rows[i], tie_rules) == 0):
                j += 1
            if j > i:
                ids = [rows[k]['id'] for k in range(i, j + 1)]
                touched = any(cid in pos_of for cid in ids)
                if touched:
                    touched_ids.update(ids)
                tie_groups.append({'ids': ids, 'resolved': touched})
            i = j + 1
        for idx, r in enumerate(rows):
            r['rank'] = rows[idx - 1]['rank'] if idx > 0 and same_rank(rows[idx - 1], r) else idx + 1
        for idx, r in enumerate(rows):
            r['tied'] = ((idx > 0 and same_rank(rows[idx - 1], r)) or
                         (idx + 1 < len(rows) and same_rank(rows[idx + 1], r)))

    layout()

    for i, meta in enumerate(match_metas):
        m = matches[i]
        parts = [c for c in ev['competitors'] if participates(m, c)]
        part_ids = {c['id'] for c in parts}
        seen_place = {}
        orphan = 0
        for cid, r in m['results'].items():
            if cid not in part_ids:
                orphan += 1
                continue
            p = r.get('placement')
            if p is not None:
                seen_place.setdefault(p, []).append(cid)
        dup_ids = set()
        for ids in seen_place.values():
            if len(ids) > 1:
                dup_ids.update(ids)
        best_t = -1
        for row in rows:
            g = row['games'][i]
            if g['participated'] and g['hasResult'] and g['totalT'] > best_t:
                best_t = g['totalT']
        meta['bestT'] = best_t if best_t > 0 else None
        meta['tiedIds'] = []
        if meta['bestT'] is not None:
            meta['tiedIds'] = [row['id'] for row in rows
                               if row['games'][i]['participated'] and row['games'][i]['hasResult']
                               and row['games'][i]['totalT'] == meta['bestT']]
        if m['topPick'] in meta['tiedIds']:
            meta['topPick'] = m['topPick']
        meta['participantIds'] = [c['id'] for c in parts]
        meta['orphanResults'] = orphan
        meta['duplicatePlacements'] = len(dup_ids)

    champion = None
    ambiguous = False
    if using_mp:
        for i, m in enumerate(matches):
            if champion:
                break
            best = None
            best_row = None
            amb = False
            for row in rows:
                g = row['games'][i]
                if not g['participated'] or not g['hasResult']:
                    continue
                if best is None:
                    best, best_row = g, row
                    continue
                if better_game(g, best):
                    best, best_row, amb = g, row, False
                elif not better_game(best, g):
                    amb = True
            if best_row is None:
                continue
            match_metas[i]['topId'] = best_row['id']
            g = best_row['games'][i]
            can_win = g['openedBefore'] or (mp['sameGameCanWin'] and g['openedAfter'])
            if not can_win:
                continue
            if amb:
                ambiguous = True
                break
            champion = {'compId': best_row['id'], 'matchId': match_metas[i]['id'],
                        'matchIndex': i, 'source': 'auto'}
            match_metas[i]['decidedChampionId'] = best_row['id']
            match_metas[i]['championId'] = best_row['id']

    override = mp.get('championOverride')
    if using_mp and override and by_id.get(override['compId']):
        cid = override['compId']
        if not champion or champion['compId'] != cid:
            for meta in match_metas:
                meta['decidedChampionId'] = None
                meta['championId'] = None
            champion = {'compId': cid, 'matchId': None, 'matchIndex': None, 'source': 'override'}

    if using_mp and not champion and len(matches) >= mp['maxMatches'] and rows:
        top = rows[0]
        if not top['tied']:
            champion = {'compId': top['id'], 'matchId': None, 'matchIndex': None, 'source': 'points'}

    if champion and by_id.get(champion['compId']):
        champ_row = by_id[champion['compId']]
        champ_row['isChampion'] = True
        rows = [champ_row] + [r for r in rows if r is not champ_row]
        champ_id = champ_row['id']
        layout()

    return {
        'rows': rows, 'byId': by_id, 'matches': match_metas, 'matchesData': matches,
        'champion': champion, 'ambiguous': ambiguous, 'tieGroups': tie_groups,
        'tieRules': tie_rules, 'usingMP': using_mp,
    }


def match_rank_rows(ev, S, i):
    m = ev['matches'][i]
    is_wudao = m['type'] == 'wudao'
    rules = ev['matchTie'] if isinstance(ev['matchTie'], list) else default_match_tie()

    def val(g, k):
        if k == 'kill':
            return g['killT']
        if k == 'killNum':
            return g['kills']
        if k == 'place':
            return 9999 if g['placement'] is None else g['placement']
        return 0

    def cmp(a, b):
        if b['g']['totalT'] != a['g']['totalT']:
            return b['g']['totalT'] - a['g']['totalT']
        if not is_wudao:
            for r in rules:
                va, vb = val(a['g'], r['k']), val(b['g'], r['k'])
                if va != vb:
                    return (va - vb) if r.get('dir') == 'asc' else (vb - va)
        return 0

    rows = []
    for c in ev['competitors']:
        if not participates(m, c):
            continue
        g = S['byId'][c['id']]['games'][i]
        if g['hasResult']:
            rows.append({'id': c['id'], 'comp': c, 'g': g})
    pos_of = {cid: k for k, cid in enumerate(m['manualOrder'])}

    def cmp_full(a, b):
        c = cmp(a, b)
        if c != 0:
            return c
        pa, pb = pos_of.get(a['id']), pos_of.get(b['id'])
        if pa is None and pb is None:
            return 0
        if pa is None:
            return 1
        if pb is None:
            return -1
        return pa - pb

    rows.sort(key=cmp_to_key(cmp_full))
    touched = set()
    k = 0
    while k < len(rows):
        j = k
        while j + 1 < len(rows) and cmp(rows[j + 1], rows[k]) == 0:
            j += 1
        if j > k:
            ids = [rows[x]['id'] for x in range(k, j + 1)]
            if any(cid in pos_of for cid in ids):
                touched.update(ids)
        k = j + 1

    def same(a, b):
        return cmp(a, b) == 0 and a['id'] not in touched and b['id'] not in touched

    for k, r in enumerate(rows):
        r['rank'] = rows[k - 1]['rank'] if k > 0 and same(rows[k - 1], r) else k + 1
        r['tied'] = ((k > 0 and same(rows[k - 1], r)) or
                     (k + 1 < len(rows) and same(rows[k + 1], r)))
    return rows


def top_comp_id(meta):
    if not meta or meta['bestT'] is None:
        return None
    if meta['topPick']:
        return meta['topPick']
    return meta['tiedIds'][0] if len(meta['tiedIds']) == 1 else None


def mvp_info(ev, m, meta, by_id, match_index):
    if not meta or meta['bestT'] is None:
        return None
    wudao = m['type'] == 'wudao'
    label = '武道冠军' if wudao else '战神'
    top_id = top_comp_id(meta)
    if not top_id:
        return {'pending': True, 'label': label, 'gamePoints': pts(meta['bestT']),
                'tiedCount': len(meta['tiedIds']), 'tiedCompetitorIds': list(meta['tiedIds'])}
    row = by_id.get(top_id)
    if not row:
        return None
    comp = row['comp']
    g = row['games'][match_index]
    if wudao or ev['mode'] == 'solo':
        return {'competitorId': comp['id'], 'competitor': comp['name'], 'name': comp['name'],
                'member': None, 'label': label, 'pending': False,
                'gamePoints': pts(meta['bestT']), 'kills': g['kills'], 'placement': g['placement']}
    members = comp['members']
    picked = m['mvp']['member'] if (m['mvp'] and m['mvp']['compId'] == top_id
                                    and m['mvp']['member'] in members) else None
    return {'competitorId': comp['id'], 'competitor': comp['name'],
            'name': (comp['name'] + '.' + picked) if picked else comp['name'],
            'member': picked, 'label': label, 'pending': False,
            'gamePoints': pts(meta['bestT']), 'kills': g['kills'], 'placement': g['placement']}


def game_json(g):
    return {
        'matchId': g['matchId'], 'matchNumber': g['matchIndex'] + 1,
        'participated': g['participated'], 'hasResult': g['hasResult'],
        'type': 'wudao' if g['wudao'] else 'tianti',
        'kills': g['kills'], 'placement': g['placement'],
        'killPoints': pts(g['killT']), 'placementPoints': pts(g['placeT']),
        'bonusPoints': pts(g['bonusT']), 'gamePoints': pts(g['totalT']),
        'cumulativePoints': pts(g['cumT']),
        'matchPointBefore': g['openedBefore'], 'matchPointAfter': g['openedAfter'],
    }


def build_event_payload(ev, source_file, updated_at, folder):
    S = compute_standings(ev)
    by_comp = {c['id']: c for c in ev['competitors']}
    matches_json = []
    mvp_entries = []
    for i, m in enumerate(ev['matches']):
        meta = S['matches'][i]
        rank_rows = match_rank_rows(ev, S, i)
        rows_json = []
        for rr in rank_rows:
            g = rr['g']
            comp = rr['comp']
            rows_json.append({
                'rank': rr['rank'], 'tied': rr['tied'],
                'competitorId': comp['id'], 'name': comp['name'], 'tag': comp['tag'],
                'logo': comp['logo'], 'group': comp['group'],
                'kills': g['kills'], 'placement': g['placement'],
                'killPoints': pts(g['killT']), 'placementPoints': pts(g['placeT']),
                'bonusPoints': pts(g['bonusT']), 'gamePoints': pts(g['totalT']),
                'cumulativePoints': pts(g['cumT']),
                'matchPointBefore': g['openedBefore'], 'matchPointAfter': g['openedAfter'],
            })
        entered = {r['competitorId'] for r in rows_json}
        participant_ids = [c['id'] for c in ev['competitors'] if participates(m, c)]
        mvp = mvp_info(ev, m, meta, S['byId'], i)
        top_id = top_comp_id(meta)
        top = None
        if meta['bestT'] is not None:
            if top_id:
                top = {'competitorId': top_id, 'competitor': by_comp[top_id]['name'],
                       'gamePoints': pts(meta['bestT']), 'tiedCount': len(meta['tiedIds']),
                       'resolvedByPick': bool(meta['topPick'])}
            else:
                top = {'pending': True, 'gamePoints': pts(meta['bestT']),
                       'tiedCompetitorIds': list(meta['tiedIds']), 'tiedCount': len(meta['tiedIds'])}
        champion_here = None
        if meta['championId'] and by_comp.get(meta['championId']):
            c = by_comp[meta['championId']]
            champion_here = {'competitorId': c['id'], 'name': c['name'], 'tag': c['tag']}
        matches_json.append({
            'id': m['id'], 'number': i + 1, 'label': '第' + cn_num(i + 1) + '局',
            'name': m['name'], 'map': m['map'], 'type': m['type'],
            'typeLabel': TYPE_LABEL[m['type']], 'finished': m['finished'],
            'groups': m['groups'], 'participantCount': len(participant_ids),
            'participantIds': participant_ids,
            'pendingCompetitorIds': [cid for cid in participant_ids if cid not in entered],
            'orphanResults': meta['orphanResults'],
            'duplicatePlacementResults': meta['duplicatePlacements'],
            'top': top, 'mvp': mvp, 'champion': champion_here,
            'results': rows_json,
        })
        if mvp and not mvp.get('pending'):
            mvp_entries.append({
                'eventId': ev['id'], 'eventName': ev['name'], 'eventNameEn': ev['nameEn'],
                'mode': ev['mode'], 'modeLabel': MODE_LABEL[ev['mode']], 'folder': folder,
                'matchId': m['id'], 'matchNumber': i + 1, 'matchLabel': matches_json[-1]['label'],
                'map': m['map'], 'type': m['type'],
                'competitorId': mvp['competitorId'], 'competitor': mvp['competitor'],
                'member': mvp['member'], 'name': mvp['name'], 'label': mvp['label'],
                'gamePoints': mvp['gamePoints'], 'kills': mvp['kills'],
                'placement': mvp['placement'],
            })

    standings = []
    for r in S['rows']:
        comp = r['comp']
        standings.append({
            'rank': r['rank'], 'tied': r['tied'], 'isChampion': r['isChampion'],
            'competitorId': comp['id'], 'name': comp['name'], 'tag': comp['tag'],
            'logo': comp['logo'], 'members': comp['members'], 'group': comp['group'],
            'carryPoints': pts(r['carryT']), 'played': r['played'], 'kills': r['killTotal'],
            'killPoints': pts(sum(g['killT'] for g in r['games'])),
            'placementPoints': pts(r['placeTotalT']), 'bonusPoints': pts(r['bonusTotalT']),
            'totalPoints': pts(r['totalT']), 'bestGamePoints': pts(r['bestT']),
            'bestGameKills': r['bestKills'], 'lastGamePoints': pts(r['lastT']),
            'matchPoint': {
                'opened': r['openedAtIndex'] is not None,
                'openedBeforeStart': r['openedAtIndex'] == -1,
                'openedAtMatchNumber': (r['openedAtIndex'] + 1) if (r['openedAtIndex'] is not None and r['openedAtIndex'] >= 0) else None,
                'openedAtMatchId': r['openedMatchId'],
            },
            'games': [game_json(g) for g in r['games']],
        })

    champion = None
    if S['champion'] and by_comp.get(S['champion']['compId']):
        c = by_comp[S['champion']['compId']]
        champion = {
            'competitorId': c['id'], 'name': c['name'], 'tag': c['tag'],
            'matchId': S['champion']['matchId'],
            'matchNumber': (S['champion']['matchIndex'] + 1) if S['champion']['matchIndex'] is not None else None,
            'source': S['champion']['source'],
        }
    if champion:
        for row in standings:
            if row['competitorId'] == champion['competitorId']:
                row['isChampion'] = True

    event_meta = {
        'id': ev['id'], 'name': ev['name'], 'nameEn': ev['nameEn'],
        'mode': ev['mode'], 'modeLabel': MODE_LABEL[ev['mode']],
        'folder': folder, 'tags': ev['tags'], 'locked': ev['locked'],
        'groups': ev['groups'], 'notes': ev['notes'], 'notesEn': ev['notesEn'],
        'competitorCount': len(ev['competitors']), 'matchCount': len(ev['matches']),
        'finishedMatches': sum(1 for m in ev['matches'] if m['finished']),
        'matchPointEnabled': ev['matchPoint']['enabled'],
        'scoring': ev['scoring'], 'matchPoint': ev['matchPoint'],
        'tieBreak': ev['tieBreak'], 'matchTie': ev['matchTie'],
        'manualOrder': ev['manualOrder'],
        'sourceFile': source_file, 'updatedAt': updated_at,
    }
    competitors = [dict(c) for c in ev['competitors']]
    payload = {
        'apiVersion': API_VERSION, 'generatedAt': None, 'siteUrl': SITE_URL,
        'event': event_meta,
        'competitors': competitors, 'champion': champion,
        'ambiguousChampion': S['ambiguous'],
        'standings': standings, 'matches': matches_json,
    }
    summary = {
        'id': ev['id'], 'name': ev['name'], 'nameEn': ev['nameEn'],
        'mode': ev['mode'], 'modeLabel': MODE_LABEL[ev['mode']],
        'folder': folder, 'tags': ev['tags'], 'locked': ev['locked'],
        'competitors': len(ev['competitors']), 'matches': len(ev['matches']),
        'finishedMatches': event_meta['finishedMatches'],
        'matchPointEnabled': ev['matchPoint']['enabled'],
        'champion': (dict(champion) if champion else None),
        'mvpCount': len(mvp_entries), 'updatedAt': updated_at,
        'sourceFile': source_file,
        'apiUrl': SITE_URL.rstrip('/') + '/api/v1/events/' + ev['id'] + '.json',
        'aiUrl': SITE_URL.rstrip('/') + '/api/v1/events/' + ev['id'] + '.json?view=ai',
    }
    return payload, summary, mvp_entries


def cn_num(n):
    digits = '零一二三四五六七八九'
    if not (n > 0) or n >= 100:
        return str(n)
    if n < 10:
        return digits[n]
    if n < 20:
        return '十' + (digits[n % 10] if n % 10 else '')
    return digits[n // 10] + '十' + (digits[n % 10] if n % 10 else '')


def git_time(path_rel):
    try:
        res = subprocess.run(['git', 'log', '-1', '--format=%cI', '--', path_rel],
                             cwd=ROOT, capture_output=True, text=True, encoding='utf-8', timeout=10)
        s = (res.stdout or '').strip()
        if res.returncode == 0 and s:
            return s
    except Exception:
        pass
    try:
        ts = os.path.getmtime(ROOT / path_rel)
        return datetime_iso(ts)
    except OSError:
        return None


def datetime_iso(ts):
    return datetime.fromtimestamp(ts, tz=timezone.utc).replace(microsecond=0).isoformat().replace('+00:00', 'Z')


def now_iso():
    return datetime.now(tz=timezone.utc).replace(microsecond=0).isoformat().replace('+00:00', 'Z')


def iso_key(value):
    try:
        return datetime.fromisoformat((value or '').replace('Z', '+00:00')).timestamp()
    except ValueError:
        return 0


def richness(ev_raw):
    filled = mvp = finished = 0
    for m in ev_raw.get('matches') or []:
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
    return (filled, mvp, finished, len(json.dumps(ev_raw, ensure_ascii=False, sort_keys=True)))


def folder_of(path):
    try:
        rel = path.parent.relative_to(DATA_DIR)
        return '未分组' if str(rel) == '.' else rel.parts[0]
    except ValueError:
        return '未分组'


def main():
    if hasattr(sys.stdout, 'reconfigure'):
        sys.stdout.reconfigure(encoding='utf-8')

    existing = OUT_DIR / 'index.json'
    if existing.exists() and '--force-local' not in sys.argv:
        try:
            source = json.loads(existing.read_text(encoding='utf-8')).get('source')
        except Exception:
            source = None
        if source == 'cloudbase-snapshot':
            out('api/v1 当前是 CloudBase 快照；如确实要用本地赛事数据覆盖，请运行：')
            out('  python scripts/build_api.py --force-local')
            return 2

    candidates = {}
    folders = {}
    all_paths = sorted(p for p in DATA_DIR.rglob('*.json') if p.is_file())
    for path in all_paths:
        rel_to_data = path.parent.relative_to(DATA_DIR)
        if rel_to_data.parts and rel_to_data.parts[0] == '测试数据':
            continue
        try:
            data = json.loads(path.read_text(encoding='utf-8-sig'))
        except Exception as exc:
            out('跳过无法解析的文件：%s (%s)' % (path.relative_to(ROOT), exc))
            continue
        events = data.get('events') if isinstance(data, dict) else data
        if not isinstance(events, list):
            continue
        rel = path.relative_to(ROOT).as_posix()
        for ev in events:
            if not isinstance(ev, dict) or not ev.get('id'):
                continue
            eid = str(ev['id'])
            candidates.setdefault(eid, []).append((path, rel, ev))
            folders.setdefault(eid, set()).add(folder_of(path))
    known_folders = sorted({d.name for d in DATA_DIR.iterdir() if d.is_dir() and d.name != '测试数据'},
                           key=len, reverse=True)

    if not candidates:
        out('赛事数据/ 里没有找到可用的赛事。')
        return 1

    chosen = {}
    for eid, items in candidates.items():
        def score(item):
            path, rel, ev = item
            standalone = 0 if path.name.startswith('赛事导出') else 1
            return richness(ev) + (standalone,)
        chosen[eid] = max(items, key=score)

    events_out = []
    all_mvps = []
    pending_mvps = []
    total_matches = 0
    for eid, (path, rel, raw) in chosen.items():
        ev = normalize_event(raw)
        if not ev['id'] or not ev['competitors']:
            continue
        dirs = folders.get(eid) or set()
        folder = sorted((d for d in dirs if d != '未分组'))[0] if any(d != '未分组' for d in dirs) else '未分组'
        if folder == '未分组':
            for name in known_folders:
                if ev['name'].startswith(name):
                    folder = name
                    break
        updated_at = git_time(rel)
        payload, summary, mvps = build_event_payload(ev, rel, updated_at, folder)
        events_out.append((summary, payload))
        all_mvps.extend(mvps)
        for m in payload['matches']:
            if m['mvp'] and m['mvp'].get('pending'):
                pending_mvps.append({
                    'eventId': ev['id'], 'eventName': ev['name'], 'eventNameEn': ev['nameEn'],
                    'mode': ev['mode'], 'modeLabel': MODE_LABEL[ev['mode']], 'folder': folder,
                    'matchId': m['id'], 'matchNumber': m['number'], 'matchLabel': m['label'],
                    'map': m['map'], 'type': m['type'], 'label': m['mvp']['label'],
                    'gamePoints': m['mvp'].get('gamePoints'),
                    'tiedCompetitorIds': m['mvp'].get('tiedCompetitorIds', []),
                })
        total_matches += summary['matches']

    events_out.sort(key=lambda x: (iso_key(x[0]['updatedAt']), x[0]['name']), reverse=True)

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    EVENTS_DIR.mkdir(parents=True, exist_ok=True)
    for old in EVENTS_DIR.glob('*.json'):
        old.unlink()

    generated = now_iso()
    events_meta = []
    for summary, payload in events_out:
        payload['generatedAt'] = generated
        file_id = re.sub(r'[^A-Za-z0-9._-]', '_', summary['id'])
        summary['apiUrl'] = SITE_URL.rstrip('/') + '/api/v1/events/' + file_id + '.json'
        path = EVENTS_DIR / (file_id + '.json')
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
        events_meta.append(summary)

    folder_order = []
    seen_folders = set()
    for summary in events_meta:
        name = summary['folder']
        if name in seen_folders:
            continue
        seen_folders.add(name)
        members = [s for s in events_meta if s['folder'] == name]
        newest = max(members, key=lambda s: iso_key(s['updatedAt']))
        folder_order.append({
            'name': name, 'count': len(members),
            'updatedAt': newest['updatedAt'],
            'eventIds': [s['id'] for s in members],
        })

    events_doc = {
        'apiVersion': API_VERSION, 'generatedAt': generated,
        'siteUrl': SITE_URL, 'count': len(events_meta),
        'folders': folder_order, 'events': events_meta,
    }
    (OUT_DIR / 'events.json').write_text(
        json.dumps(events_doc, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')

    event_order = {s['id']: i for i, s in enumerate(events_meta)}
    all_mvps.sort(key=lambda m: (event_order.get(m['eventId'], 999), m['matchNumber']))
    pending_mvps.sort(key=lambda m: (event_order.get(m['eventId'], 999), m['matchNumber']))
    mvps_doc = {
        'apiVersion': API_VERSION, 'generatedAt': generated,
        'count': len(all_mvps), 'mvps': all_mvps,
        'pendingCount': len(pending_mvps), 'pending': pending_mvps,
    }
    (OUT_DIR / 'mvps.json').write_text(
        json.dumps(mvps_doc, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')

    index_doc = {
        'api': 'jiestandings',
        'apiVersion': API_VERSION,
        'generatedAt': generated,
        'siteUrl': SITE_URL,
        'basePath': '/api/v1',
        'counts': {
            'events': len(events_meta),
            'matches': total_matches,
            'mvps': len(all_mvps),
            'pendingMvps': len(pending_mvps),
            'soloEvents': sum(1 for s in events_meta if s['mode'] == 'solo'),
            'trioEvents': sum(1 for s in events_meta if s['mode'] == 'trio'),
        },
        'endpoints': {
            'events': '/api/v1/events.json',
            'event': '/api/v1/events/{eventId}.json',
            'mvps': '/api/v1/mvps.json',
        },
        'notes': [
            '只读接口，数据来自赛事数据/ 的导出存档；线上公开库有更新时需要重新导出并生成。',
            '分数单位与站点一致：名次分、击败分、赛点加成各自独立，totalPoints 为最终累计。',
            '测试数据/ 目录、没有任何参赛者的空壳赛事不会出现在接口里。',
        ],
    }
    (OUT_DIR / 'index.json').write_text(
        json.dumps(index_doc, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')

    out('已生成 %d 个赛事、%d 场比赛、%d 条 MVP → %s' % (
        len(events_meta), total_matches, len(all_mvps), OUT_DIR.relative_to(ROOT)))
    return 0


if __name__ == '__main__':
    sys.exit(main())
