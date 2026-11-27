"use strict";
/* M736: own-mailbox SMTP server + password settings, no dispatch permission. */
(function installSmtpSettingsTool(){
  const nav=document.getElementById("subtabs");
  if(!nav || nav.querySelector('[data-tool="smtp-settings"]'))return;
  const tab=document.createElement("button");
  tab.type="button";tab.className="subtab";
  tab.dataset.tool="smtp-settings";tab.textContent="邮箱设置";
  const anchor=nav.querySelector('[data-tool="email-signature"]');
  if(anchor)anchor.insertAdjacentElement("beforebegin",tab);
  else nav.append(tab);
})();

async function loadToolSmtpSettings(){
  // Only the signed 4181 gateway is authorized to handle mailbox passwords.
  // A direct 4180 tab must first move to that protected session origin.
  if(location.hostname==="127.0.0.1" && location.port==="4180"){
    location.replace("http://127.0.0.1:4181/"+
      location.search+location.hash);
    return;
  }
  const body=document.getElementById("toolsBody");
  body.replaceChildren();
  const element=(tag,text,cls)=>{
    const x=document.createElement(tag);
    if(text!==undefined)x.textContent=text;
    if(cls)x.className=cls;
    return x;
  };
  const section=element("section",undefined,"customer-detail-v2");
  const heading=element("h2","邮箱设置 · SMTP 服务器和授权密码");
  const notice=element("p","此页只配置你本人邮箱的未来独立连接。原有发件服务、邮件审批和定时任务不变，不会自动开启发送。","faint");
  const result=element("div","正在读取本人邮箱…","faint");
  result.setAttribute("role","status");
  section.append(heading,notice,result);
  body.append(section);

  const endpoint="/api/my/employee-mailbox/smtp-settings";
  const getState=async()=>{
    const response=await fetch(endpoint,{
      credentials:"same-origin",cache:"no-store",
      headers:{"Accept":"application/json"}
    });
    if(response.status===403 && location.hostname==="127.0.0.1" &&
       location.port==="4180"){
      location.replace("http://127.0.0.1:4181/"+
        location.search+location.hash);
      return null;
    }
    if(!response.ok)throw Error(response.status===403
      ?"请通过 CRM 登录入口访问本人邮箱设置"
      :"本人邮箱设置暂不可用，请检查登录与网关");
    const data=await response.json();
    if(!data.ok||!data.csrf)throw Error("邮箱身份校验未通过");
    return data;
  };
  let state;
  try{state=await getState();}
  catch(error){result.textContent=error.message;return;}
  if(!state)return;
  section.replaceChildren(heading,notice);

  const badge=element("p","当前邮箱："+state.mailbox,"faint");
  const credentialLabel=element("p",undefined,"faint");
  const describe=()=>(
    "SMTP 服务器："+(state.profile?"已保存":"尚未保存")+
    "；SMTP 授权密码："+(
      state.credential==="present"?"已加密保存到 CRM（不显示密码）":
      state.credential==="missing"?"尚未保存":
      "无法核验，请检查 CRM 凭证存储")
  );
  credentialLabel.textContent=describe();
  section.append(badge,credentialLabel);

  const form=element("form",undefined,"card");
  form.autocomplete="off";
  form.style.cssText="padding:18px;margin-top:14px;max-width:760px";
  form.append(element("h3","SMTP 发送服务器"));
  const fields=element("div");
  fields.style.cssText="display:grid;grid-template-columns:repeat(auto-fit,minmax(230px,1fr));gap:12px";
  const field=(labelText,input)=>{
    const wrap=element("label",undefined,"smtp-settings-field");
    wrap.style.cssText="display:flex;flex-direction:column;gap:6px";
    wrap.append(element("span",labelText),input);
    fields.append(wrap);
    return input;
  };
  const host=element("input");
  host.type="text";host.required=true;host.maxLength=253;
  host.autocomplete="off";host.spellcheck=false;
  host.placeholder="例如 smtp.hostinger.com";
  host.value=state.profile?.smtp_host||"smtp.hostinger.com";
  field("SMTP 服务器地址",host);
  const login=element("input");
  login.type="email";login.value=state.mailbox;
  login.readOnly=true;login.autocomplete="off";
  field("SMTP 登录账号（本人邮箱，不可跨账号修改）",login);
  const security=element("select");
  for(const [value,labelText] of [
    ["ssl_tls","SSL/TLS · 465（推荐）"],
    ["starttls","STARTTLS · 587"]]){
    const option=element("option",labelText);
    option.value=value;security.append(option);
  }
  security.value=state.profile?.security||"ssl_tls";
  field("连接加密方式",security);
  const port=element("input");
  port.type="number";port.min="1";port.max="65535";port.required=true;
  port.value=String(state.profile?.smtp_port||
    (security.value==="ssl_tls"?465:587));
  security.addEventListener("change",()=>{
    port.value=security.value==="ssl_tls"?"465":"587";
  });
  field("SMTP 端口",port);
  form.append(fields);
  form.append(element("h3","SMTP 授权密码"));
  const pwInfo=element("p","请填写邮箱服务商提供的 SMTP 密码或应用授权密码；不是 CRM 登录密码。密码由 CRM 独立加密保存，留空则保留已有凭证。","faint");
  const passFields=element("div");
  passFields.style.cssText="display:grid;grid-template-columns:repeat(auto-fit,minmax(230px,1fr));gap:12px";
  const makePwd=(caption)=>{
    const wrap=element("label");
    wrap.style.cssText="display:flex;flex-direction:column;gap:6px";
    const input=element("input");input.type="password";
    input.autocomplete="new-password";input.maxLength=1024;
    wrap.append(element("span",caption),input);passFields.append(wrap);
    return input;
  };
  const password=makePwd("新 SMTP 授权密码");
  const repeat=makePwd("再次确认授权密码");
  form.append(pwInfo,passFields);

  const actions=element("div",undefined,"row-flex");
  actions.style.marginTop="16px";
  const save=element("button","安全保存 SMTP 设置","primary");save.type="submit";
  const check=element("button","检查配置状态（不连接 SMTP）","ghost");
  check.type="button";
  const verify=element("button","验证 SMTP 登录（不发送邮件）","ghost");
  verify.type="button";
  verify.disabled=state.credential!=="present"||!state.profile;
  const feedback=element("p","","faint");
  feedback.setAttribute("role","status");
  const authFeedback=element("p","","faint");
  authFeedback.setAttribute("role","status");
  const showAuthStatus=()=>{
    authFeedback.textContent=state.smtp_auth_proof_current===true
      ?"SMTP 登录已验证（当前配置）"+(state.smtp_auth_verified_at?
        " · UTC "+state.smtp_auth_verified_at:"")+"。此记录不代表发信已启用。"
      :"SMTP 登录：当前配置尚无持久验证记录，新发信通道仍关闭。";
  };
  showAuthStatus();
  const policy=element("p","安全限制：仅允许 465 SSL/TLS 或 587 STARTTLS；密码以 AES-256-GCM 单独加密保存，密钥与密文分开存储，不写入 CRM 客户数据库，也不会在页面回显。“检查配置”不访问 SMTP；只有你点击“验证 SMTP 登录”时才连接服务器并执行 AUTH，绝不发送邮件，也不会启用新发件通道。","faint");
  actions.append(save,check,verify);
  form.append(actions,feedback,authFeedback,policy);
  section.append(form);

  const post=async(path,payload)=>{
    // Mailbox action tokens expire after 3 minutes. Refresh only the
    // CSRF token right before submit; preserve the user's typed fields.
    const latest=await getState();
    if(!latest || latest.mailbox!==state.mailbox)
      throw Error("登录邮箱已改变，请重新进入设置");
    const response=await fetch(endpoint+"/"+path,{
      method:"POST",credentials:"same-origin",cache:"no-store",
      headers:{"Content-Type":"application/json",
               "X-Mailbox-Admin-Csrf":latest.csrf},
      body:JSON.stringify(payload)
    });
    const data=await response.json().catch(()=>({}));
    if(!response.ok||!data.ok)throw Error(
      typeof data.detail==="string"?data.detail:"操作未完成，请刷新状态");
    return data;
  };
  const refresh=async()=>{
    const next=await getState();
    if(!next)return;
    state=next;
    credentialLabel.textContent=describe();
    showAuthStatus();
    verify.disabled=state.credential!=="present"||!state.profile;
    feedback.textContent="配置状态已更新，发信权限未改变。";
  };
  check.addEventListener("click",async()=>{
    check.disabled=true;feedback.textContent="检查中…";
    try{
      await post("check",{confirm:"metadata_only"});
      await refresh();
    }catch(err){feedback.textContent=err.message;}
    finally{check.disabled=false;}
  });
  verify.addEventListener("click",async()=>{
    if(state.credential!=="present"||!state.profile){
      authFeedback.textContent="请先保存 SMTP 设置与加密授权密码";return;
    }
    if(!window.confirm("确认仅对 "+state.mailbox+
        " 执行一次 SMTP 加密登录验证？不发邮件，不启用新发件服务。"))return;
    verify.disabled=true;
    save.disabled=true;
    check.disabled=true;
    authFeedback.textContent="正在验证 SMTP 加密连接和登录，不发送邮件…";
    try{
      const result=await post("verify-auth",{confirm:"smtp_auth_only"});
      authFeedback.textContent=result.smtp_authentication==="verified"
        ?"SMTP 登录验证成功：TLS 已验证、服务器接受账号密码；发送邮件 0 封，新发件权限仍关闭。"
        :"SMTP 登录未验证；未发送任何邮件。";
    }catch(err){
      authFeedback.textContent="SMTP 登录验证失败："+err.message+
        "。未发送邮件，原发件服务未改变。";
    }finally{
      const latest=await getState().catch(()=>null);
      if(latest&&latest.mailbox===state.mailbox){
        state=latest;
        if(latest.smtp_auth_proof_current)showAuthStatus();
      }
      verify.disabled=state.credential!=="present"||!state.profile;
      save.disabled=false;
      check.disabled=false;
    }
  });
  form.addEventListener("submit",async(event)=>{
    event.preventDefault();
    if(!state.can_configure){
      feedback.textContent="当前登录不能修改邮箱配置";return;
    }
    if(state.credential==="unavailable"){
      feedback.textContent="CRM 加密凭证存储暂不可用，不能安全修改密码";return;
    }
    if(password.value!==repeat.value){
      feedback.textContent="两次输入的 SMTP 密码不一致";return;
    }
    const secret=password.value;
    if(!secret && state.credential!=="present"){
      feedback.textContent="首次配置时必须填写 SMTP 授权密码";return;
    }
    const mode=secret
      ?(state.credential==="present"?"replace":"create")
      :"keep";
    if(!window.confirm("确认保存 "+state.mailbox+
        " 的独立 SMTP 设置？不会更改原有邮件服务或开启发信。"))return;
    save.disabled=true;check.disabled=true;verify.disabled=true;
    password.value="";repeat.value="";
    feedback.textContent="正在安全保存…";
    try{
      await post("save",{
        smtp_host:host.value.trim(),smtp_port:Number(port.value),
        security:security.value,smtp_login:state.mailbox,
        password:secret,credential_mode:mode,
        expected_revision:state.revision
      });
      await refresh();
      authFeedback.textContent="SMTP 登录：配置已更新，需要重新验证。";
      feedback.textContent="SMTP 配置与凭证状态已保存。未执行 SMTP 登录或发信；原有 4192/4193 业务不受影响。";
    }catch(err){
      feedback.textContent=err.message+"。请刷新页面核对状态后再操作。";
    }finally{
      password.value="";repeat.value="";
      save.disabled=false;check.disabled=false;
      verify.disabled=state.credential!=="present"||!state.profile;
    }
  });
}
