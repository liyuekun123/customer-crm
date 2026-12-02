const assert=require("node:assert/strict");
const fs=require("node:fs");
const vm=require("node:vm");
const {test}=require("node:test");
const source=fs.readFileSync(__dirname+"/app.js","utf8");
const start=source.indexOf("  // Owner-selected single Provider");
const end=source.indexOf('  body.querySelectorAll("[data-profile-delete]").forEach',start);
assert(start>=0&&end>start);
function setup({manualId="codex",selected="agnes",allow=true,actual=selected,fail=false,blocked=false}={}){
 const profiles=["codex","agnes","third"].map(id=>({id,name:id,configured:true}));
 if(blocked)profiles.find(p=>p.id===selected).activation_ready=false;
 const buttons=profiles.map((p,i)=>({dataset:{profileEnable:String(i)},disabled:false,textContent:"手动启用"})).filter(b=>profiles[Number(b.dataset.profileEnable)].id!==manualId);
 const calls=[],prompts=[],notices=[];let reload=0;
 const ctx={profiles,manualId,body:{querySelectorAll:()=>buttons},confirm:s=>{prompts.push(s);return allow;},
 post:async(url,payload)=>{calls.push({url,payload:JSON.parse(JSON.stringify(payload))});if(fail)throw Error("synthetic");return {active_id:actual,manual_id:selected};},
 toast:(...args)=>notices.push(args),loadToolAIProvider:async()=>{reload++;}};
 vm.runInNewContext(source.slice(start,end),ctx);
 return {run:()=>buttons.find(b=>profiles[Number(b.dataset.profileEnable)].id===selected).onclick(),calls,prompts,notices,buttons,get reload(){return reload;}};
}
test("manual enable is a single explicit selection",async()=>{
 const h=setup();await h.run();
 assert.deepEqual(h.calls,[{url:"/api/email-ai/provider-profiles",payload:{action:"set_manual",id:"agnes",confirm_external:true}}]);
 assert.equal(h.reload,1);assert.match(h.notices[0][0],/已手动指定/);
 const panel=source.slice(source.indexOf("async function loadToolAIProvider()"),end);
 assert(!panel.includes("restoreProviderAuto"));assert(!panel.includes("saveProfilePriority"));assert(!panel.includes("saveTaskRoutes"));
});
test("confirmation cancellation makes no call",async()=>{
 const h=setup({selected:"third",allow:false});await h.run();assert.equal(h.calls.length,0);assert.match(h.prompts[0],/业务上下文/);
});
test("installed but unaccepted native profile cannot activate",async()=>{
 const h=setup({blocked:true});await h.run();assert.equal(h.calls.length,0);assert.equal(h.prompts.length,0);
});
test("unavailable waits and errors remain truthful",async()=>{
 const h=setup({actual:null});await h.run();assert.match(h.notices[0][0],/等待恢复/);
 const bad=setup({fail:true});await bad.run();assert.match(bad.notices[0][0],/启用失败/);assert.equal(bad.reload,0);assert.ok(bad.buttons.every(b=>!b.disabled));
});
