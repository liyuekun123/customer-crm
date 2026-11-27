"use strict";
// M6-16: complete navigation shell with a deliberately small, audited set of
// owner-scoped read-only API calls. Never load the legacy global CRM app.js.
(() => {
  const originalCRM=location.pathname.startsWith("/employee-workspace");
  const apiRoot=originalCRM?"/api/employee-workspace":"/api/workspace";
  const titles = {
    today:["我的工作台","公司客户共享查看，业务负责人独立归属"],
    customers:["客户管理","所有客户资料共享查看，负责人决定跟进与发送权限"],
    directory:["共享客户目录","全部客户共享查看，负责人和排除状态清晰标记"],
    contacts:["联系人","所有客户的联系人信息共享查看"],
    tasks:["跟进任务","所有客户跟进历史共享查看，执行归负责人"],
    quotes:["报价台账","所有客户报价信息共享查看"],
    events:["沟通时间线","客户沟通历史共享查看，个人邮箱凭据不共享"],
    approvals:["待审批邮件","只读审核状态；审批操作尚未开放"],
    prospects:["潜客候选","公司级研究与个人商业执行尚未完成隔离"],
    notifications:["消息与异常","个人化推送暂不在试用环境启用"],
    attention:["消息与异常","当前只读环境不执行异常处理"],
    tools:["工具与设置","业务工具需完成独立账号验收后开放"],
    accounts:["个人账号","当前登录身份与个人邮箱配置状态"]
  };
  const labels = {
    customers:{name:"客户名称",country:"国家",owner_name:"负责人",status:"状态",priority:"优先级",excluded:"开发标记"},
    directory:{name:"客户名称",country:"国家",owner_name:"负责人",excluded:"开发标记"},
    contacts:{customer_name:"客户",name:"联系人",role:"角色",email:"邮箱",email_status:"邮箱状态",owner_name:"负责人"},
    tasks:{customer_name:"客户",action:"下一动作",due_date:"计划日期",status:"状态",priority:"优先级",owner_name:"负责人"},
    quotes:{customer_name:"客户",product_name:"产品",price:"价格",currency:"货币",incoterm:"贸易术语",owner_name:"负责人"},
    events:{customer_name:"客户",channel:"渠道",direction:"方向",subject:"主题",occurred_at_bj:"沟通时间",owner_name:"负责人"},
    outbox:{customer_name:"客户",subject:"主题",status:"状态",approval_status:"审批",send_at_beijing:"计划发送",owner_name:"负责人"}
  };
  const $=id=>document.getElementById(id);
  let page="today", currentUser=null, seq=0;
  const pageOffsets={};
  if(!originalCRM){
    titles.customers[1]="演示库仅显示当前员工负责的客户";
    titles.contacts[1]="演示库按员工隔离联系人";
    titles.tasks[1]="演示库按员工隔离跟进任务";
    titles.quotes[1]="演示库按员工隔离报价";
    titles.events[1]="演示库按员工隔离沟通历史";
  }

  function node(tag,cl,text) {
    const el=document.createElement(tag);
    if(cl)el.className=cl;
    if(text!==undefined && text!==null) el.textContent=String(text);
    return el;
  }
  function insert(target,...els){els.forEach(el=>target.append(el));return target;}
  function panel(title){return insert(node("section","panel"),node("h2","",title));}
  function paragraph(text){return node("p","",text);}
  function locked(title,body) {
    const p=panel(title),box=node("div","locked");
    insert(box,node("span","tag","暂未开放"),insert(node("div"),node("b","",title),paragraph(body)));
    return insert(p,box);
  }
  function showError(err) {
    $("content").replaceChildren(node("div","error","无法读取个人工作区："+err.message));
  }
  async function get(path) {
    const r=await fetch(path,{credentials:"same-origin",cache:"no-store"});
    if(r.status===401){location.assign("/_auth/login");throw Error("登录会话过期");}
    if(!r.ok)throw Error("HTTP "+r.status);
    return await r.json();
  }
  function table(data,kind,detail=false) {
    const wrap=node("div","table-wrap"),tab=node("table","records");
    const fields=Object.keys(labels[kind]);
    const head=node("thead"),tr=node("tr");
    for(const f of fields)insert(tr,node("th","",labels[kind][f]));
    insert(head,tr);insert(tab,head);
    const tbody=node("tbody");
    for(const rec of data) {
      const row=node("tr");
      fields.forEach((f,i)=>{
        const td=node("td");
        if(detail && i===0) {
          const btn=node("button","link",rec[f]||"未命名");
          btn.type="button";
          btn.addEventListener("click",()=>openCustomer(rec.id));
          insert(td,btn);
        } else insert(td,node("span","",f==="excluded"? (rec[f]?"已排除":"正常"):(rec[f]??"—")));
        insert(row,td);
      });
      insert(tbody,row);
    }
    insert(tab,tbody);insert(wrap,tab);
    return wrap;
  }
  async function list(kind) {
    const offset=pageOffsets[kind]||0;
    const data=await get(apiRoot+"/"+kind+"?limit=100&offset="+offset);
    const p=panel(kind==="outbox"?"客户邮件与审批状态（只读）":titles[kind][0]);
    insert(p,paragraph(originalCRM?("共 "+data.total+" 条共享记录；负责人决定业务操作归属，不限制查看。"):("共 "+data.total+" 条演示记录，按员工身份隔离。")));
    if(!data.items.length)insert(p,node("div","empty","目前没有可展示的记录"));
    else insert(p,table(data.items,kind,kind==="customers"||kind==="directory"));
    if(data.total>100) {
      const nav=node("div","action-bar");
      const first=offset+1, last=Math.min(offset+data.items.length,data.total);
      insert(nav,node("span","muted","显示第 "+first+"–"+last+" 条，共 "+data.total+" 条"));
      const group=node("div");
      const prev=node("button","btn","上一页");
      prev.disabled=offset===0;
      prev.addEventListener("click",()=>{pageOffsets[kind]=Math.max(0,offset-100);navigate(kind);});
      const next=node("button","btn","下一页");
      next.disabled=offset+100>=data.total;
      next.addEventListener("click",()=>{pageOffsets[kind]=offset+100;navigate(kind);});
      insert(group,prev,next);insert(nav,group);insert(p,nav);
    }
    return p;
  }
  async function openCustomer(id) {
    const ticket=++seq;
    try {
      const data=await get(apiRoot+"/customers/"+encodeURIComponent(id)+"/detail");
      if(ticket!==seq)return;
      const c=data.customer;
      const title=$("page-title");
      title.textContent=c.name;
      $("page-subtitle").textContent=[c.country,c.region,c.status].filter(Boolean).join(" · ");
      const content=$("content");content.replaceChildren();
      const p=panel("客户资料");
      insert(p,paragraph("客户负责人："+(c.owner_name||c.owner_user_id)+"　｜　客户类型："+(c.customer_type||"未分类")));
      if(c.notes)insert(p,paragraph("客户备注："+c.notes));
      if(c.profile_md)insert(p,paragraph("客户背景："+c.profile_md));
      insert(p,paragraph("只读访问：客户交接、信息修改与邮件发送均未在试用环境启用。"));
      const back=node("button","btn","返回客户管理");
      back.addEventListener("click",()=>navigate("customers"));
      insert(p,back);insert(content,p);
      for(const [kind,label] of [["contacts","联系人"],["tasks","跟进任务"],["quotes","报价历史"],["events","沟通摘要"]]){
        const records=data.relations[kind]||[];
        const part=panel(label+" · "+records.length);
        if(!records.length)insert(part,node("div","empty","暂无记录"));
        else {
          for(const rec of records){
            const l=kind==="contacts"?[rec.name,rec.role,rec.email,rec.phone,rec.whatsapp]:
               kind==="tasks"?[rec.action,rec.note,rec.due_date,rec.status]:
               kind==="quotes"?[rec.product_name,rec.price,rec.currency,rec.incoterm,rec.note]:
               [rec.subject,rec.summary,rec.body,rec.occurred_at_bj];
            insert(part,paragraph(l.filter(Boolean).join(" · ")));
          }
        }
        insert(content,part);
      }
    } catch(err){if(ticket===seq)showError(err);}
  }
  function stat(label,value,accent=false){
    const s=node("div","stat");insert(s,node("span","",label),node("strong",accent?"accent":"",value));return s;
  }
  async function dashboard() {
    const d=await get(apiRoot+"/summary");
    currentUser=d.user;
    $("employee").textContent=d.user.display_name+" · "+d.user.role;
    const root=node("div");
    const stats=node("div","stats");
    for(const [title,key] of [["公司客户","customers"],["我的负责客户","owned_customers"],["开放任务","tasks"],["报价记录","quotes"]]){
      const value=key==="owned_customers"?(d.counts.owned_customers??d.counts.customers):d.counts[key];
      insert(stats,stat(title,value,key==="email_drafts"));
    }
    insert(root,stats);
    const grid=node("div","row-cards");
    const a=panel("今天优先关注");
    insert(a,paragraph(originalCRM?"公司全部客户资料共享查看；客户负责人和任务执行人独立归属。当前只读，不会运行自动获客或发信。":"演示库仅展示本人样例客户，所有业务操作均未开放。"));
    const btn=node("button","btn","查看我的任务");
    btn.addEventListener("click",()=>navigate("tasks"));
    insert(a,btn);
    const b=panel("我的账号");
    insert(b,paragraph("登录邮箱："+d.user.username),
      paragraph("当前角色："+d.user.role),
      paragraph("发信审批、客户写入、WhatsApp：尚未开放"));
    insert(grid,a,b);insert(root,grid);
    const listData=await get(apiRoot+"/customers?limit=5");
    const section=panel("公司共享客户 · 最近列表");
    if(listData.items.length)insert(section,table(listData.items,"customers",true));
    else insert(section,node("div","empty","暂无公司客户"));
    insert(root,section);
    return root;
  }
  async function accounts() {
    const data=await get(originalCRM?apiRoot+"/accounts":"/api/pilot/accounts");
    const box=panel("个人邮箱与工作账号");
    const me=await get("/api/session/me");
    insert(box,paragraph("登录邮箱："+me.user.username),
       paragraph("显示名称："+me.user.display_name),
       paragraph("员工角色："+me.user.role));
    for(const row of data.accounts){
      const p=node("div","locked");
      insert(p,node("span","tag",row.channel.toUpperCase()),
        insert(node("div"),node("b","",row.address),
          paragraph(row.enabled?"已登记，当前仍禁止真实发送":"试用邮箱已登记，真实收发尚未授权")));
      insert(box,p);
    }
    return box;
  }
  async function render(kind) {
    if(kind==="today")return dashboard();
    if(kind==="accounts")return accounts();
    if(kind==="approvals") {
      const box=node("div");
      insert(box,await list("outbox"),locked("邮件审批与发送","员工邮箱收发、审批哈希、队列重试和原线程验证尚未全部完成；本试用不可发信。"));
      return box;
    }
    if(kind==="directory") {
      if(!originalCRM)return locked("共享客户目录","当前独立演示环境没有真实公司的共享客户库。");
      return list("directory");
    }
    if(labels[kind] && kind!=="outbox")return list(kind);
    return locked(titles[kind][0],"该模块仍依赖公司级研究或独立员工操作授权，当前只读工作区暂未开放。");
  }
  async function navigate(kind) {
    if(!titles[kind])kind="today";
    const ticket=++seq;
    page=kind;
    for(const el of document.querySelectorAll("[data-view]")){
      const selected=el.dataset.view===kind;
      el.classList.toggle("active",selected);
      el.setAttribute("aria-current",selected?"page":"false");
    }
    $("page-title").textContent=titles[kind][0];
    $("page-subtitle").textContent=titles[kind][1];
    $("content").replaceChildren(node("div","skeleton","正在读取本人业务数据…"));
    try{
      const result=await render(kind);
      if(ticket===seq)$("content").replaceChildren(result);
    }catch(err){if(ticket===seq)showError(err);}
    history.replaceState(null,"","#"+kind);
  }
  for(const el of document.querySelectorAll("[data-view]")){
    el.addEventListener("click",()=>navigate(el.dataset.view));
  }
  const hash=location.hash.replace(/^#/,"");
  navigate(titles[hash]?hash:"today");
})();