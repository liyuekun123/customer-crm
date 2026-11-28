const assert=require('node:assert/strict');
const {test}=require('node:test');
const fs=require('node:fs'),vm=require('node:vm'),path=require('node:path');
const source=fs.readFileSync(path.join(__dirname,'app.js'),'utf8');
const code=source.slice(source.indexOf('const prospectPromotionReceipts='),source.indexOf('let prospectRenderSerial='));
function fixture(){
 let card,opened,calls=[],messages=[],resolve,reject,reads=0;
 const b={textContent:'Join',disabled:false,dataset:{}};
 const zone={innerHTML:'',querySelector(){return this.button={};}};
 const badge={},next={};
 card={dataset:{prospectCard:'PRO-FAKE'},classList:Object.assign(['state-gateway'],{remove(){},add(){}}),
  querySelector(s){return s==='.prospect-action-zone'?zone:s==='.prospect-state'?badge:next;},
  querySelectorAll(s){return s==="[data-promotion-old-label]"&&!b.dataset.promotionOldLabel?[]:[b];}};
 const ctx=vm.createContext({Map,Date,JSON,AbortController,setTimeout,clearTimeout,currentSignedActorId:'usr_alex',currentView:'prospects',
  $:()=>({}),$$:()=>[card],esc:String,
  toast:(s,k)=>messages.push([s,k]),invalidateCategoryReviewReadyCache:()=>{},
  api:(p,o)=>{calls.push([p,o.method]);return new Promise((res,rej)=>{resolve=res;reject=rej;});},
  loadStats:()=>new Promise(()=>{}),
  readTodayModule:async(url)=>{assert.equal(url,"/api/prospects?compact=1&limit=1&ids=PRO-FAKE");reads++;return {value:{items:[]}};},
  openCustomerFromAnywhere:async(id)=>{opened=id;}});
 vm.runInContext(code,ctx);
 return {ctx,b,zone,badge,next,calls,messages,start:()=>ctx.submitProspectPromotion(b,'PRO-FAKE','/synthetic',{}),resolve:x=>resolve(x),reject:x=>reject(x),reads:()=>reads,opened:()=>opened};
}
test('committed response updates card even if stats never finish, prevents double submit',async()=>{
 const f=fixture(),p=f.start();
 assert.equal(f.b.disabled,true);
 await f.start();assert.equal(f.calls.length,1);
 f.resolve({created:true,customer_id:'CUS-FAKE'});
 await p;
 assert.match(f.zone.innerHTML,/CUS-FAKE/);
 assert.equal(f.badge.textContent,'已加入 CRM');
 assert.doesNotMatch(f.zone.innerHTML,/正在加入/);
 await f.zone.button.onclick();
 assert.equal(f.opened(),'CUS-FAKE');
 await f.start();assert.equal(f.calls.length,1);
});
test('definite rejected write restores original button, does not claim success',async()=>{
 const f=fixture(),p=f.start();
 f.reject(Object.assign(Error('blocked'),{status:409}));await p;
 assert.equal(f.b.disabled,false);assert.equal(f.b.textContent,'Join');
 assert.equal(f.reads(),0);assert.match(f.messages.at(-1)[0],/blocked/);
});
test('ambiguous transport failure reconciles by GET only; no duplicate POST',async()=>{
 const f=fixture(),p=f.start();f.reject(Error('network'));await p;
 assert.match(f.zone.innerHTML,/核对入库结果/);
 assert.equal(f.reads(),1);await f.start();assert.equal(f.calls.length,1);
});
test('account change cannot apply old receipt',async()=>{
 const f=fixture(),p=f.start();f.ctx.currentSignedActorId='usr_iris';
 f.resolve({customer_id:'CUS-FAKE'});await p;
 assert.doesNotMatch(f.zone.innerHTML,/CUS-FAKE/);
 assert.equal(f.messages.length,0);
});
test('category and legacy handlers share receipt path, not a full page reload',()=>{
 assert.match(source,/return submitProspectPromotion\(b,id,"\/api\/prospects\/"\+encodeURIComponent\(id\)\+"\/add-to-customer-pool"/);
 assert.match(source,/await submitProspectPromotion\(b,b.dataset.id/);
 assert.doesNotMatch(code,/await renderProspects/);
});
