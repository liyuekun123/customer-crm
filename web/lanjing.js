'use strict';
const $=id=>document.getElementById(id);
let selected=null;
function el(tag,text){const e=document.createElement(tag);e.textContent=String(text??'');return e}
async function api(path,opts={}){
  const response=await fetch(path,{credentials:'same-origin',cache:'no-store',...opts});
  const data=await response.json();
  if(!response.ok||data.ok===false)throw Error(String(data.detail||data.error||'请求失败'));
  return data;
}
async function loadOverview(){
 try{
  const [s,k,a]=await Promise.all([api('/api/lanjing/status'),api('/api/shared-knowledge/status'),api('/api/lanjing/accounts')]);
  const p=$('totals');p.replaceChildren();
  const values=[['澜晶已选客户',s.totals.customers],['澜晶已发邮件',s.totals.outbound_emails],['澜晶已报价',s.totals.quotes],['洛可历史客户',k.counts.customer_identity]];
  for(const pair of values){p.append(el('span',pair[0]+'：'+pair[1]))}
  const list=$('accounts');list.replaceChildren();
  if(!a.accounts.length){list.textContent='澜晶暂无候选客户，请先从共享知识库中人工选择。';return}
  const ul=el('ul','');
  for(const item of a.accounts){{const li=el('li',item.name+' · '+item.status+' · '+item.id+' / 洛可历史 '+item.legacy_customer_id);const btn=el('button','预览澜晶首次开发信');btn.type='button';btn.addEventListener('click',async()=>{const target=$('firstTouchPreview');target.textContent='生成预览中…';try{const d=await api('/api/lanjing/accounts/'+encodeURIComponent(item.id)+'/first-touch-preview');target.replaceChildren(el('h3',d.subject),el('p',d.warning),el('p',d.blockers.length?'需人工审查：'+d.blockers.join('；'):'仍需人工核实联系人及营销许可'));const to=el('input','');to.placeholder='联系人邮箱（需核验）';const subject=el('input','');subject.value=d.subject;const body=el('textarea','');body.value=d.body;body.rows=12;const save=el('button','保存澜晶草稿（不发送）');const review=el('button','标记人工已审核（不发送）');review.disabled=true;let draftId=null;save.addEventListener('click',async()=>{try{const r=await api('/api/lanjing/first-touch-drafts',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({customer_id:item.id,recipient:to.value,subject:subject.value,body:body.value,draft_id:draftId})});draftId=r.id;review.disabled=false;note.textContent='草稿已保存，未发送：'+r.id;}catch(e){note.textContent='保存失败：'+e.message}});review.addEventListener('click',async()=>{if(!draftId)return;try{const r=await api('/api/lanjing/first-touch-drafts/'+encodeURIComponent(draftId)+'/review',{method:'POST'});note.textContent='审核状态：'+r.status+'；未发送，未排程';}catch(e){note.textContent='审核失败：'+e.message}});const note=el('p','草稿仅存于澜晶库，不会发信。');target.append(to,subject,body,save,review,note);}catch(e){target.textContent='预览失败：'+e.message}});li.append(btn);ul.append(li)}}
  list.append(ul);
 }catch(e){$('totals').textContent='读取失败：'+e.message}
}
async function findCustomers(q){
 const parent=$('searchResults');parent.replaceChildren();
 $('details').hidden=true;selected=null;
 const data=await api('/api/shared-knowledge/search?query='+encodeURIComponent(q));
 if(!data.matches.length){parent.textContent='洛可历史中未找到，可作为澜晶全新线索研究。';return}
 for(const x of data.matches){
  const btn=el('button',x.name+' · '+(x.domain||'无官网')+' · 洛可历史：'+(x.historical_status_only||'未知'));
  btn.type='button';btn.addEventListener('click',()=>showCustomer(x.legacy_customer_id));parent.append(btn);
 }
}
$('searchForm').addEventListener('submit',async e=>{
 e.preventDefault();$('searchResults').textContent='查询中…';
 try{await findCustomers($('query').value.trim())}catch(error){$('searchResults').textContent='查询失败：'+error.message}
});
async function showCustomer(id){
 $('details').hidden=false;$('details').scrollIntoView({behavior:'smooth',block:'start'});
 $('customerInfo').textContent='加载客户证据…';
 try{
  selected=await api('/api/shared-knowledge/customer/'+encodeURIComponent(id));
  const data=selected,co=data.company;
  $('customerInfo').replaceChildren();
  $('customerInfo').append(el('h3',co.name+' · '+(co.domain||'未知域名')),
   el('p','洛可旧进度：'+(data.historical_only.status||'未知')+'；澜晶进度：尚未首次联系'),
   el('p','历史提及产品：'+(data.historical_product_mentions.join('、')||'暂无明确数据')));
  const restrictions=$('restrictions');restrictions.replaceChildren();
  if(!data.restrictions.length)restrictions.append(el('p','没有已记录的限制，但仍需核验联系人及营销许可。'));
  else for(const r of data.restrictions.slice(0,15))restrictions.append(
   el('p',(r.severity==='hard_block'?'禁止联系／退信：':'需要人工核验：')+(r.reason||r.category)+' · '+r.evidence_ref));
  const info=$('historyEvidence');info.replaceChildren();info.append(el('h3','历史证据及客户偏好'));
  const entries=data.evidence.filter(x=>x.evidence_kind==='customer_reply').slice(0,8);
  if(!entries.length)info.append(el('p','没有直接客户回复证据，请勿猜测客户需求。'));
  else for(const item of entries)info.append(el('p',(item.observed_at||'未知日期')+' · '+item.summary));
  info.append(el('h3','历史联系人（需要重新确认）'));
  for(const c of data.contacts.slice(0,15))info.append(el('p',
   (c.name||'未知')+' · '+(c.role||'')+' · '+(c.business_email||'无邮箱')+
   (c.legacy_is_do_not_send?' [旧账号禁止发送]':'')));
  $('createResult').textContent='';
 }catch(e){selected=null;$('customerInfo').textContent='载入失败：'+e.message}
}
$('addCustomer').addEventListener('click',async()=>{
 if(!selected)return;
 const name=selected.company.name;
 if(!confirm('确认将 '+name+' 加入澜晶独立客户库？\n澜晶状态仍为首次未联系，且不会发送邮件或 WA。'))return;
 const button=$('addCustomer');button.disabled=true;
 try{
  const data=await api('/api/lanjing/accounts',{
   method:'POST',headers:{'Content-Type':'application/json'},
   body:JSON.stringify({identity_id:selected.identity_id})
  });
  $('createResult').textContent=(data.existing?'客户已存在：':'已加入澜晶：')+
   data.account.name+'；状态 '+data.account.status+'；没有发出任何消息。';
  await loadOverview();
 }catch(e){$('createResult').textContent='未成功：'+e.message}
 finally{button.disabled=false}
});
loadOverview();

async function loadLanjingProspects(){
 const area=$('prospectList');
 try{const data=await api('/api/lanjing/prospects');area.replaceChildren();
  area.append(el('p','澜晶独立潜客：'+data.count+' 家；未自动发送任何开发消息。'));
  if(!data.count)return;const ul=el('ul','');
  for(const p of data.prospects){const li=el('li',p.company_name+' · '+p.domain+' · '+(p.country||'国家待核验')+' · '+p.status+' · 来源：'+p.source);const btn=el('button','研究评分');btn.type='button';btn.addEventListener('click',()=>{const panel=el('div','');const evidence=el('textarea','');evidence.rows=5;evidence.placeholder='粘贴该企业官网的真实业务描述（证据文本）';const cat=el('label','');const category=el('input','');category.type='checkbox';cat.append(category,document.createTextNode('有明确塑料助剂类别证据'));const exactLabel=el('label','');const exact=el('input','');exact.type='checkbox';exactLabel.append(exact,document.createTextNode('有明确具体产品证据'));const save=el('button','保存研究评分');const result=el('p','');save.addEventListener('click',async()=>{try{const r=await api('/api/lanjing/prospects/'+p.id+'/evaluate',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({website_text:evidence.value,additive_category_evidence:category.checked,exact_product_evidence:exact.checked})});result.textContent='评分 '+r.score.total_score+' · '+r.score.status+' · 企业类型 '+(r.company_type||'待核实')+'；未发送';await loadLanjingProspects()}catch(e){result.textContent='评分失败：'+e.message}});panel.append(evidence,cat,exactLabel,save,result);li.append(btn,panel)});ul.append(li)}area.append(ul);
 }catch(e){area.textContent='读取澜晶潜客失败：'+e.message}
}
$('prospectForm').addEventListener('submit',async e=>{
 e.preventDefault();const note=$('prospectNotice');note.textContent='保存中…';
 try{const result=await api('/api/lanjing/prospects',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({company_name:$('prospectName').value,website:$('prospectWebsite').value,country:$('prospectCountry').value,source:'manual'})});
 note.textContent='已保存：'+result.prospect.company_name+'。尚未联系，不发送消息。';await loadLanjingProspects();
 }catch(err){note.textContent='保存失败：'+err.message}
});
loadLanjingProspects();
