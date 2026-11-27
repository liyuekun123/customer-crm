const fs=require('node:fs'),vm=require('node:vm'),assert=require('node:assert/strict');
const {test}=require('node:test');
const source=fs.readFileSync(__dirname+'/app.js','utf8');
const start=source.indexOf('// Today-only GET recovery.');
const end=source.indexOf('async function renderToday()',start);
assert(start>=0&&end>start);
const esc=s=>String(s??'').replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
const ctx={esc,setTimeout};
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
test('render uses core and secondary reads, with recoverable finally and no old Promise.all batch',()=>{
 const render=source.slice(end,source.indexOf('let boardCommercialKey',end));
 assert.match(render,/primary=await readTodayModules\(core.slice\(0,2\)\)/);
 assert.match(render,/primary=primary.concat\(await readTodayModules\(core.slice\(2\)\)\)/);
 assert.match(render,/primary.slice\(0,3\).some/);
 assert.match(render,/todayPartialHtml\(core,primary,true\)/);
 assert.match(render,/const secondary=await readTodayModules\(optional\)/);
 assert.match(render,/\} finally \{\s*todayRenderBusy=false;/);
 assert.doesNotMatch(render,/await Promise\.all\(\[/);
});
