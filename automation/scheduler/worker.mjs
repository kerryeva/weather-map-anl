// The scheduler never reads R2 or obtains publishing credentials.
export const START = Date.parse('2026-12-12T09:42:00Z');
export const STOP = Date.parse('2026-12-15T06:00:00Z');
const PERIOD = 6 * 3600000;
const RETRY = 30 * 60000;
const ROOT = 'https://api.github.com/repos/kerryeva/weather-map-anl/actions';
const FLOW = ROOT + '/workflows/pilot-anl.yml';
const MARKER = 'All due cycles verified';
const stamp = t => new Date(t).toISOString().slice(0, 13).replace(/[-T]/g, '');

async function ready(cycle, request) {
  const base = 'https://noaa-gfs-bdp-pds.s3.amazonaws.com/gfs.' + cycle.slice(0,8)
    + '/' + cycle.slice(8) + '/atmos/gfs.t' + cycle.slice(8) + 'z.pgrb2.0p25.';
  for (const suffix of ['anl','anl.idx','f000','f000.idx']) {
    const r = await request(base + suffix, {method:'HEAD', redirect:'error', signal:AbortSignal.timeout(10000)});
    if (r.status === 404) return false;
    if (!r.ok || !(Number(r.headers.get('content-length')) > 0)) throw Error('NOAA HEAD ' + r.status);
  }
  return true;
}

// A successful no-op or push is not evidence that a cycle was published.
// Use the explicit acknowledgement after a clean readback of the due set.
export async function decide(at, token, {request=fetch, runId=null, clock=Date.now}={}) {
  if (at < START || at >= STOP) return 'closed';
  if (!token) throw Error('Missing GitHub Actions credential');
  const worker = runId === null;
  const due = START + Math.floor((at - START) / PERIOD) * PERIOD;
  const cycle = stamp(due - 222 * 60000);
  async function github(url, post=false) {
    const headers = {'User-Agent':'anl-pilot-scheduler', Authorization:'Bearer ' + token,
      Accept:'application/vnd.github+json'};
    const options = {headers, redirect:'error', signal:AbortSignal.timeout(10000)};
    if (post) {
      headers['Content-Type'] = 'application/json';
      options.method = 'POST';
      options.body = JSON.stringify({ref:'main'});
    }
    const res = await request(url, options);
    if (!res.ok) throw Error('GitHub HTTP ' + res.status);
    if (!post) return res.json();
  }
  const {workflow_runs:runs} = await github(FLOW + '/runs?branch=main&per_page=40');
  const others = runs.filter(r => String(r.id)!==String(runId) && r.head_branch==='main'
    && ['schedule','workflow_dispatch'].includes(r.event));
  if (worker && others.some(r => r.status !== 'completed')) return 'active';
  const recent = others.filter(r => Date.parse(r.created_at) >= due)
    .sort((a,b) => Date.parse(a.created_at)-Date.parse(b.created_at));
  for (const r of recent.filter(r=>r.conclusion==='success').slice(0,16)) {
    if (!Number.isSafeInteger(r.id)) throw Error('Invalid run id');
    const {jobs} = await github(ROOT + '/runs/' + r.id + '/jobs');
    if (jobs.some(j => j.conclusion==='success' && j.steps?.some(s =>
        s.name===MARKER && s.conclusion==='success'))) return 'current';
  }
  if (recent.some(r => ['failure','timed_out'].includes(r.conclusion)
      && at-Date.parse(r.updated_at)<RETRY)) return 'cooldown';
  if (!worker) return 'check';
  if (!await ready(cycle,request)) return 'waiting';
  if (clock() >= STOP) return 'closed';
  await github(FLOW + '/dispatches',true);
  return 'dispatched';
}

export default {
  async scheduled(event, env) {
    const at = Date.now();
    if (at < START || at >= STOP) return;
    console.log(JSON.stringify({utc:new Date(at),state:await decide(at,env.GITHUB_ACTIONS_TOKEN)}));
  }
};
