// KV carries positive, exact-cycle proofs only. An unavailable cache triggers a
// GitHub recheck. Neither the cache nor a successful no-op grants write access.
export function completionCache(namespace, kv) {
  const local = new Map();
  const keyOf = key => namespace + ':v2:' + key;
  function remember(key, until) {
    local.set(key,until);
    if (local.size > 256) local.delete(local.keys().next().value);
  }
  return {
    async has(key, at) {
      if (at < local.get(key)) return true;
      local.delete(key);
      if (!kv || key.startsWith('no-proof-')) return false;
      try {
        const row = await kv.get(keyOf(key),'json');
        if (row?.key !== key || !Number.isSafeInteger(row.until) || row.until <= at) return false;
        remember(key,row.until);
        return true;
      } catch {
        console.warn('Completion KV read unavailable. Rechecking GitHub.');
        return false;
      }
    },
    async save(key, at, until) {
      if (!Number.isSafeInteger(until) || until<=at) return;
      remember(key,until);
      // Never persist negative or per-run lookups. KV has a minimum TTL of 60 s.
      if (!kv || key.startsWith('no-proof-') || until-at<60000) return;
      try {
        await kv.put(keyOf(key), JSON.stringify({key,until}), {expirationTtl:Math.ceil((until-at)/1000)});
      } catch {
        console.warn('Completion KV write unavailable. Retaining this proof in memory.');
      }
    }
  };
}

// Per-isolate fast path. KV keys include both the deployment and cycle.
export function workerCache(namespace) {
  let binding, cache;
  return env => {
    if (!cache || binding!==env.SCHEDULER_STATE) {
      binding=env.SCHEDULER_STATE;
      cache=completionCache(namespace,binding);
    }
    return cache;
  };
}

export function failureReason(error) {
  const message=String(error?.message||'');
  if (/^GitHub HTTP [0-9]{3}$/.test(message)) return message;
  if (error?.name==='TimeoutError'||error?.name==='AbortError') return 'timeout';
  return error instanceof SyntaxError ? 'invalid response' : 'network or history lookup error';
}
