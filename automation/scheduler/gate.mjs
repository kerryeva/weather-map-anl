// GitHub's independent fallback must work even if the scheduler/API is unavailable.
import {appendFileSync} from 'node:fs';
import {failureReason} from './completion.mjs';
import {decide, START, STOP} from './worker.mjs';
const at = Date.now();
const env = process.env;
if (!env.GITHUB_RUN_ID) throw Error('Expected a GitHub workflow');
let state = 'closed';
if (at < STOP && env.GITHUB_EVENT_NAME === 'push') state = 'inspect';
else if (at >= START && at < STOP) {
  try {
    state = await decide(at, env.GH_TOKEN, {runId:env.GITHUB_RUN_ID});
  } catch (error) {
    console.warn('Cannot read run history. Checking R2.',failureReason(error));
    state = 'check';
  }
}
console.log('ANL gate',state);
appendFileSync(env.GITHUB_OUTPUT,'active=' + ['inspect','check'].includes(state) + '\n');
