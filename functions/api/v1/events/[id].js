/**
 * Live read-only API backed by CloudBase published_events.
 * Falls back to the static snapshot in /api/v1 when CloudBase is unavailable.
 */

const ENV_ID = 'naraka-standings-d4eaz76c7a10f42';
const REGION = 'ap-shanghai';
const CB_BASE = `https://${ENV_ID}.${REGION}.tcb-api.tencentcloudapi.com`;
const SDK_VERSION = '@cloudbase/js-sdk/2.28.6';
const DEVICE_ID = '6f1c0a2d8e3b4f5a9c7d0e1f2a3b4c5d';
const SITE_URL = 'https://jiestandings.com';
const API_VERSION = 1;
const CACHE_SECONDS = 30;
const MAX_RANK = 48;
const WUDAO_MAP = '火罗国';
const TAG_COLORS = ['#2b7fd4', '#d9622a', '#1f9d5a', '#b8790a', '#8b5cf6', '#d93b3b',
  '#0891b2', '#a16207', '#4f46e5', '#0f766e', '#be185d', '#475569'];
const MODE_LABEL = { solo: '单排', trio: '三排' };
const TYPE_LABEL = { tianti: '天人', wudao: '武道' };
const TIE_KEYS = new Set(['carry', 'kills', 'bestScore', 'bestKills', 'firstScore', 'firstPlace',
  'lastScore', 'lastKills', 'lastPlace', 'topN']);
const TIE_DEF_DIR = { carry: 'desc', kills: 'desc', bestScore: 'desc', bestKills: 'desc',
  firstScore: 'desc', firstPlace: 'asc', lastScore: 'desc', lastKills: 'desc',
  lastPlace: 'asc', topN: 'desc' };
const MATCH_TIE_KEYS = new Set(['kill', 'killNum', 'place']);

/* ---------- generic helpers ---------- */

function T(x) {
  const n = Number(x);
  return Number.isFinite(n) ? Math.round(n * 10) : 0;
}

function num(v) {
  const n = Number(v);
  return Number.isFinite(n) ? n : null;
}

function pts(t) { return t / 10; }

function normHex(v) {
  let s = String(v == null ? '' : v).trim().toLowerCase();
  if (/^#[0-9a-f]{3}$/.test(s)) s = '#' + s[1] + s[1] + s[2] + s[2] + s[3] + s[3];
  return /^#[0-9a-f]{6}$/.test(s) ? s : null;
}

function nextTagColor(tags) {
  const used = new Set(tags.map(t => t.color));
  for (const c of TAG_COLORS) if (!used.has(c)) return c;
  return TAG_COLORS[tags.length % TAG_COLORS.length];
}

function isoFromCloud(v) {
  if (v == null) return null;
  let ms = v;
  if (typeof v === 'object') ms = v.$date != null ? v.$date : v;
  const d = new Date(Number(ms) || ms);
  return Number.isNaN(d.getTime()) ? null : d.toISOString();
}

function cnNum(n) {
  const digits = '零一二三四五六七八九';
  if (!(n > 0) || n >= 100) return String(n);
  if (n < 10) return digits[n];
  if (n < 20) return '十' + (n % 10 ? digits[n % 10] : '');
  return digits[Math.floor(n / 10)] + '十' + (n % 10 ? digits[n % 10] : '');
}

function randHex(len) {
  return crypto.randomUUID().replace(/-/g, '').slice(0, len || 32);
}

/* ---------- normalization (mirrors the page) ---------- */

function fillPlacement(tiers) {
  const obj = {};
  for (let i = 1; i <= MAX_RANK; i++) obj[String(i)] = 0;
  for (const [place, value] of tiers) obj[String(place)] = value;
  return obj;
}

function defaultPlacement(mode) {
  return fillPlacement(mode === 'solo' ? [[1, 2.5], [2, 1], [3, 0.5], [4, 0.5]]
    : [[1, 4], [2, 2], [3, 1], [4, 1]]);
}

function defaultWudaoPlacement(mode) {
  return fillPlacement(mode === 'solo' ? [[1, 2], [2, 1], [3, 0.5], [4, 0.5]]
    : [[1, 8], [2, 4], [3, 2], [4, 2]]);
}

function defaultKillCoef() {
  const obj = {};
  for (let i = 1; i <= MAX_RANK; i++) obj[String(i)] = 1;
  return obj;
}

function defaultMatchPoint(mode) {
  return {
    enabled: false,
    threshold: mode === 'solo' ? 16 : 36,
    maxMatches: 8,
    bonusEnabled: true,
    bonusStep: mode === 'solo' ? 0.5 : 1,
    sameGameCanWin: false,
    championOverride: null,
  };
}

function defaultTieBreak(mode) {
  const points = [{ k: 'carry', dir: 'asc' }];
  if (mode !== 'trio') points.push({ k: 'firstScore', dir: 'asc' });
  points.push(
    { k: 'kills', dir: 'desc' },
    { k: 'bestScore', dir: 'desc' },
    { k: 'bestKills', dir: 'desc' },
    { k: 'lastScore', dir: 'desc' },
    { k: 'lastKills', dir: 'desc' },
    { k: 'lastPlace', dir: 'asc' },
  );
  return { points, mp: [{ k: 'carry', dir: 'asc' }] };
}

function defaultMatchTie() {
  return [{ k: 'kill', dir: 'desc' }, { k: 'place', dir: 'asc' }];
}

function normalizeScoring(raw, mode) {
  raw = raw && typeof raw === 'object' ? raw : {};
  const kp = num(raw.killPoints);
  const killPoints = kp != null && kp >= 0 ? kp : 1;

  function table(key, factory) {
    const src = raw[key] && typeof raw[key] === 'object' ? raw[key] : null;
    if (!src) {
      const base = factory(mode);
      const out = {};
      for (let i = 1; i <= MAX_RANK; i++) out[String(i)] = Number(base[String(i)]) || 0;
      return out;
    }
    const out = {};
    for (let i = 1; i <= MAX_RANK; i++) {
      const v = num(src[String(i)]);
      out[String(i)] = v != null ? v : 0;
    }
    return out;
  }

  const coefSrc = raw.killCoef && typeof raw.killCoef === 'object' ? raw.killCoef : {};
  const coef = {};
  for (let i = 1; i <= MAX_RANK; i++) {
    const v = num(coefSrc[String(i)]);
    coef[String(i)] = v != null && v >= 0 ? v : 1;
  }
  return { killPoints, placement: table('placement', defaultPlacement),
    wudaoPlacement: table('wudaoPlacement', defaultWudaoPlacement), killCoef: coef };
}

function normalizeTieBreak(raw, mode) {
  const def = defaultTieBreak(mode);
  if (!raw || typeof raw !== 'object') return JSON.parse(JSON.stringify(def));
  const result = {};
  for (const branch of ['points', 'mp']) {
    const rules = raw[branch];
    if (!Array.isArray(rules)) {
      result[branch] = def[branch].map(x => ({ k: x.k, dir: x.dir }));
      continue;
    }
    const cleaned = [];
    for (const r of rules) {
      if (!r || typeof r !== 'object' || !TIE_KEYS.has(r.k)) continue;
      const item = { k: r.k, dir: (r.dir === 'asc' || r.dir === 'desc') ? r.dir : TIE_DEF_DIR[r.k] };
      if (r.k === 'topN') {
        const n = num(r.n);
        item.n = Math.max(1, Math.min(MAX_RANK, n != null ? Math.floor(n) : 8));
      }
      cleaned.push(item);
    }
    result[branch] = cleaned;
  }
  const legacy = result.points.length === 2 && result.points[0].k === 'firstScore' &&
    result.points[0].dir === 'asc' && result.points[1].k === 'kills' && result.points[1].dir === 'desc';
  if (legacy) result.points = def.points.map(x => ({ k: x.k, dir: x.dir }));
  return result;
}

function normalizeMatchTie(raw) {
  const def = defaultMatchTie();
  if (!Array.isArray(raw)) return def;
  const seen = new Set();
  const cleaned = [];
  for (const r of raw) {
    if (!r || typeof r !== 'object' || !MATCH_TIE_KEYS.has(r.k) || seen.has(r.k)) continue;
    seen.add(r.k);
    const fallback = r.k === 'killNum' ? 'desc' : (def.find(x => x.k === r.k) || { dir: 'desc' }).dir;
    cleaned.push({ k: r.k, dir: (r.dir === 'asc' || r.dir === 'desc') ? r.dir : fallback });
  }
  return cleaned;
}

function normalizeMatchPoint(raw, mode) {
  const def = defaultMatchPoint(mode);
  if (!raw || typeof raw !== 'object') return def;
  const mp = {
    enabled: !!raw.enabled,
    threshold: def.threshold,
    maxMatches: 8,
    bonusEnabled: raw.bonusEnabled !== false,
    bonusStep: def.bonusStep,
    sameGameCanWin: !!raw.sameGameCanWin,
    championOverride: null,
  };
  const th = num(raw.threshold);
  if (th != null && th > 0) mp.threshold = th;
  const mx = num(raw.maxMatches);
  if (mx != null && mx > 0) mp.maxMatches = Math.floor(mx);
  const st = num(raw.bonusStep);
  if (st != null && st >= 0) mp.bonusStep = st;
  if (raw.championOverride && typeof raw.championOverride === 'object' &&
      typeof raw.championOverride.compId === 'string') {
    mp.championOverride = { compId: raw.championOverride.compId };
  }
  return mp;
}

function normalizeTags(raw, competitors) {
  const tags = [];
  const seen = new Set();
  for (const t of Array.isArray(raw.tags) ? raw.tags : []) {
    if (!t || typeof t !== 'object' || typeof t.name !== 'string') continue;
    const name = t.name.trim();
    if (!name || seen.has(name)) continue;
    seen.add(name);
    tags.push({ name, color: normHex(t.color) || nextTagColor(tags) });
  }
  for (const c of competitors || []) {
    if (c.tag && !seen.has(c.tag)) {
      seen.add(c.tag);
      tags.push({ name: c.tag, color: nextTagColor(tags) });
    }
  }
  return tags;
}

function normalizeEvent(raw) {
  const mode = raw.mode === 'trio' ? 'trio' : 'solo';
  const ev = {
    id: String(raw.id || ''),
    name: String(raw.name || '未命名赛事'),
    nameEn: String(raw.nameEn || '').trim().slice(0, 120),
    mode,
    notes: String(raw.notes || ''),
    notesEn: String(raw.notesEn || ''),
    locked: !!raw.locked,
    manualOrder: Array.isArray(raw.manualOrder) ? raw.manualOrder.filter(x => typeof x === 'string') : [],
    scoring: normalizeScoring(raw.scoring, mode),
    matchPoint: normalizeMatchPoint(raw.matchPoint, mode),
    tieBreak: normalizeTieBreak(raw.tieBreak, mode),
    matchTie: normalizeMatchTie(raw.matchTie),
    competitors: [],
    tags: [],
    groups: [],
    matches: [],
  };

  for (const c of Array.isArray(raw.competitors) ? raw.competitors : []) {
    if (!c || typeof c !== 'object' || !c.id) continue;
    let name = c.name;
    if (name === 'BWG.Bgreen') name = 'BWG.Bgeen';
    let members = Array.isArray(c.members) ? c.members.filter(x => typeof x === 'string') : [];
    members = members.map(m => m === 'Bgreen' ? 'Bgeen' : m);
    let logo = typeof c.logo === 'string' ? c.logo : null;
    if (logo && logo.indexOf('assets/') === 0) logo = SITE_URL + '/' + logo;
    const carry = num(c.carry);
    ev.competitors.push({
      id: String(c.id),
      name: String(name || ''),
      tag: c.tag ? (String(c.tag).trim() || null) : null,
      logo,
      members,
      group: c.group ? (String(c.group).trim() || null) : null,
      carry: carry != null && carry >= 0 ? carry : 0,
    });
  }

  ev.tags = normalizeTags(raw, ev.competitors);

  for (const g of Array.isArray(raw.groups) ? raw.groups : []) {
    if (typeof g === 'string' && g.trim() && !ev.groups.includes(g.trim())) ev.groups.push(g.trim());
  }
  for (const c of ev.competitors) {
    if (c.group && !ev.groups.includes(c.group)) ev.groups.push(c.group);
  }

  for (const m of Array.isArray(raw.matches) ? raw.matches : []) {
    if (!m || typeof m !== 'object') continue;
    const type = m.type === 'wudao' ? 'wudao' : 'tianti';
    const map = (typeof m.map === 'string' && m.map.trim()) ? m.map.trim() : (type === 'wudao' ? WUDAO_MAP : null);
    const groups = [];
    for (const g of Array.isArray(m.groups) ? m.groups : []) {
      if (typeof g === 'string' && g && !groups.includes(g)) groups.push(g);
    }
    for (const g of groups) if (!ev.groups.includes(g)) ev.groups.push(g);
    const results = {};
    const rawResults = m.results && typeof m.results === 'object' ? m.results : {};
    for (const cid of Object.keys(rawResults)) {
      const r = rawResults[cid];
      if (!r || typeof r !== 'object') continue;
      let kills = null;
      if (r.kills != null && r.kills !== '') {
        const n = num(r.kills);
        kills = n != null ? Math.max(0, Math.floor(n)) : 0;
      }
      let placement = null;
      if (r.placement != null && r.placement !== '') {
        const n = num(r.placement);
        placement = n != null ? Math.floor(n) : null;
      }
      if (kills != null || placement != null) results[String(cid)] = { kills, placement };
    }
    let mvp = null;
    if (m.mvp && typeof m.mvp === 'object' && typeof m.mvp.compId === 'string' && m.mvp.compId) {
      mvp = { compId: m.mvp.compId,
        member: typeof m.mvp.member === 'string' && m.mvp.member ? m.mvp.member : null };
    }
    ev.matches.push({
      id: String(m.id || ''),
      name: String(m.name || ''),
      type,
      map,
      groups,
      results,
      mvp,
      topPick: typeof m.topPick === 'string' && m.topPick ? m.topPick : null,
      manualOrder: Array.isArray(m.manualOrder) ? m.manualOrder.filter(x => typeof x === 'string') : [],
      finished: !!m.finished,
    });
  }
  return ev;
}

/* ---------- scoring (mirrors computeStandings) ---------- */

function participates(m, c) {
  if (!m.groups || m.groups.length === 0) return true;
  return c.group != null && m.groups.includes(c.group);
}

function betterGame(a, b) {
  if (a.totalT !== b.totalT) return a.totalT > b.totalT;
  if (a.killT !== b.killT) return a.killT > b.killT;
  const pa = a.placement == null ? 9999 : a.placement;
  const pb = b.placement == null ? 9999 : b.placement;
  return pa < pb;
}

function tieValue(row, key, n) {
  const games = row.games;
  const first = () => {
    for (const g of games) if (g.participated && g.hasResult) return g;
    return null;
  };
  const last = () => {
    for (let i = games.length - 1; i >= 0; i--) {
      const g = games[i];
      if (g.participated && g.hasResult) return g;
    }
    return null;
  };
  switch (key) {
    case 'carry': return row.carryT;
    case 'kills': return row.killTotal;
    case 'bestScore': return row.bestT;
    case 'bestKills': return row.bestKills;
    case 'firstScore': { const g = first(); return g ? g.totalT : null; }
    case 'firstPlace': { const g = first(); return g && g.placement != null ? g.placement : null; }
    case 'lastScore': { const g = last(); return g ? g.totalT : null; }
    case 'lastKills': { const g = last(); return g ? g.kills : null; }
    case 'lastPlace': { const g = last(); return g && g.placement != null ? g.placement : null; }
    case 'topN': {
      const m = n || 8;
      let played = false;
      let count = 0;
      for (const g of games) {
        if (!g.participated || !g.hasResult) continue;
        played = true;
        if (g.placement != null && g.placement <= m) count++;
      }
      return played ? count : null;
    }
    default: return null;
  }
}

function cmpRows(a, b, rules) {
  if (b.totalT !== a.totalT) return b.totalT - a.totalT;
  for (const r of rules || []) {
    const av = tieValue(a, r.k, r.n);
    const bv = tieValue(b, r.k, r.n);
    if (av === bv) continue;
    if (av == null) return 1;
    if (bv == null) return -1;
    return r.dir === 'asc' ? av - bv : bv - av;
  }
  return 0;
}

function computeStandings(ev) {
  const mp = ev.matchPoint;
  const scoring = ev.scoring;
  const killPtT = T(scoring.killPoints);
  const placeT = {}, wudaoT = {}, coefT = {};
  for (let i = 1; i <= MAX_RANK; i++) {
    placeT[i] = T(scoring.placement[String(i)]);
    wudaoT[i] = T(scoring.wudaoPlacement[String(i)]);
    coefT[i] = T(scoring.killCoef[String(i)]);
  }
  const stepT = T(mp.bonusStep);
  const thT = T(mp.threshold);
  const usingMP = mp.enabled;

  const matchMetas = ev.matches.map((m, i) => ({
    id: m.id, index: i, bestT: null, topPick: null, topId: null, tiedIds: [],
    decidedChampionId: null, championId: null, orphanResults: 0, duplicatePlacements: 0,
  }));

  let rows = ev.competitors.map(comp => {
    const carryT = T(comp.carry);
    let cumT = carryT;
    let gamesSinceOpen = 0;
    let openedAtIndex = (usingMP && carryT >= thT) ? -1 : null;
    let openedMatchId = null;
    let killTotal = 0, placeTotalT = 0, bonusTotalT = 0;
    let bestT = 0, bestKills = 0, lastT = 0, played = 0;
    const games = [];
    ev.matches.forEach((m, i) => {
      const isWudao = m.type === 'wudao';
      if (!participates(m, comp)) {
        games.push({
          matchId: m.id, matchIndex: i, participated: false, hasResult: false, wudao: isWudao,
          kills: 0, placement: null, killT: 0, placeT: 0, bonusT: 0, coefT: T(1), totalT: 0,
          cumT, openedBefore: openedAtIndex != null, openedAfter: openedAtIndex != null,
        });
        return;
      }
      const r = m.results[comp.id] || {};
      const hasKills = !isWudao && r.kills != null && r.kills !== '';
      const hasPlace = r.placement != null && r.placement !== '';
      const hasResult = isWudao ? hasPlace : (hasKills || hasPlace);
      const openedBefore = openedAtIndex != null;
      if (openedBefore) gamesSinceOpen++;
      const bonusT = (usingMP && mp.bonusEnabled && openedBefore) ? gamesSinceOpen * stepT : 0;
      const kills = hasKills ? Math.max(0, Math.floor(Number(r.kills)) || 0) : 0;
      const placement = hasPlace ? Math.floor(Number(r.placement)) : null;
      const coef = (placement != null && coefT[placement] != null) ? coefT[placement] : T(1);
      const killT = hasResult ? Math.round(kills * killPtT * coef / 10) : 0;
      const table = isWudao ? wudaoT : placeT;
      const placePt = (placement != null && table[placement] != null) ? table[placement] : 0;
      const totalT = killT + placePt + bonusT;
      cumT += totalT;
      let openedAfter = openedBefore;
      if (usingMP && !openedBefore && cumT >= thT) {
        openedAtIndex = i;
        openedMatchId = m.id;
        openedAfter = true;
      }
      if (hasResult) {
        played++;
        killTotal += kills;
        placeTotalT += placePt;
        bonusTotalT += bonusT;
        lastT = totalT;
        if (totalT > bestT || (totalT === bestT && kills > bestKills)) bestT = totalT;
        if (kills > bestKills) bestKills = kills;
      }
      games.push({
        matchId: m.id, matchIndex: i, participated: true, hasResult, wudao: isWudao,
        kills, placement, killT, placeT: placePt, bonusT, coefT: coef, totalT, cumT,
        openedBefore, openedAfter,
      });
    });
    return {
      id: comp.id, comp, group: comp.group, games, played, carryT, totalT: cumT,
      killTotal, placeTotalT, bonusTotalT, bestT, bestKills, lastT,
      openedAtIndex, openedMatchId, rank: 0, tied: false, isChampion: false,
    };
  });

  const byId = {};
  for (const r of rows) byId[r.id] = r;
  const tieRules = mp.enabled ? ev.tieBreak.mp : ev.tieBreak.points;
  const posOf = {};
  ev.manualOrder.forEach((id, i) => { posOf[id] = i; });
  const cmp = (a, b) => cmpRows(a, b, tieRules);
  const cmpFull = (a, b) => {
    const c = cmp(a, b);
    if (c !== 0) return c;
    const pa = posOf[a.id], pb = posOf[b.id];
    if (pa == null && pb == null) return 0;
    if (pa == null) return 1;
    if (pb == null) return -1;
    return pa - pb;
  };
  rows.sort(cmpFull);

  let champId = null;
  let touched = {};
  let tieGroups = [];
  const sameRank = (a, b) => {
    if (champId && (a.id === champId || b.id === champId)) return false;
    return cmp(a, b) === 0 && !touched[a.id] && !touched[b.id];
  };
  const layout = () => {
    touched = {};
    tieGroups = [];
    for (let i = 0; i < rows.length;) {
      if (rows[i].id === champId) { i++; continue; }
      let j = i;
      while (j + 1 < rows.length && rows[j + 1].id !== champId && cmp(rows[j + 1], rows[i]) === 0) j++;
      if (j > i) {
        const ids = [];
        for (let k = i; k <= j; k++) ids.push(rows[k].id);
        const hit = ids.some(id => posOf[id] != null);
        if (hit) ids.forEach(id => { touched[id] = 1; });
        tieGroups.push({ ids, resolved: hit });
      }
      i = j + 1;
    }
    rows.forEach((r, i) => {
      r.rank = (i > 0 && sameRank(rows[i - 1], r)) ? rows[i - 1].rank : i + 1;
    });
    rows.forEach((r, i) => {
      r.tied = (i > 0 && sameRank(rows[i - 1], r)) || (i + 1 < rows.length && sameRank(rows[i + 1], r));
    });
  };
  layout();

  matchMetas.forEach((meta, i) => {
    const m = ev.matches[i];
    const parts = ev.competitors.filter(c => participates(m, c));
    const partSet = new Set(parts.map(c => c.id));
    const seenPlace = {};
    for (const cid of Object.keys(m.results)) {
      if (!partSet.has(cid)) { meta.orphanResults++; continue; }
      const p = m.results[cid].placement;
      if (p != null) (seenPlace[p] = seenPlace[p] || []).push(cid);
    }
    const dup = new Set();
    for (const p of Object.keys(seenPlace)) {
      if (seenPlace[p].length > 1) seenPlace[p].forEach(cid => dup.add(cid));
    }
    meta.duplicatePlacements = dup.size;
    let bestT = -1;
    for (const row of rows) {
      const g = row.games[i];
      if (g.participated && g.hasResult && g.totalT > bestT) bestT = g.totalT;
    }
    meta.bestT = bestT > 0 ? bestT : null;
    meta.tiedIds = [];
    if (meta.bestT != null) {
      for (const row of rows) {
        const g = row.games[i];
        if (g.participated && g.hasResult && g.totalT === meta.bestT) meta.tiedIds.push(row.id);
      }
    }
    meta.rowTopPick = null;
    if (m.topPick && meta.tiedIds.includes(m.topPick)) meta.topPick = m.topPick;
    meta.participantIds = parts.map(c => c.id);
  });

  let champion = null;
  let ambiguous = false;
  if (usingMP) {
    for (let i = 0; i < ev.matches.length && !champion; i++) {
      let best = null, bestRow = null, amb = false;
      for (const row of rows) {
        const g = row.games[i];
        if (!g.participated || !g.hasResult) continue;
        if (!best) { best = g; bestRow = row; continue; }
        if (betterGame(g, best)) { best = g; bestRow = row; amb = false; }
        else if (!betterGame(best, g)) amb = true;
      }
      if (!bestRow) continue;
      matchMetas[i].topId = bestRow.id;
      const g = bestRow.games[i];
      const canWin = g.openedBefore || (mp.sameGameCanWin && g.openedAfter);
      if (!canWin) continue;
      if (amb) { ambiguous = true; break; }
      champion = { compId: bestRow.id, matchId: matchMetas[i].id, matchIndex: i, source: 'auto' };
      matchMetas[i].decidedChampionId = bestRow.id;
      matchMetas[i].championId = bestRow.id;
    }
  }

  const override = mp.championOverride;
  if (usingMP && override && byId[override.compId]) {
    if (!champion || champion.compId !== override.compId) {
      matchMetas.forEach(meta => { meta.decidedChampionId = null; meta.championId = null; });
      champion = { compId: override.compId, matchId: null, matchIndex: null, source: 'override' };
    }
  }

  if (usingMP && !champion && ev.matches.length >= mp.maxMatches && rows.length) {
    const top = rows[0];
    if (!top.tied) champion = { compId: top.id, matchId: null, matchIndex: null, source: 'points' };
  }

  if (champion && byId[champion.compId]) {
    const champRow = byId[champion.compId];
    champRow.isChampion = true;
    rows = [champRow].concat(rows.filter(r => r !== champRow));
    champId = champRow.id;
    layout();
  }

  return { rows, byId, matches: matchMetas, champion, ambiguous, tieRules, usingMP };
}

function matchRankRows(ev, S, i) {
  const m = ev.matches[i];
  const isWudao = m.type === 'wudao';
  const rules = Array.isArray(ev.matchTie) ? ev.matchTie : defaultMatchTie();
  const val = (g, k) => {
    if (k === 'kill') return g.killT;
    if (k === 'killNum') return g.kills;
    if (k === 'place') return g.placement == null ? 9999 : g.placement;
    return 0;
  };
  const cmp = (a, b) => {
    if (b.g.totalT !== a.g.totalT) return b.g.totalT - a.g.totalT;
    if (!isWudao) {
      for (const r of rules) {
        const va = val(a.g, r.k), vb = val(b.g, r.k);
        if (va !== vb) return r.dir === 'asc' ? va - vb : vb - va;
      }
    }
    return 0;
  };
  const rows = [];
  for (const c of ev.competitors) {
    if (!participates(m, c)) continue;
    const g = S.byId[c.id].games[i];
    if (g.hasResult) rows.push({ id: c.id, comp: c, g });
  }
  const posOf = {};
  m.manualOrder.forEach((id, k) => { posOf[id] = k; });
  const cmpFull = (a, b) => {
    const c = cmp(a, b);
    if (c !== 0) return c;
    const pa = posOf[a.id], pb = posOf[b.id];
    if (pa == null && pb == null) return 0;
    if (pa == null) return 1;
    if (pb == null) return -1;
    return pa - pb;
  };
  rows.sort(cmpFull);
  const touched = {};
  for (let k = 0; k < rows.length;) {
    let j = k;
    while (j + 1 < rows.length && cmp(rows[j + 1], rows[k]) === 0) j++;
    if (j > k) {
      const ids = rows.slice(k, j + 1).map(r => r.id);
      if (ids.some(id => posOf[id] != null)) ids.forEach(id => { touched[id] = 1; });
    }
    k = j + 1;
  }
  const same = (a, b) => cmp(a, b) === 0 && !touched[a.id] && !touched[b.id];
  rows.forEach((r, k) => {
    r.rank = (k > 0 && same(rows[k - 1], r)) ? rows[k - 1].rank : k + 1;
    r.tied = (k > 0 && same(rows[k - 1], r)) || (k + 1 < rows.length && same(rows[k + 1], r));
  });
  return rows;
}

function topCompId(meta) {
  if (!meta || meta.bestT == null) return null;
  if (meta.topPick) return meta.topPick;
  return meta.tiedIds.length === 1 ? meta.tiedIds[0] : null;
}

function mvpInfo(ev, m, meta, S, i) {
  if (!meta || meta.bestT == null) return null;
  const wudao = m.type === 'wudao';
  const label = wudao ? '武道冠军' : '战神';
  const topId = topCompId(meta);
  if (!topId) {
    return { pending: true, label, gamePoints: pts(meta.bestT),
      tiedCount: meta.tiedIds.length, tiedCompetitorIds: meta.tiedIds.slice() };
  }
  const row = S.byId[topId];
  if (!row) return null;
  const comp = row.comp;
  const g = row.games[i];
  if (wudao || ev.mode === 'solo') {
    return { competitorId: comp.id, competitor: comp.name, name: comp.name, member: null,
      label, pending: false, gamePoints: pts(meta.bestT), kills: g.kills, placement: g.placement };
  }
  const picked = (m.mvp && m.mvp.compId === topId && m.mvp.member &&
    comp.members.includes(m.mvp.member)) ? m.mvp.member : null;
  return { competitorId: comp.id, competitor: comp.name,
    name: picked ? (comp.name + '.' + picked) : comp.name, member: picked,
    label, pending: false, gamePoints: pts(meta.bestT), kills: g.kills, placement: g.placement };
}

function gameJson(g) {
  return {
    matchId: g.matchId, matchNumber: g.matchIndex + 1,
    participated: g.participated, hasResult: g.hasResult,
    type: g.wudao ? 'wudao' : 'tianti',
    kills: g.kills, placement: g.placement,
    killPoints: pts(g.killT), placementPoints: pts(g.placeT),
    bonusPoints: pts(g.bonusT), gamePoints: pts(g.totalT),
    cumulativePoints: pts(g.cumT),
    matchPointBefore: g.openedBefore, matchPointAfter: g.openedAfter,
  };
}


function buildEventPayload(rawEvent, doc, vis, folder) {
  const ev = normalizeEvent(rawEvent);
  if (!ev.id || ev.competitors.length === 0) return null;
  const S = computeStandings(ev);
  const byComp = {};
  ev.competitors.forEach(c => { byComp[c.id] = c; });
  const matches = [];
  const mvps = [];
  const pending = [];
  ev.matches.forEach((m, i) => {
    const meta = S.matches[i];
    const rankRows = matchRankRows(ev, S, i);
    const results = rankRows.map(rr => {
      const g = rr.g;
      const comp = rr.comp;
      return {
        rank: rr.rank, tied: rr.tied,
        competitorId: comp.id, name: comp.name, tag: comp.tag, logo: comp.logo, group: comp.group,
        kills: g.kills, placement: g.placement,
        killPoints: pts(g.killT), placementPoints: pts(g.placeT), bonusPoints: pts(g.bonusT),
        gamePoints: pts(g.totalT), cumulativePoints: pts(g.cumT),
        matchPointBefore: g.openedBefore, matchPointAfter: g.openedAfter,
      };
    });
    const entered = new Set(results.map(r => r.competitorId));
    const participantIds = ev.competitors.filter(c => participates(m, c)).map(c => c.id);
    const mvp = mvpInfo(ev, m, meta, S, i);
    const topId = topCompId(meta);
    let top = null;
    if (meta.bestT != null) {
      if (topId) {
        top = { competitorId: topId, competitor: byComp[topId].name,
          gamePoints: pts(meta.bestT), tiedCount: meta.tiedIds.length,
          resolvedByPick: !!meta.topPick };
      } else {
        top = { pending: true, gamePoints: pts(meta.bestT),
          tiedCompetitorIds: meta.tiedIds.slice(), tiedCount: meta.tiedIds.length };
      }
    }
    let champion = null;
    if (meta.championId && byComp[meta.championId]) {
      const c = byComp[meta.championId];
      champion = { competitorId: c.id, name: c.name, tag: c.tag };
    }
    const matchNumber = i + 1;
    matches.push({
      id: m.id, number: matchNumber, label: '第' + cnNum(matchNumber) + '局',
      name: m.name, map: m.map, type: m.type, typeLabel: TYPE_LABEL[m.type], finished: m.finished,
      groups: m.groups, participantCount: participantIds.length, participantIds,
      pendingCompetitorIds: participantIds.filter(id => !entered.has(id)),
      orphanResults: meta.orphanResults, duplicatePlacementResults: meta.duplicatePlacements,
      top, mvp, champion, results,
    });
    if (mvp && !mvp.pending) {
      mvps.push({
        eventId: ev.id, eventName: ev.name, eventNameEn: ev.nameEn,
        mode: ev.mode, modeLabel: MODE_LABEL[ev.mode], folder,
        matchId: m.id, matchNumber, matchLabel: '第' + cnNum(matchNumber) + '局',
        map: m.map, type: m.type,
        competitorId: mvp.competitorId, competitor: mvp.competitor, member: mvp.member,
        name: mvp.name, label: mvp.label, gamePoints: mvp.gamePoints,
        kills: mvp.kills, placement: mvp.placement,
      });
    }
    if (mvp && mvp.pending) {
      pending.push({
        eventId: ev.id, eventName: ev.name, eventNameEn: ev.nameEn,
        mode: ev.mode, modeLabel: MODE_LABEL[ev.mode], folder,
        matchId: m.id, matchNumber, matchLabel: '第' + cnNum(matchNumber) + '局',
        map: m.map, type: m.type, label: mvp.label, gamePoints: mvp.gamePoints,
        tiedCompetitorIds: mvp.tiedCompetitorIds,
      });
    }
  });

  const standings = S.rows.map(r => {
    const comp = r.comp;
    return {
      rank: r.rank, tied: r.tied, isChampion: r.isChampion,
      competitorId: comp.id, name: comp.name, tag: comp.tag, logo: comp.logo,
      members: comp.members, group: comp.group,
      carryPoints: pts(r.carryT), played: r.played, kills: r.killTotal,
      killPoints: pts(r.games.reduce((sum, g) => sum + g.killT, 0)),
      placementPoints: pts(r.placeTotalT), bonusPoints: pts(r.bonusTotalT),
      totalPoints: pts(r.totalT), bestGamePoints: pts(r.bestT),
      bestGameKills: r.bestKills, lastGamePoints: pts(r.lastT),
      matchPoint: {
        opened: r.openedAtIndex != null,
        openedBeforeStart: r.openedAtIndex === -1,
        openedAtMatchNumber: (r.openedAtIndex != null && r.openedAtIndex >= 0) ? r.openedAtIndex + 1 : null,
        openedAtMatchId: r.openedMatchId,
      },
      games: r.games.map(gameJson),
    };
  });

  let champion = null;
  if (S.champion && byComp[S.champion.compId]) {
    const c = byComp[S.champion.compId];
    champion = {
      competitorId: c.id, name: c.name, tag: c.tag,
      matchId: S.champion.matchId,
      matchNumber: S.champion.matchIndex != null ? S.champion.matchIndex + 1 : null,
      source: S.champion.source,
    };
    standings.forEach(row => {
      if (row.competitorId === champion.competitorId) row.isChampion = true;
    });
  }

  const visibilityTags = Array.isArray(vis && vis.tags) ? vis.tags.filter(t => typeof t === 'string' && t) : [];
  const updatedAt = isoFromCloud(doc.updatedAt);
  const eventMeta = {
    id: ev.id, name: ev.name, nameEn: ev.nameEn,
    mode: ev.mode, modeLabel: MODE_LABEL[ev.mode],
    folder, tags: ev.tags, locked: ev.locked,
    groups: ev.groups, notes: ev.notes, notesEn: ev.notesEn,
    competitorCount: ev.competitors.length, matchCount: ev.matches.length,
    finishedMatches: ev.matches.filter(m => m.finished).length,
    matchPointEnabled: ev.matchPoint.enabled,
    scoring: ev.scoring, matchPoint: ev.matchPoint,
    tieBreak: ev.tieBreak, matchTie: ev.matchTie, manualOrder: ev.manualOrder,
    sourceFile: null, updatedAt,
    eventId: String(doc.eventId || ev.id),
    docId: String(doc._id || ''),
    library: {
      docId: String(doc._id || ''),
      folder: String(doc.folder || ''),
      tags: visibilityTags,
      rev: Number(doc.rev || 0) || 0,
      publishedAt: isoFromCloud(doc.publishedAt),
      order: Number((vis && vis.order) != null ? vis.order : doc.order) || 0,
    },
  };
  const payload = {
    apiVersion: API_VERSION, generatedAt: null, siteUrl: SITE_URL,
    event: eventMeta, competitors: ev.competitors.map(c => ({ ...c })),
    champion, ambiguousChampion: S.ambiguous, standings, matches,
  };
  const summary = {
    id: ev.id, name: ev.name, nameEn: ev.nameEn,
    mode: ev.mode, modeLabel: MODE_LABEL[ev.mode],
    folder, tags: ev.tags, locked: ev.locked,
    competitors: ev.competitors.length, matches: ev.matches.length,
    finishedMatches: eventMeta.finishedMatches,
    matchPointEnabled: ev.matchPoint.enabled,
    champion: champion ? { ...champion } : null,
    mvpCount: mvps.length, updatedAt, sourceFile: null,
    eventId: String(doc.eventId || ev.id),
    docId: String(doc._id || ''),
    libraryTags: visibilityTags,
    rev: Number(doc.rev || 0) || 0,
    publishedAt: isoFromCloud(doc.publishedAt),
    apiUrl: SITE_URL + '/api/v1/events/' + String(doc._id || '') + '.json',
    aiUrl: SITE_URL + '/api/v1/events/' + String(doc._id || '') + '.json?view=ai',
  };
  return { payload, summary, mvps, pending };
}

function compactPayload(payload) {
  const ev = payload.event || {};
  const champion = payload.champion || null;
  const standings = (payload.standings || []).map(r => ({
    rank: r.rank,
    tied: r.tied,
    competitor: r.name,
    members: r.members || [],
    points: r.totalPoints,
    kills: r.kills,
    played: r.played,
    champion: !!r.isChampion,
  }));
  const games = (payload.matches || []).map(m => {
    let mvp = null;
    if (m.mvp) {
      mvp = m.mvp.pending
        ? { pending: true, label: m.mvp.label, tiedCompetitors: m.mvp.tiedCompetitorIds || [] }
        : {
            name: m.mvp.name,
            competitor: m.mvp.competitor,
            member: m.mvp.member,
            label: m.mvp.label,
            points: m.mvp.gamePoints,
            kills: m.mvp.kills,
            placement: m.mvp.placement,
          };
    }
    return {
      game: m.number,
      label: m.label,
      customName: m.name || null,
      map: m.map,
      type: m.type,
      typeLabel: m.typeLabel,
      mvp,
      results: (m.results || []).map(r => ({
        rank: r.rank,
        competitor: r.name,
        kills: r.kills,
        placement: r.placement,
        points: r.gamePoints,
        cumulativePoints: r.cumulativePoints,
      })),
    };
  });
  const docId = ev.docId || '';
  return {
    apiVersion: payload.apiVersion,
    generatedAt: payload.generatedAt,
    view: 'ai',
    event: {
      name: ev.name,
      nameEn: ev.nameEn,
      mode: ev.mode,
      modeLabel: ev.modeLabel,
      folder: ev.folder,
      champion: champion ? champion.name : null,
      competitorId: champion ? champion.competitorId : null,
      docId,
      eventId: ev.eventId || ev.id,
      updatedAt: ev.updatedAt,
      fullUrl: SITE_URL + '/api/v1/events/' + docId + '.json',
    },
    standings,
    games,
    fieldGuide: {
      'event.name': '赛事名称 / Event name',
      'event.mode': 'solo=单排，trio=三排 / solo or trio',
      'event.champion': '冠军队伍或选手 / Champion team or player',
      'standings[].competitor': '队伍或选手名称 / Team or player name',
      'standings[].points': '最终积分 / Final points',
      'standings[].kills': '总击败数 / Total kills',
      'games[].game': '第几局，从 1 开始 / Game number (1-based)',
      'games[].map': '地图 / Map',
      'games[].mvp.name': '本局战神或武道冠军显示名 / Match MVP or champion display name',
      'games[].results[].competitor': '本局该队伍或选手名称 / Team or player in this game',
      'games[].results[].points': '本局得分 / Points in this game',
    },
  };
}



/* ---------- detail endpoint runtime ---------- */

let tokenCache = null;
const detailCache = new Map();
const eventIdCache = new Map();

function parseEventValue(value) {
  if (!value) return null;
  if (typeof value === 'string') {
    try { return JSON.parse(value); } catch (e) { return null; }
  }
  if (typeof value === 'object' && !Array.isArray(value)) return value;
  return null;
}

function eventCompetitorCount(doc) {
  const ev = parseEventValue(doc && doc.event);
  const comps = ev && Array.isArray(ev.competitors) ? ev.competitors.length : 0;
  const matches = ev && Array.isArray(ev.matches) ? ev.matches.length : 0;
  return comps * 1000 + Math.min(matches, 999);
}

async function fetchWithTimeout(url, opts, ms) {
  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(), ms || 15000);
  try {
    return await fetch(url, { ...(opts || {}), signal: ctrl.signal });
  } finally {
    clearTimeout(timer);
  }
}

async function getToken() {
  if (tokenCache && tokenCache.token && tokenCache.expiresAt > Date.now() + 300000) {
    return tokenCache.token;
  }
  const res = await fetchWithTimeout(CB_BASE + '/auth/v1/signin/anonymously?client_id=' + ENV_ID, {
    method: 'POST',
    headers: {
      'content-type': 'text/plain;charset=UTF-8',
      'x-request-id': randHex(32),
      'x-device-id': DEVICE_ID,
      'X-SDK-Version': SDK_VERSION,
      'Origin': SITE_URL,
      'Referer': SITE_URL + '/',
      'Accept-Language': 'zh-CN',
    },
    body: '{}',
  }, 12000);
  const data = await res.json().catch(() => null);
  if (!res.ok || !data || !data.access_token) {
    throw new Error('CloudBase anonymous sign-in failed: HTTP ' + res.status);
  }
  const seconds = Number(data.expires_in) || 7200;
  tokenCache = { token: data.access_token, expiresAt: Date.now() + seconds * 1000 };
  return tokenCache.token;
}

function cbHeaders() {
  return {
    'content-type': 'application/json;charset=UTF-8',
    'X-TCB-Region': REGION,
    'X-SDK-Version': SDK_VERSION,
    'x-seqid': randHex(14),
    'Origin': SITE_URL,
    'Referer': SITE_URL + '/',
    'Accept-Language': 'zh-CN',
  };
}

async function cbQuery(token, collectionName, params) {
  const body = {
    action: 'database.queryDocument', dataVersion: '2020-01-10', env: ENV_ID,
    collectionName, ...params, access_token: token,
  };
  const res = await fetchWithTimeout(CB_BASE + '/web?env=' + ENV_ID, {
    method: 'POST', headers: cbHeaders(), body: JSON.stringify(body),
  }, 15000);
  const data = await res.json().catch(() => null);
  if (res.status === 401 || res.status === 403) tokenCache = null;
  if (!res.ok) throw new Error('CloudBase query failed: HTTP ' + res.status);
  if (!data || data.code || !data.data || !Array.isArray(data.data.list)) {
    throw new Error('CloudBase query error: ' + String((data && (data.code || data.message)) || 'bad response'));
  }
  return data.data;
}

async function fetchDocById(token, docId) {
  const data = await cbQuery(token, 'published_events', {
    query: { _id: docId }, queryType: 'DOC', multi: false, projection: {},
  });
  return (data.list && data.list[0]) || null;
}

async function fetchDocsByEventId(token, eventId) {
  const data = await cbQuery(token, 'published_events', {
    query: { eventId }, queryType: 'WHERE', limit: 20, projection: {},
  });
  return data.list || [];
}

async function fetchVisibility(token, docId) {
  const data = await cbQuery(token, 'published_event_visibility', {
    query: { _id: docId }, queryType: 'DOC', multi: false,
    projection: { hidden: 1, tags: 1, order: 1 },
  });
  return (data.list && data.list[0]) || {};
}

async function getLiveDetail(key) {
  const cachedId = eventIdCache.get(key);
  if (cachedId && Date.now() - cachedId.at < CACHE_SECONDS * 1000) {
    const hit = detailCache.get(cachedId.docId);
    if (hit && Date.now() - hit.at < CACHE_SECONDS * 1000) {
      return { doc: hit.doc, vis: hit.vis, stale: false };
    }
  }
  const isDocId = /^[0-9a-f]{24,32}$/i.test(key);
  const cachedDocId = isDocId ? key : (cachedId && Date.now() - cachedId.at < CACHE_SECONDS * 1000 ? cachedId.docId : '');
  if (cachedDocId) {
    const hit = detailCache.get(cachedDocId);
    if (hit && Date.now() - hit.at < CACHE_SECONDS * 1000) {
      return { doc: hit.doc, vis: hit.vis, stale: false };
    }
  }
  const stale = cachedDocId ? detailCache.get(cachedDocId) : null;
  try {
    const token = await getToken();
    let doc = null;
    if (isDocId) {
      doc = await fetchDocById(token, key);
    } else {
      const docs = await fetchDocsByEventId(token, key);
      docs.sort((a, b) => {
        const ca = eventCompetitorCount(a), cb = eventCompetitorCount(b);
        if (ca !== cb) return cb - ca;
        return (Number(b.rev || 0) - Number(a.rev || 0));
      });
      doc = docs[0] || null;
    }
    if (!doc) return null;
    const vis = await fetchVisibility(token, String(doc._id));
    if (vis.hidden) {
      return null;
    }
    const rec = { doc, vis, at: Date.now() };
    detailCache.set(String(doc._id), rec);
    if (!isDocId) eventIdCache.set(key, { docId: String(doc._id), at: Date.now() });
    if (detailCache.size > 80) {
      const first = detailCache.keys().next().value;
      detailCache.delete(first);
    }
    return { doc, vis, stale: false };
  } catch (e) {
    if (stale) return { doc: stale.doc, vis: stale.vis, stale: true };
    throw e;
  }
}

const CORS = {
  'Access-Control-Allow-Origin': '*',
  'Access-Control-Allow-Methods': 'GET, HEAD, OPTIONS',
  'Access-Control-Allow-Headers': 'Content-Type',
  'Access-Control-Expose-Headers': 'X-API-Source, X-API-Generated-At, X-API-Stale, X-API-View',
};

function jsonResponse(body, status, extraHeaders) {
  const headers = {
    ...CORS,
    'Content-Type': 'application/json; charset=utf-8',
    'Cache-Control': 'public, max-age=' + CACHE_SECONDS,
    'X-Content-Type-Options': 'nosniff',
    ...(extraHeaders || {}),
  };
  return new Response(JSON.stringify(body), { status: status || 200, headers });
}

async function staticFallback(request, env, reason) {
  try {
    const url = new URL(request.url);
    const res = await env.ASSETS.fetch(new Request(url.toString(), { method: 'GET' }));
    if (!res.ok) throw new Error('asset ' + res.status);
    const headers = new Headers(res.headers);
    headers.set('Access-Control-Allow-Origin', '*');
    headers.set('Access-Control-Allow-Methods', 'GET, HEAD, OPTIONS');
    headers.set('Access-Control-Allow-Headers', 'Content-Type');
    headers.set('Access-Control-Expose-Headers', 'X-API-Source, X-API-Generated-At, X-API-Stale');
    headers.set('X-API-Source', 'snapshot');
    headers.set('X-API-Stale', '1');
    headers.set('X-API-Fallback', reason || 'cloudbase_error');
    headers.set('Cache-Control', 'public, max-age=' + CACHE_SECONDS);
    const modified = headers.get('Last-Modified');
    if (modified) headers.set('X-API-Generated-At', modified);
    const text = await res.text();
    return new Response(request.method === 'HEAD' ? null : text, { status: 200, headers });
  } catch (e) {
    return jsonResponse({ error: 'upstream_unavailable', message: 'CloudBase 读取失败，静态快照也不可用。' },
      502, { 'X-API-Source': 'none', 'Cache-Control': 'no-store' });
  }
}

async function handle(request, env, params) {
  if (request.method === 'OPTIONS') return new Response(null, { status: 204, headers: CORS });
  if (request.method !== 'GET' && request.method !== 'HEAD') {
    return jsonResponse({ error: 'method_not_allowed' }, 405, { Allow: 'GET, HEAD, OPTIONS' });
  }
  const url = new URL(request.url);
  let key = (params && params.id) || url.pathname.split('/').pop() || '';
  try { key = decodeURIComponent(key); } catch (e) {}
  key = key.replace(/\.json$/i, '');
  if (!key) return jsonResponse({ error: 'not_found' }, 404);

  let found;
  try {
    found = await getLiveDetail(key);
  } catch (e) {
    console.warn('CloudBase detail unavailable:', String(e && e.message || e));
    return staticFallback(request, env, 'cloudbase_error');
  }
  if (!found) return jsonResponse({ error: 'not_found', message: '没有找到这个赛事。' }, 404);
  const raw = parseEventValue(found.doc.event);
  if (!raw) return jsonResponse({ error: 'not_found', message: '赛事内容为空。' }, 404);
  const vis = found.vis || {};
  const folder = (Array.isArray(vis.tags) && vis.tags.find(t => typeof t === 'string' && t)) ||
    found.doc.folder || '未分组';
  const item = buildEventPayload(raw, found.doc, vis, folder);
  if (!item) return jsonResponse({ error: 'not_found', message: '赛事内容为空。' }, 404);
  const now = new Date().toISOString();
  item.payload.generatedAt = now;
  const view = (url.searchParams.get('view') || '').toLowerCase();
  const compact = view === 'ai' || view === 'brief';
  const headers = {
    'X-API-Source': found.stale ? 'cloudbase-cache' : 'cloudbase',
    'X-API-Generated-At': now,
  };
  if (found.stale) headers['X-API-Stale'] = '1';
  if (compact) headers['X-API-View'] = 'ai';
  const body = JSON.stringify(compact ? compactPayload(item.payload) : item.payload);
  return new Response(request.method === 'HEAD' ? null : body, {
    status: 200,
    headers: {
      ...CORS,
      'Content-Type': 'application/json; charset=utf-8',
      'Cache-Control': 'public, max-age=' + CACHE_SECONDS,
      'X-Content-Type-Options': 'nosniff',
      ...headers,
    },
  });
}

export async function onRequest(context) {
  try {
    return await handle(context.request, context.env, context.params);
  } catch (e) {
    console.warn('API error:', String(e && e.stack || e));
    return staticFallback(context.request, context.env, 'handler_error');
  }
}
