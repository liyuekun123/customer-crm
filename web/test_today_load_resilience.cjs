const fs=require('node:fs'),vm=require('node:vm'),assert=require('node:assert/strict');
const {test}=require('node:test');
const source=fs.readFileSync(__dirname+'/app.js','utf8');
const start=source.indexOf('// Today-only GET recovery.');
const end=source.indexOf('async function renderToday()',start);
assert(start>=0&&end>start);
const esc=s=>String(s??'').replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
const ctx={esc,setTimeout,clearTimeout,AbortController};
vm.createContext(ctx);
vm.runInContext(source.slice(start,end),ctx);
function failure(status,message){return Object.assign(new Error(message),{status});}
test('retry transient internal signature failure once; never retry generic 401 or 403',async()=>{
  let calls=0;
  const r=await ctx.readTodayModule('/api/workbench',async()=>{if(++calls===1)throw failure(401,'Invalid employee signature');return {counts:{overdue:3}};},async()=>{});
  assert.equal(calls,2);assert.equal(r.value.counts.overdue,3);
  for(const [status,message] of [[401,'Login required'],[403,'Forbidden']]){
    calls=0;
    const denied=await ctx.readTodayModule('/api/workbench',async()=>{calls++;throw failure(status,message);},async()=>{});
    assert.equal(calls,1);assert.equal(denied.error.status,status);
  }
  calls=0;const unavailable=await ctx.readTodayModule('/api/workbench',async()=>{calls++;throw failure(503,'busy');},async()=>{});
  assert.equal(calls,2);assert.equal(unavailable.value,null);
});
test('bounded parallel reads isolate failures and preserve order',async()=>{
  let active=0,peak=0;const requested=[];
  const entries=[{url:'A'},{url:'B'},{url:null},{url:'C'},{url:'D'}];
  const r=await ctx.readTodayModules(entries,async(url)=>{
    requested.push(url);peak=Math.max(peak,++active);
    await new Promise(resolve=>setTimeout(resolve,4));active--;
    if(url==='B')throw Error('synthetic error');
    if(url==='D')return {value:null,error:null};
    return {value:url,error:null};
  });
  assert.equal(peak,2);assert.deepEqual(requested,['A','B','C','D']);assert.equal(r[0].value,'A');assert.equal(r[1].error.message,'synthetic error');assert.equal(r[2].error,null);assert.equal(r[3].value,'C');assert.ok(r[4].error);
});
test('partial display shows real counts, missing data, retry and escaped customer text',()=>{
  const core=['今日工作总览','人工任务总览','Agent 工作队列','AI 待答问题'].map(label=>({label}));
  const results=[{value:{counts:{overdue:4,reply_pending:0},overdue:[{customer_name:'<sample>',customer_id:'CUS-TEST',action:'review'}]}},{value:{counts:{human:7,approval:2},human:[]}},{value:null,error:failure(401,'Invalid employee signature')},{value:{counts:{pending:1}}}];
  const html=ctx.todayPartialHtml(core,results);
  assert.match(html,/部分数据暂未加载：Agent 工作队列/);
  assert.match(html,/<b>4<\/b><span>逾期待办/);
  assert.match(html,/<b>0<\/b><span>客户新回复/);
  assert.match(html,/<b>7<\/b><span>人工工作/);
  assert.match(html,/<b>—<\/b><span>今日到期/);
  assert.match(html,/Agent 工作队列<\/h3>\s*<div class="faint">暂未取得数据/);
  assert.match(html,/&lt;sample&gt;/);
  assert.match(html,/data-today-retry/);
});
test('a hung GET has a deadline, aborts the request, and never retries',async()=>{
 let signal,calls=0;
 const t=Date.now();
 const r=await ctx.readTodayModule('/api/agent-work/queue',async(url,opts)=>{calls++;signal=opts.signal;return new Promise(()=>{});},async()=>{},25);
 assert.equal(r.error.status,408);assert.equal(signal.aborted,true);assert.equal(calls,1);
 assert.ok(Date.now()-t<500);
});
test('normal workbench paints before slow modules resolve and remains visible on timeout',async()=>{
 const render=source.slice(end,source.indexOf('function renderTodayContent',end));
 const paints=[];
 const body={querySelector:()=>null,innerHTML:'',insertAdjacentHTML(){throw Error('unexpected global error');}};
 const local={...ctx,todayRenderBusy:false,todayRenderPending:false,currentView:'today',currentSignedActorId:'usr_test',waFilter:{inHours:true,waWindow:true},todayEngineExpanded:false,
   $:()=>body,window:{scrollY:0},bindTodayLoadControls:()=>{},readTodayModules:ctx.readTodayModules,
   renderTodayContent:(el,had,y,primary,secondary,notice)=>paints.push({counts:primary[0].value.counts,agent:primary[2]?.value,notice}),
   readTodayModule:async(url)=>{
    if(url.startsWith('/api/workbench?'))return {value:{counts:{overdue:21}},error:null};
    if(url==='/api/today/owner-work'){await new Promise(resolve=>setTimeout(resolve,35));return {value:null,error:failure(408,'timeout')};}
    return {value:{counts:{}},error:null};
   }};
 vm.createContext(local);vm.runInContext(render,local);
 const pending=local.renderToday();
 await new Promise(resolve=>setTimeout(resolve,5));
 assert.ok(paints.length>0);assert.equal(paints[0].counts.overdue,21);assert.equal(paints[0].agent,undefined);
 await pending;
 assert.ok(paints.at(-1).notice.includes('本人任务及 Agent 工作'));assert.equal(paints.at(-1).counts.overdue,21);assert.equal(local.todayRenderBusy,false);
 const full=source.slice(source.indexOf('function renderTodayContent',end),source.indexOf('let boardCommercialKey',end));
 assert.match(full,/knownFocus\?todayFocusTotal:"—"/);
 assert.match(full,/agentKnown&&taskKnown\?humanGateTotal:"—"/);
 assert.match(full,/modulePlaceholder\("Agent 工作队列",primary\[2\]\)/);
 assert.doesNotMatch(render,/todayPartialHtml\(core,primary,true\)/);
});

test('release rejection recovers on successful heartbeat without duplicate requests or cross-account retry',()=>{
 const local={esc,setTimeout,clearTimeout,AbortController,currentSignedActorId:'usr_alex',currentView:'today',document:{hidden:false},todayRenderBusy:false};
 let runs=0;local.renderToday=()=>{runs++;};
 vm.createContext(local);vm.runInContext(source.slice(start,end),local);
 const release=Object.assign(failure(503,'release'),{releaseDraining:true});
 assert.match(local.todayRecoveryMessage([{error:release}]),/发布.*自动重新读取/);
 local.rememberTodayRecovery('usr_alex',[{error:release}],1000);
 assert.equal(local.recoverTodayOnPulse(10999),false);
 local.todayRenderBusy=true;assert.equal(local.recoverTodayOnPulse(11000),false);
 local.todayRenderBusy=false;local.document.hidden=true;assert.equal(local.recoverTodayOnPulse(11000),false);
 local.document.hidden=false;local.currentView='approvals';assert.equal(local.recoverTodayOnPulse(11000),false);
 local.currentView='today';assert.equal(local.recoverTodayOnPulse(11000),true);
 assert.equal(local.recoverTodayOnPulse(11000),false);assert.equal(runs,1);
 local.rememberTodayRecovery('usr_alex',[{error:release}],1000);
 local.currentSignedActorId='usr_iris';assert.equal(local.recoverTodayOnPulse(20000),false);
 local.currentSignedActorId='usr_alex';assert.equal(local.recoverTodayOnPulse(20000),false);
 local.rememberTodayRecovery('usr_alex',[{error:failure(403,'forbidden')}],1000);
 assert.equal(local.recoverTodayOnPulse(20000),false);
 local.rememberTodayRecovery('usr_alex',[{error:release}],1000);
 local.rememberTodayRecovery('usr_alex',[{value:{counts:{}}}],2000);
 assert.equal(local.recoverTodayOnPulse(20000),false);assert.equal(runs,1);
 assert.match(source,/uiPulseSnapshot = pulse;[\s\S]{0,180}recoverTodayOnPulse\(\)/);
});
