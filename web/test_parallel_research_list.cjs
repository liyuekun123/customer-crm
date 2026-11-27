const assert=require('node:assert/strict');
const fs=require('node:fs');
const path=require('node:path');
const vm=require('node:vm');
const {test}=require('node:test');
const source=fs.readFileSync(path.join(__dirname,'app.js'),'utf8');
const helpers=source.slice(source.indexOf('async function openParallelResearchList()'),source.indexOf('function approvalCardHtml('));
function harness(items=[]){
  const events={},calls=[],nodes={};
  const modal={className:'modal hidden',html:'',firstElementChild:null,classList:{contains:()=>modal.className.includes('hidden')},set innerHTML(v){this.html=v;this.firstElementChild={querySelector:()=>({})};},get innerHTML(){return this.html;}};
  const entry={textContent:''};
  function node(id){return nodes[id]??=( {addEventListener:(type,fn)=>events[id]=fn} );}
  const view={dataset:{parallelSummaryView:'EML-1'},addEventListener:(type,fn)=>events.view=fn};
  const customer={dataset:{parallelSummaryCustomer:'CUS-1'},addEventListener:(type,fn)=>events.customer=fn};
  const ctx={parallelResearchItems:[], $:id=>id==='#modal'?modal:id==='#openParallelResearch'?entry:node(id),$$:sel=>sel.includes('summary-view')?[view]:sel.includes('summary-customer')?[customer]:[],esc:s=>String(s??'').replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;'),parallelInfoStage:()=> 'Waiting',api:async(url,opts)=>{calls.push([url,opts]);return {parallel_research:items};},latestParallelInfoMail:async()=>items[0],closeModal:()=>{modal.className='modal hidden';modal.innerHTML='';},openCustomerFromAnywhere:id=>calls.push(['customer',id]),toast:()=>{}};
  const open=vm.runInNewContext(helpers+'\nopenParallelResearchList',ctx);
  return {open,events,calls,modal,entry};
}
const item={id:'EML-1',customer_id:'CUS-1',customer_name:'<Synthetic>',status:'sent',manual_info_handoff:{mode:'parallel',targets:[{new_email_id:'EML-2'}],max_contacts:3,request_research_calls:1,research_worker:{next_due_at:'2026-11-28 00:00:00'}}};
test('approval page contains only compact entry, not research rows',()=>{
 const start=source.indexOf('id="openParallelResearch"');assert.ok(start>0);
 const page=source.slice(start,source.indexOf('body.querySelector("#openParallelResearch")',start));
 assert.ok(!page.includes('data-parallel-summary-view'));assert.ok(!page.includes('parallelResearchItems.map'));
});
test('opening list fetches fresh signed projection, renders existing rows and allows return from detail',async()=>{
 const h=harness([item]);await h.open();assert.equal(h.calls[0][0],'/api/email-approvals?sent_history_limit=0');assert.equal(h.calls[0][1].cache,'no-store');assert.match(h.entry.textContent,/1/);assert.match(h.modal.html,/&lt;Synthetic&gt;/);assert.match(h.modal.html,/EML-1/);assert.match(h.modal.html,/1\/3/);assert.match(h.modal.html,/2026-11-28/);await h.events.view();assert.match(h.modal.html,/parallelInfoBack/);await h.events['#parallelInfoBack']();assert.match(h.modal.html,/data-parallel-summary-view/);h.events.customer();assert.equal(h.modal.className,'modal hidden');assert.deepEqual(h.calls.at(-1),['customer','CUS-1']);
});
test('empty list is not a blocker and closes explicitly',async()=>{const h=harness();await h.open();assert.match(h.entry.textContent,/0/);assert.ok(!h.modal.html.includes('data-parallel-summary-view'));h.events['#parallelResearchListClose']();assert.equal(h.modal.className,'modal hidden');});
