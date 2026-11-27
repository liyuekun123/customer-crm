const assert=require("node:assert/strict");
const fs=require("node:fs");
const vm=require("node:vm");
const {test}=require("node:test");
const source=fs.readFileSync(__dirname+"/app.js","utf8");
const start=source.indexOf("  // Direct enable saves");
const end=source.indexOf('  body.querySelectorAll("[data-profile-delete]").forEach',start);
assert(start>=0&&end>start);
function setup({active="codex",initial=["codex","agnes"],draft=initial,selected="agnes",allow=true,actual=selected,fail=false}={}){
 const profiles=["codex","agnes","third"].map(id=>({id,name:id,configured:true}));
 const buttons=profiles.map((p,i)=>({dataset:{profileEnable:String(i)},disabled:false,textContent:"启用"})).filter(b=>profiles[Number(b.dataset.profileEnable)].id!==active);
 const calls=[],prompts=[],notices=[];let reload=0;
 const ctx={profiles,initialPriority:initial,priorityOrder:draft,profileSet:{active_id:active},
 body:{querySelectorAll:()=>buttons},confirm:s=>{prompts.push(s);return allow;},
 post:async(url,payload)=>{calls.push({url,payload:JSON.parse(JSON.stringify(payload))});if(fail)throw Error("synthetic");return {active_id:actual};},
 toast:(...args)=>notices.push(args),loadToolAIProvider:async()=>{reload++;}};
 vm.runInNewContext(source.slice(start,end),ctx);
 return {run:()=>buttons.find(b=>profiles[Number(b.dataset.profileEnable)].id===selected).onclick(),calls,prompts,notices,buttons,get reload(){return reload;}};
}
test("enable configured fallback immediately saves first priority",async()=>{
 const h=setup();await h.run();
 assert.deepEqual(h.calls,[{url:"/api/email-ai/provider-profiles",payload:{action:"set_priority",order:["agnes","codex"],confirm_external:false}}]);
 assert.equal(h.reload,1);assert.match(h.notices[0][0],/已启用/);
 assert.match(source,/p.id!==profileSet.active_id\?\x60<button type="button" class="primary" data-profile-enable/);
});
test("new external model requires explicit confirmation; cancellation does nothing",async()=>{
 const denied=setup({selected:"third",allow:false});await denied.run();assert.equal(denied.calls.length,0);assert.match(denied.prompts[0],/业务上下文/);
 const allowed=setup({selected:"third"});await allowed.run();assert.deepEqual(allowed.calls[0].payload.order,["third","codex","agnes"]);assert.equal(allowed.calls[0].payload.confirm_external,true);
});
test("unsaved edits not silently applied; quota fallback and errors truthful",async()=>{
 const h=setup({draft:["third","agnes"],actual:"codex"});await h.run();assert.match(h.prompts[0],/尚未保存/);assert.deepEqual(h.calls[0].payload.order,["agnes","codex"]);assert.match(h.notices[0][0],/暂不可用/);
 const bad=setup({fail:true});await bad.run();assert.match(bad.notices[0][0],/启用失败/);assert.equal(bad.reload,0);assert.ok(bad.buttons.every(b=>!b.disabled));
});
