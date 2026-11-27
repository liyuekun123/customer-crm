const assert=require('node:assert/strict');
const fs=require('node:fs');
const path=require('node:path');
const vm=require('node:vm');
const {test}=require('node:test');
const source=fs.readFileSync(path.join(__dirname,'app.js'),'utf8');
const helpers=source.slice(source.indexOf('function qevOverviewHtml('),source.indexOf('async function openParallelResearchList('));
function harness(result, error){
 const calls=[], events={},content={},entry={textContent:''};
 const modal={className:'modal hidden',firstElementChild:null,
   classList:{contains:()=>modal.className.includes('hidden')},
   set innerHTML(v){this.html=v;this.firstElementChild={querySelector:()=>content};}};
 const nodes={};
 const $=id=>id==='#modal'?modal:id==='#openQevOverview'?entry:nodes[id]??={addEventListener:(type,fn)=>events[id]=fn};
 const ctx={$,
  api:async(url,opts)=>{calls.push([url,opts.cache]);if(error)throw error;return result;},
  closeModal:()=>{modal.className='modal hidden';modal.firstElementChild=null;}};
 const open=vm.runInNewContext(helpers+'\nopenQevOverview',ctx);
 return {open,modal,content,entry,events,calls};
}
test('approval page only renders compact QEV entry',()=>{
 const page=source.slice(source.indexOf('async function renderApprovals('),source.indexOf('  const history = body.querySelector("details.sent-history-section");'));
 assert.match(page,/id="openQevOverview"/);
 assert.ok(!page.includes('qev.today_results'));
 assert.ok(!page.includes('qev.delivery_comparison'));
});
test('QEV dialog displays all metrics, refreshes on demand, closes',async()=>{
 const h=harness({email_verification:{key_configured:true,api_calls_today:40,daily_limit:100,mx_rejected_before_api_today:1,
   today_results:{valid:30,invalid:3,unknown:2,technical_failure:7,in_flight:1,safe:22,valid_risk:8},
   counts:{queued:2,retry:3,mx_blocked:4,mx_retry:5},
   delivery_comparison:{valid_sent:30,valid_bounced:1,invalid_sent:1,invalid_bounced:1,unknown_sent:2,unknown_bounced:0,valid_recipient_not_found:0,valid_mailbox_full:1,valid_server_rejection:2,valid_temporary_server_failure:3,valid_unclassified_failure:4}}});
 await h.open();
 assert.match(h.entry.textContent,/40\/100/);
 assert.match(h.content.innerHTML,/30/);
 assert.match(h.content.innerHTML,/22/);
 assert.match(h.content.innerHTML,/有效但有风险/);
 assert.match(h.content.innerHTML,/有效邮箱实际投递异常细分/);
 assert.match(h.content.innerHTML,/技术异常按重试策略处理/);
 assert.deepEqual(h.calls,[['/api/email-approvals?sent_history_limit=0','no-store']]);
 await h.events['#qevOverviewRefresh'](); assert.equal(h.calls.length,2);
 h.events['#qevOverviewClose']();assert.equal(h.modal.className,'modal hidden');
});
test('missing statistics and API errors remain inside dialog',async()=>{
 const h=harness({});await h.open();assert.match(h.content.innerHTML,/暂时没有/);
 const bad=harness(null,new Error('synthetic'));await bad.open();assert.match(bad.content.textContent,/synthetic/);
});
