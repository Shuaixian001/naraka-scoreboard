const ENV_ID = 'naraka-standings-d4eaz76c7a10f42';
const REGION = 'ap-shanghai';
const CB_BASE = `https://${ENV_ID}.${REGION}.tcb-api.tencentcloudapi.com`;
const SDK_VERSION = '@cloudbase/js-sdk/2.28.6';
const DEVICE_ID = '6f1c0a2d8e3b4f5a9c7d0e1f2a3b4c5d';
const SITE_URL = 'https://jiestandings.com';
const CACHE_SECONDS = 30;

const CORS = {
  'Access-Control-Allow-Origin': '*',
  'Access-Control-Allow-Methods': 'GET, HEAD, OPTIONS',
  'Access-Control-Allow-Headers': 'Content-Type',
  'Access-Control-Expose-Headers': 'X-API-Source, X-API-Generated-At, X-API-Stale',
};

let tokenCache = null;

function randHex(len) {
  return crypto.randomUUID().replace(/-/g, '').slice(0, len || 32);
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

async function cbQuery(token, collectionName, params) {
  const body = {
    action: 'database.queryDocument', dataVersion: '2020-01-10', env: ENV_ID,
    collectionName, ...params, access_token: token,
  };
  const res = await fetchWithTimeout(CB_BASE + '/web?env=' + ENV_ID, {
    method: 'POST',
    headers: {
      'content-type': 'application/json;charset=UTF-8',
      'X-TCB-Region': REGION,
      'X-SDK-Version': SDK_VERSION,
      'x-seqid': randHex(14),
      'Origin': SITE_URL,
      'Referer': SITE_URL + '/',
      'Accept-Language': 'zh-CN',
    },
    body: JSON.stringify(body),
  }, 15000);
  const data = await res.json().catch(() => null);
  if (res.status === 401 || res.status === 403) tokenCache = null;
  if (!res.ok) throw new Error('CloudBase query failed: HTTP ' + res.status);
  if (!data || data.code || !data.data || !Array.isArray(data.data.list)) {
    throw new Error('CloudBase query error: ' + String((data && (data.code || data.message)) || 'bad response'));
  }
  return data.data.list;
}

function jsonResponse(body, status, extraHeaders) {
  return new Response(JSON.stringify(body), {
    status: status || 200,
    headers: {
      ...CORS,
      'Content-Type': 'application/json; charset=utf-8',
      'Cache-Control': 'public, max-age=' + CACHE_SECONDS,
      'X-Content-Type-Options': 'nosniff',
      ...(extraHeaders || {}),
    },
  });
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
    headers.set('X-API-Fallback', reason || 'cache_error');
    headers.set('Cache-Control', 'public, max-age=' + CACHE_SECONDS);
    const text = await res.text();
    return new Response(request.method === 'HEAD' ? null : text, { status: 200, headers });
  } catch (e) {
    return jsonResponse({ error: 'upstream_unavailable', message: 'API 缓存和静态快照都不可用。' },
      502, { 'X-API-Source': 'none', 'Cache-Control': 'no-store' });
  }
}

export async function handleCachedApi(context, cacheDocId) {
  const { request, env } = context;
  if (request.method === 'OPTIONS') return new Response(null, { status: 204, headers: CORS });
  if (request.method !== 'GET' && request.method !== 'HEAD') {
    return jsonResponse({ error: 'method_not_allowed' }, 405, { Allow: 'GET, HEAD, OPTIONS' });
  }
  try {
    const token = await getToken();
    const list = await cbQuery(token, 'app_config', {
      query: { _id: cacheDocId }, queryType: 'DOC', multi: false,
      projection: { body: 1, generatedAt: 1, counts: 1 },
    });
    const doc = list && list[0];
    if (!doc || !doc.body) return staticFallback(request, env, 'cache_missing');
    const body = typeof doc.body === 'string' ? doc.body : JSON.stringify(doc.body);
    const headers = {
      ...CORS,
      'Content-Type': 'application/json; charset=utf-8',
      'Cache-Control': 'public, max-age=' + CACHE_SECONDS,
      'X-Content-Type-Options': 'nosniff',
      'X-API-Source': 'cloudbase-cache',
    };
    if (doc.generatedAt) headers['X-API-Generated-At'] = doc.generatedAt;
    return new Response(request.method === 'HEAD' ? null : body, { status: 200, headers });
  } catch (e) {
    console.warn('API cache read failed:', String(e && e.message || e));
    return staticFallback(request, env, 'cache_error');
  }
}
