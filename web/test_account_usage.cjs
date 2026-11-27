const assert=require('node:assert/strict');
const fs=require('node:fs');
const vm=require('node:vm');
const test=require('node:test');
const source=fs.readFileSync(__dirname+'/app.js','utf8');
const helper=source.slice(source.indexOf('function accountUsageHtml('),source.indexOf('async function loadAccountLimitPanel('));
const keys=['email','whatsapp','procurement_daily','prospect_daily'];
const data={accounts:[{id:'u',display_name:'A<&',used:{email:24,whatsapp:0,procurement_daily:45,prospect_daily:50}}],limits:{email:25,whatsapp:8,procurement_daily:50,prospect_daily:50},modes:Object.fromEntries(keys.map(k=>[k,'per_account'])),company_used:{email:24,whatsapp:0,procurement_daily:45,prospect_daily:50},other_used:{}};
const esc=s=>String(s).replaceAll('&','&amp;').replaceAll('<','&lt;');
test('personal and mixed company scopes show actual usage and correct caps',()=>{
 const render=vm.runInNewContext(helper+'\naccountUsageHtml',{esc});
 const html=render(data);assert.match(html,/24\/25/);assert.match(html,/45\/50/);assert.match(html,/50\/50/);assert.match(html,/A&lt;&amp;/);assert.match(html,/无公司上限/);assert.match(html,/width:96%/);assert.match(html,/width:90%/);assert.match(html,/width:0%/);assert.match(html,/quota-fill-full/);
 const shared=render({...data,modes:{...data.modes,email:'company'},company_used:{...data.company_used,email:30},other_used:{email:6}});
 assert.match(shared,/30\/25/);assert.match(shared,/24<.*共享/);assert.match(shared,/未归属或非活跃账号/);assert.match(shared,/width:100%/);
 assert.match(source,/id="openAccountUsage"/);
});
test('modal loads fresh usage on open and refresh, closes without saving',async()=>{
 const calls=[],events={},content={};const card={querySelector:()=>content};
 const modal={className:'modal',firstElementChild:card,classList:{contains:()=>false},set innerHTML(v){this.html=v;}};
 const $=id=>id==='#modal'?modal:{addEventListener:(t,fn)=>events[id]=fn};
 const open=vm.runInNewContext(helper+'\nopenAccountUsage',{$,esc,api:async(u,o)=>{calls.push([u,o.cache]);return data;},closeModal:()=>calls.push('closed')});
 await open();assert.match(content.innerHTML,/24\/25/);
 await events['#accountUsageRefresh']();events['#accountUsageClose']();
 assert.deepEqual(calls,[['/api/email-ai/account-limits?usage=1','no-store'],['/api/email-ai/account-limits?usage=1','no-store'],'closed']);
});
