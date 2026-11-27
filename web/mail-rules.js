"use strict";
const $=(id)=>document.getElementById(id);
const state={page:1,pages:1,days:7,search:"",hitsPage:1,hitsPages:1};
function cell(row,value,cls){const x=document.createElement("td");x.textContent=String(value??"");if(cls)x.className=cls;row.append(x);return x;}
function drawTable(target,items,fields){const body=$(target);body.replaceChildren();for(const item of items){const tr=document.createElement("tr");for(const [key,cls] of fields)cell(tr,item[key],cls);body.append(tr);}if(!items.length){const tr=document.createElement("tr");const td=cell(tr,"无匹配记录");td.colSpan=fields.length;}}
function metric(label,value){const div=document.createElement("div");div.className="metric";const x=document.createElement("span");x.textContent=label;const n=document.createElement("strong");n.textContent=String(value??"—");div.append(x,n);return div;}
async function load(){const url=new URL("/api/admin/mail-gates",window.location.origin);url.searchParams.set("days",state.days);url.searchParams.set("page",state.page);url.searchParams.set("page_size",25);url.searchParams.set("search",state.search);$("notice").textContent="正在读取…";try{const res=await fetch(url,{credentials:"same-origin",cache:"no-store"});if(!res.ok)throw new Error(res.status===403?"只有验证的管理员可以查看规则审计":"服务返回 HTTP "+res.status);const data=await res.json();state.pages=data.pages;state.page=data.page;$("notice").textContent=`最近 ${data.days} 天：${data.total} 条客户/入口最近状态；只读 · ${data.since} 起`;
const f=$("funnel");f.replaceChildren();for(const [k,label] of [["provider_calls","AI Provider 调用"],["drafts_created","新增邮件实体"],["current_pending_created_since","目前仍待审的新邮件"],["sent_since","已发送邮件"]])f.append(metric(label,data.funnel[k]));
drawTable("rules",data.rules,[["rule_id","code"],["description",""],["owner_service","code"],["required_evidence",""],["recovery",""]]);
const rows=data.rows.map(r=>({...r,counts:`${r.attempt_count} 次尝试 / ${r.rejected_count} 次拒稿`}));drawTable("records",rows,[["last_attempt_at",""],["customer_id","code"],["task_name","code"],["last_outcome",""],["rule_id","code"],["reason","reason"],["counts",""]]);
$("pageInfo").textContent=`第 ${state.page} / ${state.pages} 页`;$("goPage").max=state.pages;$("goPage").value=state.page;$("prev").disabled=state.page<=1;$("next").disabled=state.page>=state.pages;
}catch(e){$("notice").textContent=e.message;$("notice").className="error";}}
async function loadHits(){const url=new URL("/api/admin/mail-gates/hits",window.location.origin);url.searchParams.set("days",Math.min(7,state.days));url.searchParams.set("page",state.hitsPage);url.searchParams.set("page_size",25);url.searchParams.set("search",state.search);$("hitsNotice").textContent="正在读取…";try{const res=await fetch(url,{credentials:"same-origin",cache:"no-store"});if(!res.ok)throw new Error("拦截流水无法读取：HTTP "+res.status);const data=await res.json();state.hitsPages=data.pages;state.hitsPage=data.page;$("hitsNotice").textContent=`共 ${data.total} 次真实被拒绝的尝试 · 只保留7天`;
const rows=data.rows.map(x=>({timestamp:x.timestamp,email_id:x.email_id,customer_id:x.customer_id,stage:x.stage,detail:(x.findings||[]).map(f=>`[${f.rule_id}] ${f.reason}；恢复：${f.recovery}；证据：${f.evidence_ref}`).join(" | ")+`；正文版本：${(x.content_hash||"").slice(0,12)}；证据版本：${(x.evidence_revision||"").slice(0,12)}`}));drawTable("hits",rows,[["timestamp",""],["email_id","code"],["customer_id","code"],["stage",""],["detail","reason"]]);
$("hitsPageInfo").textContent=`第 ${state.hitsPage} / ${state.hitsPages} 页`;$("hitsGoPage").max=state.hitsPages;$("hitsGoPage").value=state.hitsPage;$("hitsPrev").disabled=state.hitsPage<=1;$("hitsNext").disabled=state.hitsPage>=state.hitsPages;
}catch(e){$("hitsNotice").textContent=e.message;$("hitsNotice").className="error";}}
$("apply").onclick=()=>{state.days=Number($("days").value)||7;state.search=$("search").value.trim();state.page=1;state.hitsPage=1;load();loadHits();};
$("prev").onclick=()=>{if(state.page>1){state.page--;load();}};
$("next").onclick=()=>{if(state.page<state.pages){state.page++;load();}};
$("go").onclick=()=>{state.page=Math.max(1,Math.min(state.pages,Number($("goPage").value)||1));load();};
$("search").addEventListener("keydown",e=>{if(e.key==="Enter")$("apply").click();});load();
$("hitsPrev").onclick=()=>{if(state.hitsPage>1){state.hitsPage--;loadHits();}};
$("hitsNext").onclick=()=>{if(state.hitsPage<state.hitsPages){state.hitsPage++;loadHits();}};
$("hitsGo").onclick=()=>{state.hitsPage=Math.max(1,Math.min(state.hitsPages,Number($("hitsGoPage").value)||1));loadHits();};loadHits();

let aiPage=1,aiPages=1;
async function loadAIValidation(){
 const params=new URLSearchParams({days:$("aiDays").value,search:$("aiSearch").value,page:String(aiPage),page_size:"25"});
 $("aiNotice").textContent="正在读取…";
 try{
  const res=await fetch("/api/admin/mail-gates/ai-validation-failures?"+params,{credentials:"same-origin",cache:"no-store"});
  if(!res.ok)throw new Error("读取失败 HTTP "+res.status);
  const data=await res.json();aiPages=data.pages;
  $("aiNotice").textContent="共 "+data.total+" 条；"+Object.entries(data.stage_counts||{}).map(([k,v])=>k+" "+v).join(" · ");
  const labels={pre_provider:"调用前",post_provider:"模型返回后",draft_persist:"入库"};
  drawTable("aiFailures",data.rows.map(x=>({time:x.timestamp,who:[x.customer_id,x.owner_user_id,x.task_id,x.email_id].filter(Boolean).join(" / "),stage:x.lane+" / "+(labels[x.stage]||x.stage),calls:x.real_calls==null?"未关联":x.real_calls,detail:(x.reasons||[]).join("；")+" | "+(x.checks||[]).map(c=>c.rule+(c.expected_stage?" 应在"+(labels[c.expected_stage]||c.expected_stage):" 待归类")+(c.timing_review?"（检查时机待核）":"")).join("；")+" | "+(x.provider_receipts||[]).map(r=>r.audit_id+":"+r.receipt_source).join("；")})),[["time",""],["who","code"],["stage",""],["calls",""],["detail","reason"]]);
  $("aiPage").textContent=aiPage+" / "+aiPages;
  $("aiPrev").disabled=aiPage<=1;$("aiNext").disabled=aiPage>=aiPages;
 }catch(e){$("aiNotice").textContent=e.message;}
}
$("aiApply").onclick=()=>{aiPage=1;loadAIValidation();};
$("aiPrev").onclick=()=>{if(aiPage>1){aiPage--;loadAIValidation();}};
$("aiNext").onclick=()=>{if(aiPage<aiPages){aiPage++;loadAIValidation();}};
loadAIValidation();
