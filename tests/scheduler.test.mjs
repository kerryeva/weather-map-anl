import {test} from 'node:test';
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {START, STOP, decide} from '../automation/scheduler/worker.mjs';

import {completionCache} from '../automation/scheduler/completion.mjs';

function fake({waitingLatest=false,cache=null,race=false,runs=[], missing='', confirmed=[], at=START, clock=()=>at,runId=null}={}) {
  const calls = [];
  async function request(url, options) {
    calls.push(url);
    assert.equal(options.redirect,'manual');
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
        {name:'Waiting for current NOAA cycle',conclusion:waitingLatest?'success':'skipped'},
        {name:'All due cycles verified',conclusion:success?'success':'skipped'}
      ]}]});
    }
    if (race && calls.length>1) return Response.json({workflow_runs:[{...success,id:16,status:'queued',conclusion:null}]});
    return Response.json({workflow_runs:runs});
  }
  return {calls,run:()=>decide(at,'dummy',{request,runId,clock,cache})};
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
  const f=fake({at:START+28*60000,runs:[success],waitingLatest:true});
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

test('verified ANL sleeps without outbound requests and wakes at the very next due slot',async()=>{
  const cache=completionCache('test',null);
  assert.equal(await fake({runs:[success],cache}).run(),'cooldown');
  assert.equal(await fake({runs:[success],confirmed:[15],cache}).run(),'current');
  for(let i=1;i<72;i++) {
    const f=fake({cache,at:START+i*300000});
    assert.equal(await f.run(),'current');
    assert.deepEqual(f.calls,[]);
  }
  const g=fake({cache,at:START+21600000});
  assert.equal(await g.run(),'dispatched');
  assert.ok(g.calls.some(url=>url.includes('gfs.20261212/12/')));
  // The independent fallback never trusts the Worker cache.
  assert.equal(await fake({cache,runId:'18'}).run(),'check');
});
test('a schedule that arrives during NOAA probes suppresses the dispatch',async()=>{
  const f=fake({race:true});
  assert.equal(await f.run(),'active');
  assert.equal(f.calls.filter(url=>url.endsWith('/dispatches')).length,0);
  const yaml=readFileSync(new URL('../.github/workflows/pilot-anl.yml',import.meta.url),'utf8');
  assert.match(yaml,/^concurrency:\n  group: anl-publish\n  cancel-in-progress: false$/m);
});

test('late confirmation after 16 pending runs remains visible to both paths',async()=>{
  const runs=Array.from({length:22},(_,i)=>({...success,id:i+1,created_at:new Date(START+i*600000).toISOString()}));
  for(const runId of [null,'200']){
    for(const id of [1,17,22]){
      const f=fake({runs,confirmed:[id],at:START+220*60000,runId});
      assert.equal(await f.run(),'current');
      if(id===22)assert.equal(f.calls.length,2);
    }
  }
});
test('unconfirmed success throttles the Worker only, next cycle and final fallback stay live',async()=>{
  const ended=START+7*60000;
  const recent={...success,updated_at:new Date(ended).toISOString()};
  const soon=fake({runs:[recent],at:ended+300000});
  assert.equal(await soon.run(),'cooldown');
  assert.ok(!soon.calls.some(u=>u.includes('noaa')||u.endsWith('/dispatches')));
  assert.equal(await fake({runs:[recent],at:ended+1800000}).run(),'dispatched');
  assert.equal(await fake({runs:[recent],at:ended+300000,runId:'16'}).run(),'check');
  const last={...recent,created_at:new Date(STOP-40*60000).toISOString(),updated_at:new Date(STOP-25*60000).toISOString(),conclusion:'failure'};
  assert.equal(await fake({at:STOP-18*60000,runs:[last],runId:'20'}).run(),'check');
  assert.equal(await fake({at:STOP-18*60000,runs:[last]}).run(),'cooldown');
  assert.equal(await fake({at:STOP,runs:[last],runId:'20'}).run(),'closed');
});

test('only confirmed cycles survive a cold start, and only until the next ANL window',async()=>{
  const data=new Map();
  const kv={get:async key=>JSON.parse(data.get(key)||'null'),put:async(k,v)=>data.set(k,v)};
  const cold=()=>completionCache('anl-test',kv);
  assert.equal(await fake({runs:[success],cache:cold()}).run(),'cooldown');
  assert.equal(data.size,0);
  assert.equal(await fake({runs:[success],confirmed:[15],cache:cold()}).run(),'current');
  assert.equal(data.size,1);
  const next=fake({at:START+300000,cache:cold()});
  assert.equal(await next.run(),'current');
  assert.deepEqual(next.calls,[]);
  assert.equal(await fake({at:START+6*3600000,cache:cold()}).run(),'dispatched');
});

test('Worker rejects GitHub and NOAA redirects without following them',async()=>{
  for (const target of ['GitHub','NOAA']) {
    let calls=0;
    const request=async (url,options)=>{
      calls++;
      assert.equal(options.redirect,'manual');
      if(target==='NOAA' && calls===1) return Response.json({workflow_runs:[]});
      return Response.redirect('https://example.invalid/',302);
    };
    await assert.rejects(decide(START,'dummy',{request,clock:()=>START}),/302/);
    assert.equal(calls,target==='GitHub'?1:2);
  }
});
