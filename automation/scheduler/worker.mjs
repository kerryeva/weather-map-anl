// The scheduler never reads R2 or obtains publishing credentials.
import {workerCache} from './completion.mjs';
const verified = workerCache('weather-map-anl');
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
    const r = await request(base + suffix, {method:'HEAD', redirect:'manual', signal:AbortSignal.timeout(10000)});
    if (r.status === 404) return false;
    if (!r.ok || !(Number(r.headers.get('content-length')) > 0)) throw Error('NOAA HEAD ' + r.status);
  }
  return true;
}

// A successful no-op or push is not evidence that a cycle was published.
// Use the explicit acknowledgement after a clean readback of the due set.
export async function decide(at, token, {request=fetch, runId=null, clock=Date.now, cache=null}={}) {
  if (at < START || at >= STOP) return 'closed';
  if (!token) throw Error('Missing GitHub Actions credential');
  const worker = runId === null;
  const due = START + Math.floor((at - START) / PERIOD) * PERIOD;
  const cycle = stamp(due - 222 * 60000);
  if (worker && await cache?.has(cycle, at)) return 'current';
  async function github(url, post=false) {
    const headers = {'User-Agent':'anl-pilot-scheduler', Authorization:'Bearer ' + token,
      Accept:'application/vnd.github+json','X-GitHub-Api-Version':'2022-11-28'};
    const options = {headers, redirect:'manual', signal:AbortSignal.timeout(10000)};
    if (post) {
      headers['Content-Type'] = 'application/json';
      options.method = 'POST';
      options.body = JSON.stringify({ref:'main'});
    }
    const res = await request(url, options);
    if (!res.ok) throw Error('GitHub HTTP ' + res.status);
    if (!post) return res.json();
  }
  async function otherRuns() {
    const {workflow_runs:runs} = await github(FLOW + '/runs?branch=main&per_page=40');
    return runs.filter(r => String(r.id)!==String(runId) && r.head_branch==='main'
      && ['schedule','workflow_dispatch'].includes(r.event));
  }
  const others = await otherRuns();
  if (worker && others.some(r => r.status !== 'completed')) return 'active';
  const end = r => Date.parse(r.updated_at) || Date.parse(r.created_at);
  const recent = others.filter(r => Date.parse(r.created_at) >= due)
    .sort((a,b) => end(b)-end(a));
  let pendingUntil = 0;
  for (const r of recent.filter(r=>r.conclusion==='success')) {
    if (!Number.isSafeInteger(r.id)) throw Error('Invalid run id');
    const {jobs} = await github(ROOT + '/runs/' + r.id + '/jobs');
    if (jobs.some(j => j.conclusion==='success' && j.steps?.some(s =>
        s.name===MARKER && s.conclusion==='success'))) {
      if (worker) await cache?.save(cycle, at, Math.min(due + PERIOD, STOP));
      return 'current';
    }
    // Distinguish a normal late NOAA release from an older gap. In the
    // former case keep probing every five minutes as soon as the job exits.
    const awaitingLatest = jobs.some(j=>j.steps?.some(s=>
      s.name==='Waiting for current NOAA cycle' && s.conclusion==='success'));
    if (!awaitingLatest) pendingUntil = Math.max(pendingUntil,end(r)+RETRY);
  }
  // Manual and scheduled recovery recheck the authoritative index even
  // during a dispatch cooldown (including the final 05:42 UTC fallback).
  if (!worker) return 'check';
  if (at<pendingUntil || recent.some(r => ['failure','timed_out'].includes(r.conclusion)
      && at-end(r)<RETRY)) return 'cooldown';
  if (!await ready(cycle,request)) return 'waiting';
  // A scheduled run may have started while the four NOAA objects were probed.
  if (clock() >= Math.min(due + PERIOD, STOP)) return 'closed';
  const seen = new Set(others.map(r => r.id));
  if ((await otherRuns()).some(r => !seen.has(r.id) || r.status !== 'completed')) return 'active';
  if (clock() >= Math.min(due + PERIOD, STOP)) return 'closed';
  await github(FLOW + '/dispatches',true);
  return 'dispatched';
}

export default {
  async scheduled(event, env) {
    const at = Date.now();
    if (at < START || at >= STOP) return;
    console.log(JSON.stringify({utc:new Date(at),state:await decide(at,env.GITHUB_ACTIONS_TOKEN,{cache:verified(env)})}));
  }
};
