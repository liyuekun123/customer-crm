"use strict";
/* M6-79: real in-place admin staff management. No employee mailbox passwords. */
(function installStaffTool(){
  const nav=document.getElementById("subtabs");
  if(!nav||nav.querySelector('[data-tool="employee-mailboxes"]'))return;
  const tab=document.createElement("button");
  tab.type="button";tab.className="subtab";
  tab.dataset.tool="employee-mailboxes";
  tab.textContent="员工管理";
  const anchor=nav.querySelector('[data-tool="customer-intake"]');
  if(anchor)anchor.insertAdjacentElement("afterend",tab);
  else nav.append(tab);
})();
async function loadToolEmployeeMailboxes(){
  const body=document.getElementById("toolsBody");
  body.replaceChildren();
  const node=(tag,value,cls)=>{
    const e=document.createElement(tag);
    if(value!==undefined&&value!==null)e.textContent=value;
    if(cls)e.className=cls;
    return e;
  };
  const section=node("section",undefined,"customer-detail-v2");
  const title=node("h2","员工管理");
  section.append(title);
  body.append(section);
  let state;
  const message=node("div","", "faint");
  message.setAttribute("role","status");
  const fetchState=async()=>{
    const result=await fetch("/api/admin/staff",{credentials:"same-origin",cache:"no-store"});
    if(result.status===401)return null;
    if(!result.ok)throw Error("员工管理服务不可用");
    const data=await result.json();
    if(!data.ok)throw Error("员工信息读取失败");
    return data;
  };
  const post=async(action,payload)=>{
    const fresh=await fetchState();
    if(!fresh||!fresh.csrf)throw Error("请先完成管理员验证");
    const res=await fetch("/api/admin/staff/"+action,{
      method:"POST",credentials:"same-origin",cache:"no-store",
      headers:{"Content-Type":"application/json","X-Crm-Staff-Csrf":fresh.csrf},
      body:JSON.stringify(payload)
    });
    const value=await res.json().catch(()=>({}));
    if(!res.ok||!value.ok)throw Error(value.detail||"操作未完成");
    return value;
  };
  const load=async()=>{
    section.replaceChildren(title);
    message.textContent="";
    try{state=await fetchState();}
    catch(err){
      section.append(node("p",err.message,"faint"));return;
    }
    if(!state){
      // A missing CRM session is handled at the canonical 4181 entrance.
      // Existing logged-in Alex sessions go straight to the employee list.
      if(location.hostname==="127.0.0.1" && location.port==="4180"){
        location.replace("http://127.0.0.1:4181/"+location.search+location.hash);
      }else{
        const next=location.pathname+location.search+location.hash;
        location.replace("/_auth/login?next="+encodeURIComponent(next));
      }
      return;
    }
    const header=node("div",undefined,"row-flex");
    header.style.justifyContent="space-between";
    header.append(node("span","员工账号 "+(state.items||[]).length+" 个","faint"));
    const refresh=node("button","刷新","ghost");refresh.type="button";
    refresh.addEventListener("click",load);header.append(refresh);
    section.append(header);
    const newBox=node("form",undefined,"card");
    newBox.style.margin="14px 0";
    newBox.append(node("h3","新增员工 · 管理员一次开通"));
    const addRow=node("div",undefined,"row-flex");
    const display=node("input");display.placeholder="员工姓名";display.required=true;
    display.maxLength=80;
    const email=node("input");email.type="email";email.placeholder="员工邮箱（@lanjingchemical.com）";
    email.required=true;email.maxLength=254;email.style.minWidth="220px";
    const pass=node("input");pass.type="password";pass.placeholder="初始 CRM 登录密码（至少8位）";
    pass.required=true;pass.minLength=8;pass.maxLength=128;
    pass.autocomplete="new-password";
    const repeat=node("input");repeat.type="password";repeat.placeholder="确认 CRM 登录密码";
    repeat.required=true;repeat.minLength=8;repeat.maxLength=128;
    repeat.autocomplete="new-password";
    const add=node("button","创建并开通登录","primary");add.type="submit";
    addRow.append(display,email);
    const passwordRow=node("div",undefined,"row-flex");
    passwordRow.style.marginTop="9px";
    passwordRow.append(pass,repeat,add);
    const inviteLabel=node("label",undefined,"faint");inviteLabel.style.cssText="display:flex;align-items:center;gap:8px;margin:10px 0 4px";
    const inviteMode=node("input");inviteMode.type="checkbox";
    inviteLabel.append(inviteMode,node("span","改为邀请员工自行设置密码（可选）"));
    inviteMode.addEventListener("change",()=>{
      pass.disabled=repeat.disabled=inviteMode.checked;
      pass.required=repeat.required=!inviteMode.checked;
      add.textContent=inviteMode.checked?"创建待激活账号":"创建并开通登录";
    });
    newBox.append(addRow,passwordRow,inviteLabel,
      node("p","员工创建后可直接使用完整企业邮箱和 CRM 密码登录。CRM 密码不是邮箱 SMTP/IMAP 密码；邮箱收发需另行配置独立连接，且仍需人工审批发信。","faint"));
    section.append(newBox);
    newBox.addEventListener("submit",async(ev)=>{
      ev.preventDefault();
      if(!inviteMode.checked && pass.value!==repeat.value){
        message.textContent="两次 CRM 登录密码不一致";return;
      }
      if(!window.confirm(inviteMode.checked
         ?"创建待激活员工账号？之后管理员可以生成一次性邀请码。"
         :"确认创建并立即开通此员工的 CRM 登录？邮箱外发不会自动启用。"))return;
      add.disabled=true;
      try{
        const address=email.value.trim().toLowerCase();
        if(inviteMode.checked){
          await post("add",{name:display.value.trim(),email:address});
        }else{
          const t=await fetch("/api/login-password/token",{
            credentials:"same-origin",cache:"no-store"});
          if(!t.ok)throw Error("管理员登录凭据已失效，请重新登录");
          const csrf=await t.json();
          const created=await fetch("/api/login-password/admin-create-employee",{
            method:"POST",credentials:"same-origin",cache:"no-store",
            headers:{"Content-Type":"application/json","X-Crm-Login-Csrf":csrf.csrf},
            body:JSON.stringify({name:display.value.trim(),email:address,
              new_password:pass.value})
          });
          const result=await created.json().catch(()=>({}));
          if(!created.ok||!result.ok)throw Error(result.detail||"账号创建失败");
        }
        pass.value="";repeat.value="";
        await load();
        message.textContent=inviteMode.checked
          ?"员工已添加为待激活账号。可在员工列表中生成一次性激活码。"
          :"员工账号已开通。请使用完整邮箱和设置的 CRM 密码直接登录；首次登录后建议修改密码。邮箱收发另行配置。";
      }catch(err){message.textContent=err.message;add.disabled=false;}
    });
    const ownership=node("details",undefined,"card");
    ownership.style.margin="14px 0";
    const ownershipTitle=node("summary","客户归属调整（只转交业务负责人）");
    const panel=node("div");panel.style.padding="12px 0 0";
    const hint=node("p","所有客户仍然共享可查看。未结束的发件/自动任务必须由原负责人先处理；历史邮件不转成新员工发信。","faint");
    const searchRow=node("div",undefined,"row-flex");
    const search=node("input");search.placeholder="搜索客户名称或 CRM 编号";search.maxLength=100;
    search.style.minWidth="240px";
    const find=node("button","搜索客户","ghost");find.type="button";
    searchRow.append(search,find);
    const matches=node("div");matches.style.margin="9px 0";
    const notice=node("p","","faint");notice.setAttribute("role","status");
    panel.append(hint,searchRow,matches,notice);
    ownership.append(ownershipTitle,panel);
    section.append(ownership);
    const lookup=async()=>{
      matches.replaceChildren();notice.textContent="";
      if(search.value.trim().length<2){notice.textContent="至少输入两个字符";return;}
      find.disabled=true;
      try{
        const resp=await fetch("/api/admin/staff/ownership-search?q="+encodeURIComponent(search.value.trim()),
          {credentials:"same-origin",cache:"no-store"});
        if(!resp.ok)throw Error("客户归属查询失败");
        const payload=await resp.json();
        if(!payload.items.length){notice.textContent="没有匹配客户";return;}
        for(const item of payload.items){
          const line=node("div");line.style.cssText="padding:10px 0;border-bottom:1px solid var(--line,#ddd)";
          line.append(node("b",item.name+" · "+item.customer_id));
          line.append(node("div","当前负责人："+(item.owner_name||"未分配"),"faint"));
          if(item.blocked){
            line.append(node("div","暂不可转交：待处理邮件 "+item.blocking_email+
              "、WhatsApp "+item.blocking_whatsapp+"、自动任务 "+item.blocking_worker_tasks,"faint"));
          }else{
            const row=node("div",undefined,"row-flex");row.style.marginTop="7px";
            const target=node("select");target.setAttribute("aria-label","新客户负责人");
            for(const employee of (state.items||[]).filter(x=>x.role==="sales"&&x.status==="active"&&x.user_id!==item.owner_user_id)){
              const option=node("option",employee.name||employee.username);
              option.value=employee.user_id;target.append(option);
            }
            const reason=node("input");reason.placeholder="转交原因（至少4字）";
            reason.maxLength=160;
            const action=node("button","确认转交","ghost");action.type="button";
            action.disabled=!target.options.length;
            row.append(target,reason,action);line.append(row);
            action.addEventListener("click",async()=>{
              if(reason.value.trim().length<4){notice.textContent="请填写具体转交原因（至少4字）";return;}
              const recipient=target.options[target.selectedIndex]?.textContent||"";
              if(!window.confirm("确认将客户 "+item.name+" 转交给 "+recipient+"？客户历史邮件不变，且不会自动发信。"))return;
              action.disabled=true;
              try{
                const result=await post("transfer-customer",{
                  customer_id:item.customer_id,to_user_id:target.value,
                  expected_owner_user_id:item.owner_user_id,reason:reason.value.trim()
                });
                notice.textContent="转交成功。人工任务调整 "+result.open_tasks_reassigned+" 条；历史邮件和发信身份不变。";
                line.remove();
              }catch(err){notice.textContent=err.message;action.disabled=false;}
            });
          }
          matches.append(line);
        }
      }catch(err){notice.textContent=err.message;}
      finally{find.disabled=false;}
    };
    find.addEventListener("click",lookup);
    search.addEventListener("keydown",e=>{if(e.key==="Enter"){e.preventDefault();lookup();}});
    const list=node("div");
    list.style.marginTop="16px";
    let staged=[];
    try{
      const r=await fetch("/api/admin/employee-mailboxes/staged",{
        credentials:"same-origin",cache:"no-store"});
      if(r.ok)staged=(await r.json()).items||[];
    }catch(_){/* Employee list remains available without mailbox setup. */}
    for(const item of (state.items||[])){
      const card=node("div",undefined,"crow");
      card.style.padding="13px 0";card.style.display="block";
      const top=node("div",undefined,"row-flex");
      const heading=node("b",(item.name||item.username)+" · "+(item.role==="admin"?"管理员":"员工"));
      const waiting=item.status!=="active"&&item.transport==="unconfigured";
      const pill=node("span",item.status==="active"?"正常":waiting?"待激活":"已暂停","pill");
      top.append(heading,pill);
      card.append(top);
      card.append(node("div",item.email||item.username,"faint"));
      const detail=item.mail_route==="legacy_4192"
        ?"沿用正式邮箱服务（4192）":
        item.mail_enabled?"独立邮箱通道已启用":
        item.transport==="ready"?"独立邮箱已登记 · 当前禁发":
        item.transport==="unconfigured"?"独立邮箱尚未配置":"独立邮箱待核验";
      card.append(node("div",detail,"faint"));
      const dormant=staged.find(x=>x.account_id===item.account_id &&
        x.email===item.username && item.role==="sales" && item.status==="active");
      if(dormant){
        const setup=node("details");setup.style.marginTop="10px";
        setup.append(node("summary","配置此员工的独立邮箱（管理员）"));
        const panel=node("div");panel.style.padding="9px 0";
        panel.append(node("p","仅配置专属邮箱密码并核验 IMAP 与 SMTP 身份；不会收取邮件或发送测试信。邮箱仍禁发，待独立连接器验收后另行开通。","faint"));
        const status=node("p","凭据："+(
          dormant.credential==="present"?"已保存":
          dormant.credential==="missing"?"尚未保存":"暂不可读取"),"faint");
        const pw=node("input");pw.type="password";pw.placeholder="独立邮箱密码（不是 CRM 登录密码）";
        pw.autocomplete="new-password";pw.maxLength=1024;
        const actionRow=node("div",undefined,"row-flex");
        const save=node("button",dormant.credential==="present"?"更新邮箱密码":"保存邮箱密码","ghost");
        save.type="button";
        const verify=node("button","核验 IMAP/SMTP 登录（不发信）","ghost");
        verify.type="button";verify.disabled=dormant.credential!=="present";
        const connect=node("button",
          dormant.isolated_queue_ready?"恢复连接只读邮箱":"开通独立收件（禁发）",
          "ghost");
        connect.type="button";connect.disabled=dormant.credential!=="present";
        const feedback=node("div","","faint");feedback.setAttribute("role","status");
        actionRow.append(save,verify,connect);
        panel.append(status,pw,actionRow,feedback);
        setup.append(panel);card.append(setup);
        const mailboxPost=async(action,body)=>{
          const token=await fetch("/api/admin/employee-mailboxes/staged",{
            credentials:"same-origin",cache:"no-store"});
          if(!token.ok)throw Error("管理员登录已过期");
          const session=await token.json();
          const response=await fetch("/api/admin/employee-mailboxes/"+
              encodeURIComponent(dormant.account_id)+"/"+action,{
            method:"POST",credentials:"same-origin",cache:"no-store",
            headers:{"Content-Type":"application/json",
                     "X-Mailbox-Admin-Csrf":session.csrf},
            body:JSON.stringify(body)});
          const result=await response.json().catch(()=>({}));
          if(!response.ok)throw Error(result.detail||"操作未完成");
          return result;
        };
        save.addEventListener("click",async()=>{
          if(!pw.value){feedback.textContent="请填写邮箱密码";return;}
          if(!window.confirm("确认保存 "+dormant.email+" 的独立邮箱凭据？不会自动开启外发。"))return;
          save.disabled=true;
          try{
            const secret=pw.value;pw.value="";
            await mailboxPost("credential",{mode:dormant.credential==="present"?"replace":"create",password:secret});
            feedback.textContent="独立邮箱凭据已保存。接下来可执行身份核验，仍不会发邮件。";
            dormant.credential="present";verify.disabled=false;
            connect.disabled=false;
            status.textContent="凭据：已保存";
          }catch(err){feedback.textContent=err.message;}
          finally{pw.value="";save.disabled=false;}
        });
        verify.addEventListener("click",async()=>{
          if(!window.confirm("只测试 IMAP 登录和 SMTP AUTH/NOOP，不发送任何邮件。继续？"))return;
          verify.disabled=true;
          try{
            const result=await mailboxPost("authenticate",{confirm:"auth_only"});
            feedback.textContent=result.ok
              ?"IMAP 与 SMTP 身份核验通过；独立收发连接器尚未配置，禁止发信。"
              :"身份核验未通过，请确认邮箱密码或服务连接。未发送邮件。";
          }catch(err){feedback.textContent=err.message;}
          finally{verify.disabled=false;}
        });
        connect.addEventListener("click",async()=>{
          if(!window.confirm("为 "+dormant.email+" 启动独立只读收件服务并分配专属本机端口？系统将先核验 IMAP/SMTP 身份，但不会发送邮件、开放 SMTP 发件或使用其他员工邮箱。"))return;
          connect.disabled=true;
          feedback.textContent="正在核验邮箱身份与只读工作进程…";
          try{
            const outcome=await mailboxPost("connect-readonly",{
              confirm:"connect_readonly"});
            if(!outcome.ok || !outcome.inbound_ready)throw Error("只读邮箱连接未完成");
            await load();
            message.textContent=outcome.mailbox+" 已连接只读收件，独立端口 "+
              outcome.bridge_port+"；SMTP 发件仍禁用。";
          }catch(err){
            feedback.textContent=err.message+"。如进程已启动但连接失败，请管理员核查状态，禁止重复覆盖。";
            connect.disabled=false;
          }
        });
      }
      if(item.role==="sales"){
        const actionRow=node("div",undefined,"row-flex");actionRow.style.marginTop="8px";
        const button=node("button",item.can_suspend?"暂停账号":item.can_resume?"恢复登录":"待开通登录","ghost");
        button.type="button";button.disabled=!(item.can_suspend||item.can_resume);
        button.addEventListener("click",async()=>{
          const op=item.can_suspend?"suspend":"resume";
          const verb=item.can_suspend?"暂停":"恢复登录";
          if(!window.confirm("确认"+verb+" "+item.username+"？"+" 不会自动发出邮件。"))return;
          button.disabled=true;
          try{
            const result=await post(op,{user_id:item.user_id,
              confirmation:(item.can_suspend?"SUSPEND ":"RESUME ")+item.username});
            await load();
            message.textContent=result.external_schedules_require_manual_review?
              "账号已暂停，但原有外部定时邮件需要另行核对。":
              verb+"操作完成。独立邮件发信状态不变。";
          }catch(err){message.textContent=err.message;button.disabled=false;}
        });
        actionRow.append(button);card.append(actionRow);
      }
      if(item.can_initialize){
        const setup=node("details");setup.style.marginTop="8px";
        setup.append(node("summary","邀请员工自行激活登录"));
        const content=node("div");content.style.padding="8px 0";
        const description=node("p","生成一次性激活码，员工自行设置首次 CRM 密码；24 小时有效。重新生成后旧码失效。","faint");
        const generate=node("button","生成一次性激活码","ghost");generate.type="button";
        const info=node("div","","faint");info.setAttribute("role","status");
        const secretDisplay=node("code");secretDisplay.style.cssText="display:block;margin:8px 0;word-break:break-all;user-select:all";
        const copy=node("button","复制激活信息","primary");copy.type="button";copy.hidden=true;
        const publicOrigin=["127.0.0.1","localhost"].includes(location.hostname)
          ?"https://crm.lanjingchemical.com":location.origin;
        const activateUrl=publicOrigin+"/_auth/activate";
        content.append(description,generate,info,secretDisplay,
          node("p","激活地址："+activateUrl,"faint"),copy);
        setup.append(content);card.append(setup);
        let currentSecret="";
        generate.addEventListener("click",async()=>{
          if(!window.confirm("确认生成 "+item.username+" 的一次性激活码？原有未使用的激活码将失效。"))return;
          generate.disabled=true;secretDisplay.textContent="";copy.hidden=true;currentSecret="";
          try{
            const response=await fetch("/api/login-password/token",{credentials:"same-origin",cache:"no-store"});
            if(!response.ok)throw Error("管理员登录已过期");
            const t=await response.json();
            const issued=await fetch("/api/login-password/invite",{
              method:"POST",credentials:"same-origin",cache:"no-store",
              headers:{"Content-Type":"application/json","X-Crm-Login-Csrf":t.csrf},
              body:JSON.stringify({user_id:item.user_id})
            });
            const result=await issued.json().catch(()=>({}));
            if(!issued.ok||!result.ok)throw Error(result.detail||"激活码生成失败");
            currentSecret=result.activation_code;
            secretDisplay.textContent=currentSecret;copy.hidden=false;
            info.textContent="激活码只显示本次，请通过可信渠道交给员工本人。";
          }catch(err){info.textContent=err.message;}
          finally{generate.disabled=false;}
        });
        copy.addEventListener("click",async()=>{
          if(!currentSecret)return;
          const value="澜晶 CRM 首次登录激活\n账号："+item.username+
            "\n激活地址："+activateUrl+"\n一次性激活码："+currentSecret+
            "\n请在24小时内设置你的 CRM 登录密码。";
          try{
            await navigator.clipboard.writeText(value);
            info.textContent="已复制激活信息，请只发送给该员工本人。";
          }catch(err){info.textContent="无法自动复制，请手动选中上方激活码。";}
        });
      }
      if(item.role==="sales" && item.status==="active"){
        const change=node("details");
        change.style.marginTop="8px";
        change.append(node("summary","重置 CRM 登录密码"));
        const wrap=node("form");wrap.style.padding="8px 0";
        const pw=node("input");pw.type="password";pw.autocomplete="new-password";
        pw.minLength=8;pw.maxLength=128;pw.required=true;pw.placeholder="新登录密码（至少8位）";
        const repeated=node("input");repeated.type="password";repeated.autocomplete="new-password";
        repeated.minLength=8;repeated.maxLength=128;repeated.required=true;
        repeated.placeholder="再次输入新密码";repeated.style.marginTop="6px";
        const submit=node("button","确认重置 CRM 密码","ghost");submit.type="submit";
        const hint=node("div","","faint");hint.setAttribute("role","status");
        wrap.append(pw,repeated,submit,hint);change.append(wrap);
        card.append(change);
        wrap.addEventListener("submit",async ev=>{
          ev.preventDefault();
          if(pw.value!==repeated.value){hint.textContent="两次密码不一致";return;}
          if(!window.confirm("重置 "+item.username+" 的 CRM 登录密码？旧登录会话会失效，邮箱密码不会改变。"))return;
          const value=pw.value;pw.value="";repeated.value="";submit.disabled=true;
          try{
            const tokenResponse=await fetch("/api/login-password/token",{credentials:"same-origin",cache:"no-store"});
            if(!tokenResponse.ok)throw Error("请重新登录管理员账号");
            const token=await tokenResponse.json();
            const response=await fetch("/api/login-password/admin-reset",{
              method:"POST",credentials:"same-origin",cache:"no-store",
              headers:{"Content-Type":"application/json","X-Crm-Login-Csrf":token.csrf},
              body:JSON.stringify({user_id:item.user_id,new_password:value})
            });
            const result=await response.json().catch(()=>({}));
            if(!response.ok||!result.ok)throw Error(result.detail||"重置失败");
            hint.textContent="CRM 登录密码已重置，旧会话已失效。请员工使用完整邮箱和新密码登录。";
          }catch(err){hint.textContent=err.message;}
          finally{submit.disabled=false;}
        });
      }
      list.append(card);
    }
    section.append(list,message);
  };
  await load();
}
