import { handleCachedApi } from '../../_lib/cloudbase-cache.js';

export function onRequest(context) {
  return handleCachedApi(context, 'api_cache_events');
}
