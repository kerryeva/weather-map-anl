import {test} from 'node:test';
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {START, STOP, decide} from '../automation/scheduler/worker.mjs';

function fake({runs=[], missing='', confirmed=[], at=START, clock=()=>at,runId=null}={}) {
  const calls = [];
  async function request(url, options) {
    calls.push(url);
    assert.equal(options.redirect,'error');
    if (url.startsWith('https://noaa-gfs-bdp-pds.s3.amazonaws.com/')) {
      assert.equal(options.method,'HEAD');
      assert.equal(options.headers,undefined);
      if (missing && url.endsWith(missing)) return new Response(null,{status:404});
      return new Response(null,{headers:{'content-length':'200'}});
    }
    assert.ok(url.startsWith('https://api.github.com/repos/kerryeva/weather-map-anl/actions/'));
    assert.equal(options.headers.Authorization,'Bearer dummy');
    if (url.endsWith('/dispatches')) {
      assert.ok(url.endsWith('/workflows/pilot-anl.yml/dispatches'));
      assert.equal(options.method,'POST');
      assert.deepEqual(JSON.parse(options.body),{ref:'main'});
      return new Response(null,{status:204});
    }
    if (url.endsWith('/jobs')) {
      const success = confirmed.includes(Number(url.split('/').at(-2)));
      return Response.json({jobs:[{conclusion:'success',steps:[
        {name:'All due cycles verified',conclusion:success?'success':'skipped'}
      ]}]});
    }
    return Response.json({workflow_runs:runs});
  }
  return {calls,run:()=>decide(at,'dummy',{request,runId,clock})};
}
const success={head_branch:'main',id:15,event:'schedule',status:'completed',
  created_at:new Date(START).toISOString(),conclusion:'success'};

test('closed windows have no upstream calls, including next year',async()=>{
  for (const at of [START-1,STOP,STOP+365*86400000]) {
    const f=fake({at});
    assert.equal(await f.run(),'closed');
    assert.deepEqual(f.calls,[]);
  }
});
test('late NOAA pair blocks dispatch until the next ready tick',async()=>{
  for (const missing of ['anl','anl.idx','f000','f000.idx']) {
    const f=fake({missing});
    assert.equal(await f.run(),'waiting');
    assert.ok(!f.calls.some(url=>url.endsWith('/dispatches')));
  }
  const f=fake({at:START+28*60000,runs:[success]});
  assert.equal(await f.run(),'dispatched');
  assert.equal(f.calls.filter(url=>url.includes('gfs.20261212/06/atmos/gfs.t06z')).length,4);
  assert.equal(f.calls.filter(url=>url.endsWith('/dispatches')).length,1);
});
test('confirmed marker skips both paths, but cannot cover next cycle',async()=>{
  for(const runId of [null,'16']) {
    const f=fake({runs:[success],confirmed:[15],runId});
    assert.equal(await f.run(),'current');
    assert.equal(f.calls.length,2);
  }
  const f=fake({runs:[success],confirmed:[15],at:START+6*3600000});
  assert.equal(await f.run(),'dispatched');
  assert.ok(f.calls[1].includes('gfs.20261212/12/'));
});
test('busy work, cooldown after failure and fallback do not duplicate production',async()=>{
  const active={...success,status:'queued',conclusion:null};
  assert.equal(await fake({runs:[active]}).run(),'active');
  assert.equal(await fake({runs:[active],runId:'15'}).run(),'check');
  const failed={...success,conclusion:'failure',updated_at:success.created_at};
  assert.equal(await fake({runs:[failed],at:START+1799999}).run(),'cooldown');
  assert.equal(await fake({runs:[failed],at:START+1800000}).run(),'dispatched');
  assert.equal(await fake({runs:[{...success,event:'push'}],confirmed:[15],runId:'16'}).run(),'check');
});
test('last cycle and deadline during probe',async()=>{
  const f=fake({at:STOP-1000,clock:()=>STOP});
  assert.equal(await f.run(),'closed');
  assert.ok(f.calls[1].includes('gfs.20261215/00/'));
  assert.ok(!f.calls.some(url=>url.endsWith('/dispatches')));
});
test('workflow confirmation is conditional and uses the same name',()=>{
  const yaml=readFileSync(new URL('../.github/workflows/pilot-anl.yml',import.meta.url),'utf8');
  assert.ok(yaml.includes("name: All due cycles verified\n        if: success() && steps.result.outputs.confirmed == 'true'"));
  assert.ok(yaml.includes('workflow_dispatch:'));
});
