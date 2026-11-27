"use strict";
/* M6-20 original CRM HTML/CSS read-only adapter.
   Renders into the real #view-customers/#list/#detail containers using the
   original component CSS classes. No legacy app.js or mutating endpoints. */
(function () {
  const $ = selector => document.querySelector(selector);
  const root = "/api/employee-workspace";
  const STOP_DEVELOPMENT_REASONS = ["行业不匹配", "重复客户", "无业务相关性", "明确拒绝", "无采购需求", "联系人无效", "竞争对手/同行", "合规/风险限制", "其他"];
  let all = [], currentId = null, ticket = 0;

  function node(tag, cls, value) {
    const e=document.createElement(tag);
    if(cls)e.className=cls;
    if(value!==undefined&&value!==null)e.textContent=String(value);
    return e;
  }
  function add(parent) {
    for(let i=1;i<arguments.length;i++)parent.append(arguments[i]);
    return parent;
  }
  function pill(text,cl) { return node("span","pill "+(cl||"st"),text); }
  function isIntakePending(c) {
    return !!(c && c.excluded && c.source_primary==="Customer Intake"
              && c.status==="待背调" && !c.merged_into);
  }
  function field(label,value) {
    if(value===undefined||value===null||value==="")return null;
    return add(node("div","who"),node("b","",label+": "),node("span","",value));
  }
  function section(parent,title) {
    add(parent,node("div","section-title",title));
    const div=node("div","contacts");
    parent.append(div);
    return div;
  }
  function date(v){return v?String(v).slice(0,16):"—";}
  function note(parent,text,limit) {
    const value=String(text||"").trim();
    if(!value)return;
    const cut=value.search(/Worker公开证据|Worker AI|Worker运行|Worker.*证据|\{"websites":|\{"research_sites":/i);
    const human=(cut>=0?value.slice(0,cut):value).trim();
    const n=limit||250;
    add(parent,node("div","who",human.slice(0,n)+(human.length>n?"…":"")));
    if(cut>=0||value.length>n) {
      const details=node("details","employee-technical");
      add(details,node("summary","", "查看完整记录（含技术日志）"),
        node("pre","",value.slice(0,6000)+(value.length>6000?"…":"")));
      parent.append(details);
    }
  }
  async function get(path){
    const r=await fetch(path,{credentials:"same-origin",cache:"no-store"});
    if(r.status===401){location.assign("/_auth/login");throw Error("登录过期");}
    if(!r.ok)throw Error("HTTP "+r.status);
    return r.json();
  }
  async function mutate(path,method,payload){
    const response=await fetch(path,{method,credentials:"same-origin",
      headers:{"Content-Type":"application/json"},body:JSON.stringify(payload||{})});
    if(response.status===401){location.assign("/_auth/login");throw Error("登录过期");}
    const data=await response.json();
    if(!response.ok)throw Error(typeof data.detail==="string"?data.detail:("HTTP "+response.status));
    return data;
  }
  function employeeActionForm(title,fields,saveAction){
    const modal=node("div","modal"),dialog=node("div","modal-card");
    dialog.setAttribute("role","dialog");dialog.setAttribute("aria-modal","true");
    dialog.append(node("h3","",title));
    const inputs={};
    for(const f of fields){
      const label=node("label","full",f.label);
      const el=f.kind==="textarea"?node("textarea"):(f.kind==="select"?node("select"):node("input"));
      if(f.kind==="select"){
        const empty=node("option","",f.placeholder||"请选择");empty.value="";el.append(empty);
        for(const option of (f.options||[])){const choice=node("option","",option);choice.value=option;el.append(choice);}
      }else if(f.kind!=="textarea")el.type=f.kind||"text";
      if(f.value!==undefined&&f.value!==null)el.value=String(f.value);
      el.placeholder=f.placeholder||"";
      el.required=!!f.required;
      if(f.kind==="textarea")el.rows=4;
      inputs[f.key]=el;label.append(el);dialog.append(label);
    }
    const notice=node("div","hint","仅修改本人归属客户。不会自动发送邮件或 WhatsApp。");
    const controls=node("div","modal-actions");
    const close=node("button","ghost","取消");close.type="button";
    const save=node("button","primary","保存");save.type="button";
    close.addEventListener("click",()=>modal.remove());
    save.addEventListener("click",async()=>{
      const value=Object.fromEntries(Object.entries(inputs).map(([k,el])=>[k,el.value.trim()]));
      for(const f of fields)if(f.required&&!value[f.key]){
        notice.textContent="请填写："+f.label;return;
      }
      save.disabled=true;
      try{await saveAction(value);modal.remove();}
      catch(err){notice.textContent="操作失败："+err.message;save.disabled=false;}
    });
    add(controls,close,save);add(dialog,notice,controls);modal.append(dialog);
    modal.addEventListener("click",e=>{if(e.target===modal)modal.remove();});
    document.body.append(modal);
    const first=Object.values(inputs)[0];if(first)first.focus();
  }
  // M6-22: reuses the original CRM's "快速添加客户" intake endpoint.
  // The source form is in web/app.js::openCustomerForm; no handler runs
  // until server-side opt-in explicitly confirms an authenticated user.
  let employeeCanCreateCustomer=false;
  async function initCustomerIntake(){
    const button=$("#btnNewCustomer");
    if(!button)return;
    try{
      const capabilities=await get(root+"/intake/capabilities");
      employeeCanCreateCustomer=capabilities.create_customer===true;
      if(employeeCanCreateCustomer){
        button.hidden=false;button.disabled=false;
        button.addEventListener("click",openQuickCustomerForm);
      }else{
        button.hidden=true;button.disabled=true;
        button.title="员工新增客户权限尚未启用，当前仅能查看";
      }
    }catch(err){
      employeeCanCreateCustomer=false;button.hidden=true;button.disabled=true;
    }
  }
  async function initMyMailbox(panel){
    const base="/api/my/employee-mailbox";
    const box=node("section","employee-home-panel");
    box.append(node("h3","","我的邮箱密码与连接"));
    const status=node("p","faint","正在核验本人邮箱归属…");
    const input=node("input");input.type="password";input.autocomplete="new-password";
    input.maxLength=1024;input.placeholder="请输入自己的邮箱登录密码";
    const form=node("form");form.autocomplete="off";
    const save=node("button","primary","保存邮箱密码");save.type="submit";
    const verify=node("button","ghost","验证 IMAP/SMTP（不发信）");verify.type="button";
    const disconnect=node("button","ghost","解除本人邮箱连接");disconnect.type="button";
    const row=node("div","row-flex");row.append(save,verify,disconnect);
    form.append(input,row);
    box.append(status,form);
    panel.append(box);
    let state=null;
    const getState=async()=>{
      const response=await fetch(base,{credentials:"same-origin",cache:"no-store"});
      if(!response.ok)throw Error("请从统一安全登录入口访问");
      const data=await response.json();
      if(!data.ok)throw Error("账号不可用");
      return data;
    };
    const refresh=async()=>{
      try{
        state=await getState();
        const a=state.account;
        status.textContent=!a?"尚未给当前员工分配独立邮箱":
          a.connection==="managed_by_existing_4192"?
            a.email+" · 原有 4192 邮件服务不在此修改":
          a.email+" · "+(a.credential==="present"?"凭据已保存，尚需认证":
            a.credential==="missing"?"尚未保存独立凭据":"连接或凭据状态未就绪");
        save.disabled=!a?.can_manage||!state.can_configure;
        verify.disabled=!a?.can_manage||a.credential!=="present"||!state.can_verify_connection;
        disconnect.disabled=!a?.can_manage||a.credential!=="present"||!state.can_configure;
        input.disabled=save.disabled;
        save.textContent=a?.credential==="present"?"更新本人邮箱密码":"保存本人邮箱密码";
      }catch(err){
        status.textContent="邮箱设置暂不可用："+err.message;
        save.disabled=true;verify.disabled=true;disconnect.disabled=true;input.disabled=true;
      }
    };
    const perform=async(action,payload)=>{
      const fresh=await getState();
      const response=await fetch(base+"/"+action,{
        method:"POST",credentials:"same-origin",cache:"no-store",
        headers:{"Content-Type":"application/json","X-Mailbox-Admin-Csrf":fresh.csrf},
        body:JSON.stringify(payload)});
      const data=await response.json().catch(()=>({}));
      if(!response.ok||!data.ok)throw Error("操作失败，请检查账号状态并重试");
      return data;
    };
    form.addEventListener("submit",async event=>{
      event.preventDefault();
      let password=input.value;input.value="";
      if(!password||!state?.account)return;
      if(!window.confirm("确认仅为自己的邮箱保存凭据？这不会开启发信。"))return;
      save.disabled=true;
      try{
        await perform("credential",{password,mode:state.account.credential==="present"?"replace":"create"});
        await refresh();
        status.textContent="凭据保存成功。建议继续验证连接；发信仍未开放。";
      }catch(err){status.textContent=err.message;}
      finally{password="";input.value="";}
    });
    verify.addEventListener("click",async()=>{
      if(!window.confirm("只验证本人邮箱 IMAP/SMTP 登录，不读取或发送邮件。继续吗？"))return;
      verify.disabled=true;
      try{
        const data=await perform("authenticate",{confirm:"auth_only"});
        await refresh();
        status.textContent=data.imap_authenticated&&data.smtp_authenticated?
          "IMAP/SMTP 认证成功；独立发信仍未授权。":
          "邮箱认证失败，请核实密码或邮件服务器设置。";
      }catch(err){await refresh();status.textContent=err.message;}
    });
    disconnect.addEventListener("click",async()=>{
      if(!window.confirm("确认移除自己的独立邮箱凭据吗？客户资料和邮件记录不受影响。"))return;
      disconnect.disabled=true;
      try{await perform("disconnect",{confirm:"disconnect"});await refresh();}
      catch(err){status.textContent=err.message;await refresh();}
    });
    await refresh();
  }
  function initMyLoginPassword(){
    const home=$("#view-home .customer-detail-v2");
    if(!home||$("#myLoginPasswordPanel"))return;
    const panel=node("section","employee-home-panel");
    panel.id="myLoginPasswordPanel";
    panel.append(node("h2","","修改 CRM 登录密码"));
    const form=node("form");
    const old=node("input");old.type="password";old.autocomplete="current-password";
    old.placeholder="当前 CRM 登录密码";old.required=true;
    const fresh=node("input");fresh.type="password";fresh.autocomplete="new-password";
    fresh.minLength=8;fresh.maxLength=128;fresh.required=true;
    fresh.placeholder="新 CRM 登录密码（至少8位）";
    const again=node("input");again.type="password";again.autocomplete="new-password";
    again.minLength=8;again.maxLength=128;again.required=true;
    again.placeholder="再次输入新密码";
    const button=node("button","primary","修改登录密码");button.type="submit";
    const notice=node("p","faint","只修改 CRM 登录密码，不影响个人邮箱 IMAP/SMTP 密码。");
    notice.setAttribute("role","status");
    const inputs=[old,fresh,again];
    for(const el of inputs){el.style.display="block";el.style.marginBottom="8px";el.style.width="100%";}
    form.append(...inputs,button,notice);panel.append(form);home.append(panel);
    form.addEventListener("submit",async ev=>{
      ev.preventDefault();
      if(fresh.value!==again.value){notice.textContent="两次新密码不一致";return;}
      if(!window.confirm("确认修改 CRM 登录密码？修改后需要重新登录。"))return;
      const values={old_password:old.value,new_password:fresh.value};
      for(const el of inputs)el.value="";
      button.disabled=true;
      try{
        const tokenResponse=await fetch("/api/login-password/token",{credentials:"same-origin",cache:"no-store"});
        if(!tokenResponse.ok)throw Error("请先重新登录");
        const token=await tokenResponse.json();
        const response=await fetch("/api/login-password/change",{
          method:"POST",credentials:"same-origin",cache:"no-store",
          headers:{"Content-Type":"application/json","X-Crm-Login-Csrf":token.csrf},
          body:JSON.stringify(values)});
        const result=await response.json().catch(()=>({}));
        if(!response.ok||!result.ok)throw Error(result.detail||"密码修改失败");
        notice.textContent="修改成功，正在返回登录页…";
        location.assign("/_auth/login");
      }catch(err){notice.textContent=err.message;button.disabled=false;}
    });
  }
  async function initChannelSettings(){
    const host=$("#view-home .customer-detail-v2");
    if(!host||$("#employeeChannelSetup"))return;
    const base="/api/employee-workspace/channels";
    const panel=node("section","employee-home-panel");
    panel.id="employeeChannelSetup";
    panel.append(node("h2","","邮箱与 WhatsApp"));
    const aiReadiness=node("section","employee-home-panel");
    aiReadiness.id="employeeAiDraftReadiness";
    aiReadiness.append(node("h3","","我的 AI 开发信"));
    const aiBody=node("div","faint","正在检查本人的草稿准备情况…");
    aiBody.setAttribute("role","status");
    aiReadiness.append(aiBody);
    panel.append(aiReadiness);
    const status=node("p","faint","正在检查个人通道配置…");
    panel.append(status);
    const connection=node("p","faint","邮箱连接：正在诊断…");
    const checkMail=node("button","ghost","检查邮箱连接");
    checkMail.type="button";
    panel.append(connection,checkMail);
    const bridgeBox=node("div","row-flex");
    const bridgePort=node("select");
    bridgePort.setAttribute("aria-label","本人独立收件服务端口");
    for(let port=4200;port<=4215;port++){
      const choice=node("option","",String(port));
      choice.value=String(port);bridgePort.append(choice);
    }
    const bridgeConnect=node("button","ghost","验证并连接独立邮箱");
    bridgeConnect.type="button";
    const bridgeDisconnect=node("button","ghost","断开独立收件服务");
    bridgeDisconnect.type="button";
    const bridgeReconnect=node("button","ghost","授权恢复独立收件");
    bridgeReconnect.type="button";
    bridgeBox.append(bridgePort,bridgeConnect,bridgeDisconnect,bridgeReconnect);
    panel.append(bridgeBox,node("p","faint",
      "连接前需在本机部署属于本人邮箱的独立只读服务。CRM 不保存邮箱密码，也不会自动开启发信。"));
    const inboxButton=node("button","ghost","查看近期收件");
    inboxButton.type="button";
    const inboxResults=node("div","employee-email-inbox-preview");
    inboxResults.setAttribute("aria-live","polite");
    panel.append(inboxButton,inboxResults);
    const label=node("label","full","邮件签名");
    const sign=node("textarea");sign.rows=5;
    sign.id="employeeEmailSignature";
    sign.setAttribute("aria-label","邮件签名");
    sign.readOnly=false;sign.disabled=false;
    sign.placeholder="输入邮件签名";
    label.append(sign);panel.append(label);
    const signSave=node("button","primary","保存签名");
    signSave.type="button";panel.append(signSave);
    const signNotice=node("p","faint","可直接修改文本并保存。");
    panel.append(signNotice);
    async function refreshAiReadiness(){
      try{
        const data=await get("/api/employee-workspace/ai-draft-readiness");
        aiBody.replaceChildren();
        aiBody.append(node("p","",data.ai_draft_prerequisites_ready?
          "AI 草稿技术准备已完成；仍需有本人客户和合格任务。":
          "AI 草稿尚未准备完成，请处理以下事项："));
        const onboarding=data.onboarding||{};
        if(onboarding.scope==="authenticated_employee_only"){
          const statusText="接入状态：客户业务可用 · AI 草稿技术"+
            (onboarding.ai_draft_technical_ready?"就绪":"待配置")+" · 独立收件"+
            (onboarding.inbound_readonly_connected?"已连接":"未连接")+" · WhatsApp "+
            (onboarding.whatsapp_identity_connected?"已连接":"未配对")+" · Agent API "+
            (onboarding.direct_api_token_configured?"已配置":"未配置");
          aiBody.append(node("p","faint",statusText));
          const owners=onboarding.ownership||{};
          aiBody.append(node("p","faint","客户归属共 "+Number(owners.total||0)+
            " 家；可进入开发池 "+Number(owners.development_eligible||0)+
            " 家；未进入开发池 "+Number(owners.held_outside_development||0)+
            " 家（其中待背调 "+Number(owners.pending_background_check||0)+" 家）。"));
        }
        for(const item of data.steps||[]){
          const line=node("p","faint",(item.done?"✓ ":"○ ")+item.label+"："+item.detail);
          line.style.marginBottom="6px";
          aiBody.append(line);
        }
        const counts=data.my_outbox||{};
        aiBody.append(node("p","","本人待审核 "+Number(counts.awaiting_approval||0)+
          " 封 · 负责人客户 "+Number(data.customers_assigned||0)+
          " 家 · 可能到期任务 "+Number(data.potential_due_ai_tasks||0)+" 项"));
        aiBody.append(node("p","faint","邮件由 CRM Worker 自主生成；审批及实际发信目前尚未开放。候选任务并不等于已通过客户和收件人核验。"));
        const needsSignature=(data.steps||[]).some(x=>x.code==="signature"&&!x.done);
        const action=node("button","ghost",needsSignature?"去设置邮件签名":
          Number(counts.awaiting_approval||0)>0?"查看本人待审核":
          Number(data.customers_assigned||0)===0?"查看客户与新增入口":"查看本人任务");
        action.type="button";
        action.addEventListener("click",()=>{
          if(needsSignature){sign.focus();sign.scrollIntoView({block:"center"});}
          else {
            location.hash=Number(counts.awaiting_approval||0)>0?"#approvals":
              Number(data.customers_assigned||0)===0?"#customers":"#today";
          }
        });
        aiBody.append(action);
      }catch(error){
        aiBody.replaceChildren(node("p","faint","暂时无法读取本人开发信准备状态："+error.message));
      }
    }
    const waBox=node("div","row-flex");
    const waNumber=node("input");waNumber.type="tel";
    waNumber.placeholder="WhatsApp 号码（含国家代码）";
    waNumber.setAttribute("aria-label","WhatsApp 号码");
    const waStage=node("button","ghost","登记 WhatsApp 号码");waStage.type="button";
    waBox.append(waNumber,waStage);panel.append(waBox);
    const waConnection=node("p","faint","WhatsApp：尚未检查独立连接状态");
    const waCheck=node("button","ghost","检查本人 WhatsApp 连接");
    waCheck.type="button";
    panel.append(waConnection,waCheck);
    // Employee owns mailbox secrets; no Terminal command or administrator password form.
    panel.append(node("p","faint","邮箱与 WhatsApp 实际收发需完成对应通信服务连接。"));
    host.append(panel);
    await initMyMailbox(panel);
    let signatureDirty=false;
    sign.addEventListener("input",()=>{
      signatureDirty=true;
      signNotice.textContent="有未保存的修改";
    });
    const defaultSignature=user=>"Best regards,\n"+
      (user?.display_name||user?.username?.split("@")[0]||"")+"\n"+
      "Qingdao Lanjing Chemical Co., Ltd.\nhttps://lanjingchemical.com";
    async function checkConnection(){
      checkMail.disabled=true;
      try{
        const result=await get(base+"/email/connection");
        connection.textContent=result.state==="connected"?
          "邮件连接：已开通，可以使用当前账号的邮箱":
          result.state==="connected_awaiting_outbound_authorization"?
          "邮件连接：独立邮箱服务已连接，正在等待发信权限验收":
          result.state==="independent_sender_identity_mismatch"?
          "邮件连接：发送身份不匹配，已阻止使用":"邮件连接：尚未连接独立邮箱服务（4193）";
      }catch(err){connection.textContent="邮件连接诊断失败："+err.message;}
      finally{checkMail.disabled=false;}
    }
    checkMail.addEventListener("click",checkConnection);
    bridgeConnect.addEventListener("click",async()=>{
      bridgeConnect.disabled=true;
      try{
        await mutate(base+"/email/connect","POST",{port:Number(bridgePort.value)});
        await Promise.all([refresh(),checkConnection(),refreshAiReadiness()]);
      }catch(err){connection.textContent="连接失败："+err.message;}
      finally{bridgeConnect.disabled=false;}
    });
    bridgeDisconnect.addEventListener("click",async()=>{
      if(!window.confirm("断开本人收件服务？不会删除既有邮件历史。"))return;
      bridgeDisconnect.disabled=true;
      try{
        await mutate(base+"/email/disconnect","POST",{});
        await Promise.all([refresh(),checkConnection(),refreshAiReadiness()]);
      }catch(err){connection.textContent="断开失败："+err.message;}
      finally{bridgeDisconnect.disabled=false;}
    });
    bridgeReconnect.addEventListener("click",async()=>{
      bridgeReconnect.disabled=true;
      try{
        await mutate(base+"/email/reconnect-request","POST",{});
        connection.textContent="已授权重新核验收件服务。请先确认本人独立服务正常，再点击验证并连接。仍禁止发信。";
      }catch(err){connection.textContent="重新授权失败："+err.message;}
      finally{bridgeReconnect.disabled=false;}
    });
    inboxButton.addEventListener("click",async()=>{
      inboxButton.disabled=true;
      inboxResults.replaceChildren(node("p","faint","正在读取近期邮件标题…"));
      try{
        const result=await get(base+"/email/inbox-preview?limit=10");
        inboxResults.replaceChildren();
        if(!result.items.length)inboxResults.append(node("p","faint","暂未检索到邮件。"));
        for(const message of result.items){
          const item=node("div","employee-inbox-item");
          item.append(node("strong","",message.subject||"(无主题)"));
          item.append(node("div","faint",(message.from_addr||message.from||"未知发件人")+
            (message.date?" · "+message.date:"")));
          inboxResults.append(item);
        }
      }catch(err){inboxResults.replaceChildren(node("p","faint","读取失败："+err.message));}
      finally{inboxButton.disabled=false;}
    });
    async function refresh(){
      try{
        const [data,me]=await Promise.all([get(base),get("/api/session/me")]);
        status.textContent="邮箱："+data.email.address+
          (data.email.can_send?"（收发已配置）":"（邮件收发尚未连接）")+
          "；WhatsApp："+(data.whatsapp.registered?data.whatsapp.phone+
          "（待桥接核验）":"尚未登记号码");
        // A placeholder only *looks* like editable signature text. Use an
        // actual textarea value, and never overwrite unsaved typing on refresh.
        if(!signatureDirty){
          sign.value=data.email.signature_text||defaultSignature(me.user);
        }
        waStage.disabled=!!data.whatsapp.registered;
        if(data.whatsapp.phone)waNumber.value=data.whatsapp.phone;
      }catch(err){status.textContent="通道配置读取失败："+err.message;}
    }
    async function doAction(button,path,data){
      button.disabled=true;
      try{await mutate(path,"POST",data);await refresh();}
      catch(err){status.textContent="保存失败："+err.message;button.disabled=false;}
    }
    signSave.addEventListener("click",async()=>{
      const content=sign.value.trim();
      if(!content){signNotice.textContent="签名不能为空";sign.focus();return;}
      signSave.disabled=true;
      try{
        await mutate(base+"/email/signature","POST",{
          signature_text:content,show_logo:true});
        if(sign.value.trim()===content)signatureDirty=false;
        await refresh();
        signNotice.textContent="签名已保存";
        await refreshAiReadiness();
      }catch(err){signNotice.textContent="保存失败："+err.message;}
      finally{signSave.disabled=false;}
    });
    waStage.addEventListener("click",()=>{
      const phone=waNumber.value.trim();
      if(!phone){status.textContent="请填写 WhatsApp 号码";return;}
      if(!window.confirm("确认登记当前账号的 WhatsApp 号码？这一步不会发送消息。"))return;
      doAction(waStage,base+"/whatsapp/stage",{phone});
    });
    async function checkWaConnection(){
      waCheck.disabled=true;
      try{
        const result=await get(base+"/whatsapp/connection");
        waConnection.textContent=!result.registered?"WhatsApp：未登记本人号码":
          result.identity_verified?"WhatsApp：本人号码与独立服务身份匹配，仍未开放外发":
          "WhatsApp：已登记 "+result.phone+"，独立服务尚待连接或核验";
      }catch(err){waConnection.textContent="WhatsApp 检查失败："+err.message;}
      finally{waCheck.disabled=false;}
    }
    waCheck.addEventListener("click",checkWaConnection);
    await Promise.all([refresh(),checkConnection(),checkWaConnection(),refreshAiReadiness()]);
  }
  function openQuickCustomerForm(){
    if(!employeeCanCreateCustomer)return;
    const modal=node("div","modal");modal.id="employeeIntakeModal";
    const dialog=node("div","modal-card");
    dialog.setAttribute("role","dialog");
    dialog.setAttribute("aria-modal","true");
    dialog.setAttribute("aria-label","快速添加客户");
    add(dialog,node("h3","","快速添加客户"),
      node("p","hint","与原版 CRM 相同：自动检查同名/域名重复。新建客户先禁发待核验，不会自动发送开发信。"));
    const values={};
    for(const [key,title,placeholder] of [
      ["website","公司官网 / 网址","https://www.example.com"],
      ["company_name","公司名称（有真实名称时填写）","真实公司全名"],
      ["country","国家","选填"],
      ["notes","备注 / 客户需求","来源、产品和客户需求"]
    ]){
      const wrapper=node("label","full",title);
      const field=key==="notes"?node("textarea"):node("input");
      if(key!=="notes")field.type="text";
      field.placeholder=placeholder;field.id="employeeIntake_"+key;
      if(key==="notes")field.rows=3;
      values[key]=field;
      wrapper.append(field);dialog.append(wrapper);
    }
    const preview=node("div","hint","输入公司名称或官网后检查重复。不抓取网站，不推断未经核实的名称。");
    dialog.append(preview);
    async function checkPreview(){
      const website=values.website.value.trim();
      const name=values.company_name.value.trim();
      if(!website&&!name)return;
      try{
        const data=await get(root+"/intake/preview?"+new URLSearchParams({website,name}));
        preview.textContent=data.existing_customer_id
          ?"已存在客户 "+data.existing_customer_id+"，提交时不会重复创建或改变负责人。"
          :data.domain?"已识别官网 "+data.domain+"。公司名称仍需核实。"
          :"仅名称已填写，提交后新客户将处于待核验禁发状态。";
      }catch(e){preview.textContent="预检查失败："+e.message;}
    }
    values.website.addEventListener("blur",checkPreview);
    values.company_name.addEventListener("blur",checkPreview);
    function close(){modal.remove();}
    const actions=node("div","modal-actions");
    const cancel=node("button","ghost","取消");cancel.type="button";
    cancel.addEventListener("click",close);
    const save=node("button","primary","添加到 CRM");save.type="button";
    save.addEventListener("click",async()=>{
      const payload=Object.fromEntries(Object.entries(values).map(([key,el])=>
        [key,el.value.trim()||null]));
      if(!payload.company_name&&!payload.website){
        preview.textContent="必须输入公司名称或官网";return;
      }
      save.disabled=true;
      try{
        const response=await fetch("/api/intake/quick",{
          method:"POST",credentials:"same-origin",
          headers:{"content-type":"application/json"},
          body:JSON.stringify(payload)
        });
        const data=await response.json();
        if(!response.ok)throw Error(data.detail||("HTTP "+response.status));
        close();
        await Promise.all([loadAll(),loadHome()]);
        if(data.customer_id)openCustomer(data.customer_id);
        else {
          location.hash="#tools";
          showTool("customer-intake");
        }
        const detail=$("#detail");
        if(detail&&data.customer_id)detail.prepend(
          node("div","alert ok",data.status==="existing"
            ?"已命中原客户，归属保持不变。"
            :"客户已建档并归当前员工管理，初始禁发待核验。"));
      }catch(e){
        preview.textContent="新增未完成："+e.message;save.disabled=false;
      }
    });
    add(actions,cancel,save);dialog.append(actions);modal.append(dialog);
    modal.addEventListener("click",e=>{if(e.target===modal)close();});
    document.body.append(modal);
    values.website.focus();
  }

  let employeeUid=null;
  async function renderIntakeActions(area,records){
    if(!employeeCanCreateCustomer)return;
    const section=node("div","card");
    const button=node("button","primary","＋ 快速添加客户");
    button.type="button";button.addEventListener("click",openQuickCustomerForm);
    add(section,node("h3","","我的客户接入与人工审核"),button);
    const myRows=records.filter(r=>
      r.owner_user_id===employeeUid &&
      (r.status==="pending"||r.status==="possible_duplicate"));
    if(!myRows.length){
      section.append(node("p","faint","这一页没有本人待审核的客户接入申请。"));
    }
    for(const record of myRows){
      const row=node("div","crow");
      add(row,node("b","",record.name||record.domain||"未命名公司"),
        node("span","faint","状态："+record.status));
      async function decide(action){
        let payload={};
        if(action==="approve"){
          const name=window.prompt("请确认客户真实公司全名（未经核实不能凭网站标题推断）：",
            record.name||"");
          if(name===null)return;
          if(!name.trim()){window.alert("请填写真实公司名称");return;}
          payload.company_name=name.trim();
        }else{
          const reason=window.prompt("请填写拒绝原因：","");
          if(reason===null)return;
          if(!reason.trim()){window.alert("请填写拒绝原因");return;}
          payload.reason=reason.trim();
        }
        if(!window.confirm(action==="approve"
          ?"确认核验通过并建档？新客户将保持禁发状态。"
          :"确定拒绝这条客户接入申请？"))return;
        approve.disabled=reject.disabled=true;
        try{
          const response=await fetch("/api/intake/submissions/"+
            encodeURIComponent(record.id)+"/"+action,{
              method:"POST",credentials:"same-origin",
              headers:{"content-type":"application/json"},body:JSON.stringify(payload)
            });
          const data=await response.json();
          if(!response.ok)throw Error(data.detail||("HTTP "+response.status));
          await Promise.all([showTool("customer-intake"),loadAll(),loadHome()]);
          if(data.customer_id)openCustomer(data.customer_id);
        }catch(err){
          const alertBox=node("div","alert bad","审核未完成："+err.message);
          row.after(alertBox);approve.disabled=reject.disabled=false;
        }
      }
      const approve=node("button","ghost","核验并加入");
      approve.type="button";approve.addEventListener("click",()=>decide("approve"));
      const reject=node("button","ghost","拒绝");
      reject.type="button";reject.addEventListener("click",()=>decide("reject"));
      add(row,approve,reject);section.append(row);
    }
    area.prepend(section);
  }

  const toolNames={
    "dossier":"资料台账","quotes":"报价台账","gaps":"字段补全",
    "dups":"重复合并","country-admission":"国家准入","products":"产品库",
    "imports":"导入审计","customer-intake":"客户接入",
    "email-address-check":"邮箱地址检查","bounces":"退信同步",
    "replies":"客户回复","ai-replies":"AI回复分析","ai-provider":"AI Provider",
    "email-signature":"邮件签名","followups":"半自动跟进",
    "p1-history":"P1 风险历史","backups":"备份"
  };
  const personalMailTools=new Set([
    "bounces","replies","ai-replies","email-signature","followups","p1-history"
  ]);
  const columnsZh={
    id:"编号",name:"名称",customer_id:"客户编号",country:"国家",
    domain:"官网",status:"状态",priority:"优先级",code:"产品型号",
    owner_user_id:"负责人编号",excluded:"开发排除",product_name:"产品名称",
    product_code:"牌号",cas:"CAS",category:"品类",applications:"应用",
    price:"价格",currency:"货币",qty:"数量",incoterm:"贸易条款",
    source:"来源",source_file:"来源文件",recipient:"收件邮箱",
    bounced_at:"退信日期",status_code:"状态码",diagnostic:"退信原因",
    summary:"摘要",subject:"主题",created_at:"创建时间",updated_at:"更新日期",
    created_at:"创建时间",imported_at:"导入时间",rows_created:"新增行",
    model:"模型",task_name:"任务",provider_mode:"服务商模式"
  };
  let selectedTool="dossier",toolSerial=0;
  async function showTool(tool,offset=0){
    if(!(tool in toolNames))return;
    selectedTool=tool;
    document.querySelectorAll('#subtabs [data-tool]').forEach(button=>
      button.classList.toggle("active",button.dataset.tool===tool));
    const area=$("#toolsBody");
    if(!area)return;
    area.replaceChildren(node("div","empty","正在读取 "+toolNames[tool]+"…"));
    const seq=++toolSerial;
    try{
      if(tool==="email-address-check"){
        const card=node("div","card");
        card.append(node("h3","","邮箱地址基础检查"),
          node("p","faint","核对域名 MX 和 CRM 全账号共享的已记录退信原因。MX 正常不代表该邮箱账号真实存在；不会发信。"));
        const form=node("form");
        const email=node("input");email.type="email";email.required=true;
        email.maxLength=254;email.placeholder="请输入完整收件邮箱地址";
        email.setAttribute("aria-label","需要检查的邮箱");
        const submit=node("button","primary","开始检查");submit.type="submit";
        const output=node("div","faint","输入一个完整邮箱地址开始。");
        output.setAttribute("role","status");
        form.append(email,submit);card.append(form,output);area.replaceChildren(card);
        form.addEventListener("submit",async event=>{
          event.preventDefault();
          submit.disabled=true;
          output.replaceChildren(node("p","faint","正在核验地址…"));
          try{
            const response=await fetch("/api/tools/email-address-check",{
              method:"POST",credentials:"same-origin",
              headers:{"Content-Type":"application/json"},
              body:JSON.stringify({email:email.value.trim()})});
            const body=await response.json().catch(()=>({}));
            if(!response.ok||!body.ok)throw Error(body.detail||"检查失败");
            if(seq!==toolSerial||tool!==selectedTool)return;
            const report=body.report||{};
            output.replaceChildren(
              node("p","",String(report.label||"检查结束")),
              node("p","faint",String(report.reason||"暂无进一步证据")),
              node("p","faint","MX："+String(report.mx_status||"未知")+
                " · 已记录收件人不存在："+Number(report.recipient_not_found_count||0)+
                " · 历史投递失败："+Number(report.known_permanent_bounces||0)));
            for(const record of (report.bounce_reasons||[]).slice(0,8)){
              output.append(node("p","faint",
                String(record.label||"其他投递问题")+" · "+
                String(record.dsn_status||record.smtp_reply_code||"未知码")+" · "+
                String(record.occurred_at||"日期未知")));
            }
          }catch(err){output.replaceChildren(node("p","alert bad",err.message));}
          finally{submit.disabled=false;}
        });
        return;
      }
      const data=await get(root+"/tools/"+encodeURIComponent(tool)+"?limit=50&offset="+offset);
      if(seq!==toolSerial||tool!==selectedTool)return;
      const card=node("div","card");
      add(card,node("h3","",toolNames[tool]+(personalMailTools.has(tool)?" · 当前账号":" · 公司记录")),
        node("p","faint",data.description),
        pill(personalMailTools.has(tool)?"仅本人邮箱 · 独立隔离":"公司共享 · 只读","st"),
        node("span","faint"," 共 "+data.total+" 条"));
      area.replaceChildren(card);
      if(data.access==="admin_only"||
         data.access==="independent_employee_mailbox_not_enabled"||
         data.access==="verified_employee_identity_required"){
        area.append(node("div","alert warn",
          "原版功能入口已保留；独立员工账号尚不具备执行该项操作的权限。"));
      }
      const records=data.items||[];
      if(records.length){
        const table=node("table","tbl"),tr=node("tr");
        for(const col of data.columns)tr.append(node("th","",columnsZh[col]||col));
        const head=node("thead");head.append(tr);
        const body=node("tbody");
        for(const record of records){
          const row=node("tr");
          for(const col of data.columns){
            const v=col==="excluded"?(record[col]?"已排除":"正常"):record[col];
            row.append(node("td","",String(v??"—").slice(0,320)));
          }
          body.append(row);
        }
        add(table,head,body);area.append(table);
      }else{
        area.append(node("div","empty",data.access==="admin_only"?
          "此操作仅对具备相应授权的管理员开放":
          data.access==="independent_employee_mailbox_not_enabled"?
          "没有已绑定的本人邮箱签名记录":
          data.access==="verified_employee_identity_required"?
          "请登录自己的账号后查看个人邮箱记录":
          personalMailTools.has(tool)?"当前账号没有这类邮件记录":"暂无符合条件的已保存记录"));
      }
      if(data.total>50){
        const bar=node("div","row-flex");
        const prev=node("button","ghost","上一页");prev.disabled=offset===0;
        prev.addEventListener("click",()=>showTool(tool,Math.max(0,offset-50)));
        const next=node("button","ghost","下一页");next.disabled=offset+50>=data.total;
        next.addEventListener("click",()=>showTool(tool,offset+50));
        add(bar,node("span","faint",
          "第 "+(offset+1)+"–"+Math.min(offset+50,data.total)+" 条"),
          prev,next);area.append(bar);
      }
      if(tool==="customer-intake")await renderIntakeActions(area,records);
    }catch(e){
      if(seq===toolSerial)area.replaceChildren(
        node("div","alert bad",toolNames[tool]+" 加载失败："+e.message));
    }
  }

  const legacyViews=new Set([
    "today","approvals","customers","prospects","tools","notifications",
    "attention","wa-inbox","board","search","knowledge"
  ]);
  const pendingPermissions={
    prospects:{
      title:"潜客候选仍由公司获客引擎自动维护",
      message:"原版潜客模块及入口已保留。独立员工的候选分配、加入 CRM 审核和后台研究权限尚待接入，当前不会代替任何员工启动获客或人工背调。"
    },
    tools:{
      title:"工具模块的员工操作权限接入中",
      message:"原版工具入口已保留。导入、系统诊断和任何可能更新 CRM 的工具不能直接复用 Alex 的全局权限，验证完毕后逐项开放。"
    },
    notifications:{
      title:"消息模块的员工私有通知权限接入中",
      message:"原版消息入口已保留。个人推送和待处理消息需要按员工单独签名、收件来源和任务归属隔离；不会将 Alex 的个人通知误显示为 Iris 的通知。"
    },
    "wa-inbox":{
      title:"WA 消息仍需连接本人 WhatsApp 身份",
      message:"原版 WhatsApp 消息入口已保留。独立员工必须绑定自己的 WhatsApp 通道后才能显示或回复，不会读取或使用 Alex 的 WA 个人会话。"
    },
    knowledge:{
      title:"洛可历史知识将保留为公司只读参考",
      message:"原版历史知识入口已保留。旧洛可数据库与澜晶当前业务数据是独立来源，待专用、可审计的只读知识接口完成后接入；不能用当前 CRM 数据伪装历史检索结果。"
    }
  };
  function moduleHeading(body,title,description){
    body.replaceChildren();
    const panel=node("div","employee-module-notice");
    add(panel,node("h2","",title),node("p","",description));
    body.append(panel);
    return body;
  }
  function moduleTable(body,columns,records) {
    const tableEl=node("table","employee-module-table");
    const header=node("tr");
    for(const [name] of columns)header.append(node("th","",name));
    const thead=add(node("thead"),header),tbody=node("tbody");
    for(const rec of records) {
      const tr=node("tr");
      for(const [,key] of columns)tr.append(node("td","",rec[key]??"—"));
      tbody.append(tr);
    }
    add(tableEl,thead,tbody);body.append(tableEl);
    return tableEl;
  }
  async function fetchAllModuleRows(kind) {
    const items=[];
    for(let offset=0;offset<=100000;offset+=100){
      const d=await get(root+"/"+kind+"?limit=100&offset="+offset);
      items.push(...(d.items||[]));
      if(items.length>=d.total||!d.items?.length)break;
    }
    return items;
  }
  async function renderOriginalModule(view) {
    const body=$("#employeeModule-"+view);
    if(!body)return;
    moduleHeading(body,"加载中","正在读取已授权的公司业务信息…");
    try {
      if(view==="approvals"||view==="attention"){
        const mails=await fetchAllModuleRows("outbox");
        const rows=mails.filter(m=>view==="approvals"
          ? m.status==="awaiting_approval"||m.approval_status==="pending"
          : ["delivery_unconfirmed","failed","bounced"].includes(m.status));
        const title=view==="approvals"?"待审批邮件（只读）":"邮件投递异常（只读）";
        const description=view==="approvals"
          ?"仅查看当前邮箱的待审批邮件；不显示其他员工的邮件。此入口暂不执行审批和发送。"
          :"仅显示当前邮箱的投递失败/未确认状态，其他员工的邮件严格隔离。";
        moduleHeading(body,title,description);
        if(!rows.length){body.append(node("p","employee-module-muted","当前没有匹配记录。"));return;}
        moduleTable(body,[["客户","customer_name"],["邮件主题","subject"],
          ["邮件状态","status"],["审批状态","approval_status"],
          ["计划时间","send_at_beijing"]],rows);
      }else if(view==="board"){
        const data=await get(root+"/summary");
        const counts=data.counts||{};
        moduleHeading(body,"公司共享业务概览","来源为已授权的实时 CRM 只读统计；完整运营看板的动作和图表尚未逐项适配。");
        const stats=node("div","employee-home-stats");
        for(const [title,key] of [["全部客户","customers"],["本人负责","owned_customers"],
          ["开放任务","tasks"],["客户联系人","contacts"],
          ["报价记录","quotes"],["沟通记录","events"]]){
          const box=add(node("div","employee-home-stat"),
            node("span","",title),node("b","",counts[key]??"—"));
          stats.append(box);
        }
        body.append(stats);
      }else if(view==="search"){
        moduleHeading(body,"共享客户检索","在全部公司客户中查询客户编号、名称、域名、国家和负责人。点击结果可以打开原版客户详情。");
        if(!all.length)await loadAll();
        const input=node("input","employee-search-input");
        input.type="search";input.placeholder="搜索 CUS 编号、公司名称、域名、国家、负责人…";
        input.setAttribute("aria-label","搜索公司客户");
        const result=node("div","employee-search-results");
        const summary=node("p","employee-module-muted");
        const update=()=>{
          const text=input.value.trim().toLowerCase();
          const matches=(text?all.filter(x=>[x.id,x.name,x.domain,x.country,x.owner_name]
            .some(value=>String(value||"").toLowerCase().includes(text))):all);
          summary.textContent="匹配 "+matches.length+" 家公司（全部客户 "+all.length+" 家）";
          result.replaceChildren();
          for(const c of matches.slice(0,100)){
            const button=node("button","employee-search-hit");
            button.type="button";
            add(button,node("div","name",c.name),
              node("div","last",c.id+" · "+(c.country||"—")+" · 负责人："+(c.owner_name||"—")));
            button.addEventListener("click",()=>openCustomer(c.id));
            result.append(button);
          }
          if(matches.length>100)result.append(node("p","employee-module-muted","当前显示前100条，请输入更多关键词缩小范围。"));
        };
        input.addEventListener("input",update);
        add(body,input,summary,result);update();
      }else{
        const info=pendingPermissions[view];
        if(info)moduleHeading(body,info.title,info.message);
      }
    }catch(error){
      moduleHeading(body,"模块数据暂不可用","业务数据未成功读取："+error.message+"。不会自动改为全局接口或代入其他员工身份。");
    }
  }

  function showView(view) {
    const chosen=legacyViews.has(view)?view:"today";
    const visible=chosen==="today"?"home":chosen;
    for(const element of document.querySelectorAll("main.layout.view")){
      element.classList.toggle("active",element.id==="view-"+visible);
    }
    for(const tab of document.querySelectorAll('#tabs .tab[data-view]')){
      const active=tab.dataset.view===chosen;
      tab.classList.toggle("active",active);
      tab.setAttribute("aria-current",active?"page":"false");
    }
    if(chosen!=="customers"){
      ticket++; // No stale customer details on another module.
      document.body.classList.remove("show-detail");
    }
    if(chosen==="tools")showTool(selectedTool);
    else if(chosen!=="today"&&chosen!=="customers")renderOriginalModule(chosen);
  }
  function syncRoute(){
    const fragment=location.hash.slice(1);
    const deep=fragment.startsWith("customer=");
    const view=deep?"customers":fragment==="home"?"today":
      legacyViews.has(fragment)?fragment:"today";
    showView(view);
    if(deep){
      const id=new URLSearchParams(fragment).get("customer");
      if(id&&all.some(c=>c.id===id)){
        if(currentId!==id)openCustomer(id,false);
        else document.body.classList.add("show-detail");
      }
    }else if(view==="customers"){
      document.body.classList.remove("show-detail");
    }
  }
  async function loadHome(){
    const area=$("#employeeHomeStats");
    try{
      const summary=await get(root+"/summary");
      const counts=summary.counts||{};
      const cards=[
        ["公司客户",counts.customers],
        ["本人负责客户",counts.owned_customers],
        ["公司开放任务",counts.tasks],
        ["客户联系人",counts.contacts]
      ];
      area.replaceChildren();
      for(const [label,value] of cards){
        const card=node("div","employee-home-stat");
        add(card,node("span","",label),
          node("b","",Number.isFinite(Number(value))?Number(value):"—"));
        area.append(card);
      }
    }catch(e){
      area.replaceChildren(node("div","alert bad","首页数据加载失败："+e.message));
    }
  }
  async function hydrateSession(){
    try{
      const session=await get("/api/session/me");
      const user=session.user||{};
      const name=user.display_name||user.username||"员工";
      employeeUid=user.id||null;
      $("#employeeAccountName").replaceChildren(
        document.createTextNode(name+" "),
        node("span","employee-role","· "+(user.role||"sales"))
      );
      $("#employeeAccountEmail").textContent=user.username||"";
      $("#employeeHomeIdentity").textContent=name+" · "+(user.username||"");
    }catch(e){
      // The HTML already contains the signed server-side employee identity.
      // Never substitute the identity of a different account on failure.
    }
  }

  async function loadAll(){
    const items=[];
    for(let offset=0;offset<=100000;offset+=100){
      const d=await get(root+"/customers?limit=100&offset="+offset);
      items.push(...d.items);
      if(items.length>=d.total||!d.items.length)break;
    }
    all=items;renderList();
  }
  function filtered(){
    const q=$("#q").value.trim().toLowerCase(),
      priority=$("#priority").value,stage=$("#stage").value,
      excluded=$("#excluded").value,order=$("#order").value;
    const items=all.filter(c=>
      (!q||[c.id,c.name,c.domain,c.country,c.region,c.owner_name].some(v=>
        String(v||"").toLowerCase().includes(q))) &&
      (!priority||c.priority===priority) &&
      (!stage||String(c.status||"").includes(stage)) &&
      (excluded==="all"||Number(c.excluded||0)===Number(excluded)));
    items.sort((a,b)=>{
      if(order==="country")return String(a.country||"").localeCompare(String(b.country||""));
      if(order==="recent")return String(b.updated_at||"").localeCompare(String(a.updated_at||""));
      if(order==="priority")return String(a.priority||"Z").localeCompare(String(b.priority||"Z"))
        || String(a.name).localeCompare(String(b.name));
      return String(a.name).localeCompare(String(b.name));
    });
    return items;
  }
  function renderList(){
    const list=$("#list"),scroll=list.scrollTop;
    list.replaceChildren();
    const items=filtered();
    for(const c of items){
      const el=node("div","item"+(currentId===c.id?" active":""));
      el.tabIndex=0;el.setAttribute("role","button");
      el.dataset.id=c.id;
      const meta=node("div","meta");
      if(c.priority)meta.append(pill(c.priority,c.priority));
      meta.append(pill(c.status||"未设状态","st"));
      if(c.country)meta.append(node("span","",c.country));
      if(c.excluded)meta.append(isIntakePending(c)
        ? pill("官网核验中 · 暂禁发","warn")
        : pill("已排除开发","ex"));
      add(el,node("div","name",c.name),meta,
        node("div","last","负责人："+(c.owner_name||"未分配")+
          (c.domain?" · "+c.domain:"")));
      el.addEventListener("click",()=>openCustomer(c.id));
      el.addEventListener("keydown",e=>{
        if(e.key==="Enter"||e.key===" "){e.preventDefault();openCustomer(c.id);}
      });
      list.append(el);
    }
    if(!items.length)list.append(node("div","empty","无匹配客户"));
    $("#listFoot").textContent="共 "+all.length+" 家（筛选 "+items.length+"）· 共享查看";
    list.scrollTop=scroll;
  }
  function contacts(box,rows){
    if(!rows.length){box.append(node("div","faint","无联系人记录"));return;}
    for(const c of rows){
      const crow=node("div","crow");
      add(crow,node("b","",c.name||"（未具名）"));
      for(const value of [c.role,c.email,c.phone,c.whatsapp?"WA "+c.whatsapp:null,
          c.wechat?"微信 "+c.wechat:null]){
        if(value)crow.append(node("span","muted",value));
      }
      if(c.is_do_not_send)crow.append(pill("禁止发送","ex"));
      const card=add(node("div","contact"),crow);
      if(c.notes)note(card,c.notes,220);
      box.append(card);
    }
  }
  function tasks(box,rows){
    if(!rows.length){box.append(node("div","faint","无待办"));return;}
    for(const t of rows){
      const top=add(node("div","crow"),pill(t.status==="open"?"未完成":(t.status||"—"),
               t.status==="open"?"warn":"st"),
               node("b","",t.action||"待办任务"),
               node("span","faint","到期："+date(t.due_date)));
      const card=add(node("div","contact"),top);
      if(t.note)note(card,t.note,250);
      box.append(card);
    }
  }
  function table(box,labels,fields,records){
    if(!records.length){box.append(node("div","faint","暂无记录"));return;}
    const tab=node("table","tbl"),tr=node("tr");
    for(const name of labels)tr.append(node("th","",name));
    const head=add(node("thead"),tr),body=node("tbody");
    for(const row of records){
      const cells=node("tr");
      for(const f of fields)cells.append(node("td","",row[f]??"—"));
      body.append(cells);
    }
    add(tab,head,body);box.append(tab);
  }
  function timeline(box,records){
    if(!records.length){box.append(node("div","faint","暂无沟通历史"));return;}
    for(const e of records){
      const body=node("div","tl-body");
      body.append(node("div","title",(e.channel||"记录")+" · "+(e.direction==="in"?"客户来信":e.direction==="technical"?"技术访问（低可信）":"业务记录")));
      if(e.subject)body.append(node("div","text","主题："+e.subject));
      if(e.summary)note(body,e.summary,240);
      if(e.body&&e.body!==e.summary)note(body,e.body,400);
      const wrap=node("div","tl-item");
      add(wrap,node("div","tl-time",date(e.occurred_at_bj)),
          node("div","tl-dot "+(e.direction==="in"?"in":"out")),body);
      box.append(wrap);
    }
  }
  async function openCustomer(id,updateRoute=true){
    if(updateRoute && location.hash!=="#customer="+encodeURIComponent(id))
      history.pushState(null,"","#customer="+encodeURIComponent(id));
    showView("customers");
    const req=++ticket;currentId=id;
    renderList();document.body.classList.add("show-detail");
    const detail=$("#detail");
    detail.replaceChildren(node("div","empty","正在加载原版客户详情…"));
    try {
      const data=await get(root+"/customers/"+encodeURIComponent(id)+"/detail");
      if(req!==ticket)return;
      const c=data.customer,r=data.relations||{},contactsRows=r.contacts||[],
        taskRows=r.tasks||[],quoteRows=r.quotes||[],eventRows=r.events||[],mails=r.outbox||[],engagement=r.engagement||[];
      const outer=node("div","customer-detail-v2"),head=node("div","detail-head customer-detail-head");
      const bar=node("div","head-row customer-detail-titlebar");
      const back=node("button","ghost mobile-only","← 返回客户列表");
      back.type="button";
      back.addEventListener("click",()=>document.body.classList.remove("show-detail"));
      const refresh=node("button","ghost","↻ 刷新");
      refresh.type="button";refresh.addEventListener("click",()=>openCustomer(id));
      const owns=employeeCanCreateCustomer&&c.owner_user_id===employeeUid;
      const actions=add(node("div","actions customer-detail-actions"),
        pill(owns?"本人客户 · 可编辑":"全员共享 · 非本人只读"),refresh);
      if(owns){
        function actionButton(label,callback){
          const b=node("button","ghost",label);b.type="button";b.addEventListener("click",callback);
          actions.append(b);
        }
        const endpoint=root+"/customers/"+encodeURIComponent(id);
        const saved=async()=>{await Promise.all([loadAll(),loadHome()]);await openCustomer(id);};
        actionButton("编辑资料",()=>employeeActionForm("维护客户资料",[
          {key:"country",label:"国家",value:c.country},
          {key:"region",label:"地区",value:c.region},
          {key:"notes",label:"备注",kind:"textarea",value:c.notes}
        ],async values=>{await mutate(endpoint,"PATCH",values);await saved();}));
        if(c.status==="不再开发"){
          actionButton(c.stop_reason?"编辑停止开发记录":"补充停止开发记录",()=>employeeActionForm("停止开发记录",[
            {key:"stop_reason",label:"停止开发原因",kind:"select",options:STOP_DEVELOPMENT_REASONS,value:c.stop_reason,required:true},
            {key:"stop_note",label:"停止开发备注",kind:"textarea",value:c.stop_note,placeholder:"记录人工判断依据，例如官网主营业务、客户明确拒绝或重复客户编号。"}
          ],async values=>{await mutate(endpoint,"PATCH",values);await saved();}));
        }
        actionButton("添加联系人",()=>employeeActionForm("新增联系人",[
          {key:"name",label:"姓名",required:true},
          {key:"role",label:"职务"},{key:"email",label:"邮箱"},
          {key:"phone",label:"电话"}
        ],async values=>{await mutate(endpoint+"/contacts","POST",values);await saved();}));
        actionButton("登记报价",()=>employeeActionForm("报价台账（仅记录，不发送）",[
          {key:"product_name",label:"产品名称",required:true},
          {key:"product_code",label:"型号"},
          {key:"price",label:"单价",kind:"number",required:true},
          {key:"currency",label:"币种",value:"USD"},
          {key:"incoterm",label:"贸易条款（FOB/CIF等）"},
          {key:"qty",label:"数量"},{key:"note",label:"备注",kind:"textarea"}
        ],async values=>{values.price=Number(values.price);await mutate(endpoint+"/quotes","POST",values);await saved();}));
        actionButton("新增跟进",()=>employeeActionForm("创建人工跟进任务",[
          {key:"action",label:"下一步跟进动作",required:true},
          {key:"due_date",label:"计划日期",kind:"date",required:true},
          {key:"note",label:"备注",kind:"textarea"}
        ],async values=>{await mutate(endpoint+"/tasks","POST",values);await saved();}));
      }
      add(bar,node("h1","",c.name),actions);
      const meta=node("div","cmeta customer-detail-meta");
      add(meta,node("span","",c.id),pill("负责人："+(c.owner_name||"未分配")));
      for(const x of [c.country,c.status,c.customer_type,c.priority,c.domain]){
        if(x)meta.append(node("span","",x));
      }
      if(c.excluded)meta.append(isIntakePending(c)
        ? pill("新建客户待核验 · 非永久排除","warn")
        : pill("已排除开发","ex"));
      add(head,back,bar,meta);
      if(c.notes)note(head,c.notes,500);
      outer.append(head);
      const profile=node("details","sect profile");
      profile.open=true;
      profile.append(node("summary","","客户资料 · 展开/收起"));
      const info=node("div","who");
      for(const [k,v] of [["名称",c.name],["国家",c.country],["地区",c.region],
          ["官网",c.domain],["类型",c.customer_type],["客户集团",c.group_name],
          ["关系状态",c.relationship_state],
          [isIntakePending(c)?"技术暂挂原因":"排除原因",c.exclude_reason],
          ["负责人",c.owner_name]]){
        const e=field(k,v);if(e)info.append(e);
      }
      profile.append(info);
      if(c.status==="不再开发"){
        const stopReason=field("停止开发原因",c.stop_reason||"尚未填写");
        const stopNote=field("停止开发备注",c.stop_note||"尚未填写人工判断依据");
        if(stopReason)profile.append(stopReason);
        if(stopNote)profile.append(stopNote);
      }
      if(c.profile_md)note(profile,c.profile_md,700);
      outer.append(profile);
      contacts(section(outer,"联系人 · "+contactsRows.length),contactsRows);
      tasks(section(outer,"待办 · "+taskRows.filter(t=>t.status==="open").length+" 项未完成"),taskRows);
      if(owns){
        const list=section(outer,"完成本人跟进任务");
        for(const item of taskRows.filter(t=>t.status==="open"&&
            (t.assigned_user_id===employeeUid||!t.assigned_user_id))){
          const b=node("button","ghost","完成："+(item.action||item.id).slice(0,80));
          b.type="button";b.addEventListener("click",async()=>{
            if(!window.confirm("确认此任务已经完成？"))return;
            b.disabled=true;
            try{await mutate(root+"/tasks/"+encodeURIComponent(item.id)+"/complete","POST",{});
              await openCustomer(id);await loadHome();}
            catch(err){b.disabled=false;window.alert("完成失败："+err.message);}
          });
          list.append(b);
        }
      }
      table(section(outer,"关联邮件 · "+mails.length),
        ["邮件主题","状态","审批","计划时间"],
        ["subject","status","approval_status","send_at_beijing"],mails);
      table(section(outer,"报价历史 · "+quoteRows.length),
        ["产品/牌号","价格","数量","贸易条款","报价日期"],
        ["product_name","price","qty","incoterm","created_at"],quoteRows);
      const observed=engagement.map(e=>{
        const day=new Date(e.observed_at_utc);
        const local=Number.isNaN(day.getTime())?"":new Intl.DateTimeFormat("sv-SE",{
          timeZone:"Asia/Shanghai",year:"numeric",month:"2-digit",day:"2-digit",
          hour:"2-digit",minute:"2-digit",second:"2-digit",hour12:false}).format(day);
        const product=[e.product_category,e.grade_hint].filter(Boolean).join("-");
        return {id:e.event_id,channel:"邮件互动信号",direction:"technical",occurred_at_bj:local,
          subject:e.email_id,summary:e.kind==="open"
            ?"检测到图片请求；不能据此判定客户本人已读"
            :"资料链接被请求"+(product?"（"+product+"）":"")+"；不能据此判定采购意向"+
              (e.bot_suspected?"；疑似安全扫描或预加载":"")};
      });
      const combined=[...eventRows,...observed].sort((a,b)=>
        String(b.occurred_at_bj||"").localeCompare(String(a.occurred_at_bj||"")));
      timeline(section(outer,"时间线 · "+combined.length),combined);
      detail.replaceChildren(outer);detail.scrollTop=0;
      // Browser history is updated only for explicit customer selection.
    }catch(err){
      if(req===ticket)detail.replaceChildren(node("div","alert bad","客户资料读取失败："+err.message));
    }
  }
  for(const id of ["q","priority","stage","excluded","order"]){
    const el=$("#"+id);
    el.addEventListener(id==="q"?"input":"change",renderList);
  }
  for(const tab of document.querySelectorAll('#tabs .tab[data-view]')){
    const view=tab.dataset.view;
    if(!legacyViews.has(view))continue;
    tab.addEventListener("click",()=>{location.hash="#"+view;syncRoute();});
  }
  for(const button of document.querySelectorAll('#subtabs .subtab[data-tool]')){
    if(!(button.dataset.tool in toolNames))continue;
    button.addEventListener("click",()=>showTool(button.dataset.tool));
  }
  window.addEventListener("hashchange",syncRoute);
  window.addEventListener("popstate",syncRoute);
  // The customer list is still loaded in the background so navigation is instant.
  syncRoute();
  loadHome();
  hydrateSession();
  initCustomerIntake();
  initMyLoginPassword();
  initChannelSettings();
  loadAll().then(syncRoute).catch(err=>{
    $("#detail").replaceChildren(node("div","alert bad",err.message));
    $("#listFoot").textContent="客户列表暂不可用";
  });
})();
