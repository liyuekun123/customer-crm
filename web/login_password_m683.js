"use strict";
/* Shared logged-in CRM screen: change only your own CRM login password. */
(function(){
  const actions=document.querySelector(".top-right .top-actions");
  if(!actions||document.getElementById("crmChangeLoginPassword"))return;
  const make=(tag,txt)=>{
    const el=document.createElement(tag);
    if(txt!==undefined)el.textContent=txt;
    return el;
  };
  const trigger=make("button","修改密码");
  trigger.type="button";trigger.id="crmChangeLoginPassword";
  trigger.className="theme-toggle";
  trigger.title="修改当前账号的 CRM 登录密码，不影响邮箱收发密码";
  const anchor=actions.querySelector("#sessionLogout");
  if(anchor)anchor.insertAdjacentElement("afterend",trigger);
  else actions.prepend(trigger);
  const dialog=make("dialog");
  dialog.setAttribute("aria-label","修改 CRM 登录密码");
  dialog.style.cssText="max-width:420px;width:calc(100% - 32px);border-radius:14px;border:1px solid #bbc4d0;padding:24px;background:var(--panel,#fff);color:var(--text,#20242b);box-shadow:0 18px 50px #0005";
  const heading=make("h3","修改我的 CRM 登录密码");
  const note=make("p","需要当前密码；修改后所有旧登录会话都会失效。邮箱收发密码不会改变。");
  note.style.fontSize="13px";
  const form=make("form");form.autocomplete="off";
  const secret=(hint,ac)=>{
    const el=make("input");el.type="password";el.required=true;
    el.autocomplete=ac;el.placeholder=hint;
    el.style.cssText="display:block;width:100%;margin:9px 0;padding:10px;border-radius:8px";
    return el;
  };
  const current=secret("当前 CRM 登录密码","current-password");
  const next=secret("新密码（至少8位）","new-password");next.minLength=8;
  const confirm=secret("再次输入新密码","new-password");confirm.minLength=8;
  const warning=make("div");warning.setAttribute("role","status");
  warning.style.cssText="font-size:13px;margin:10px 0;min-height:18px";
  const controls=make("div");
  const cancel=make("button","取消");cancel.type="button";
  const submit=make("button","确认修改");submit.type="submit";
  submit.className="primary";cancel.className="ghost";
  controls.style.cssText="display:flex;gap:10px";
  controls.append(cancel,submit);
  form.append(current,next,confirm,warning,controls);
  dialog.append(heading,note,form);document.body.append(dialog);
  const close=()=>{
    for(const x of [current,next,confirm])x.value="";
    warning.textContent="";dialog.close();
  };
  // Native <dialog> otherwise closes on Escape without using Cancel.
  dialog.addEventListener("cancel",event=>event.preventDefault());
  cancel.addEventListener("click",close);
  trigger.addEventListener("click",()=>{warning.textContent="";dialog.showModal();current.focus();});
  form.addEventListener("submit",async event=>{
    event.preventDefault();
    if(next.value!==confirm.value){warning.textContent="两次新密码不一致";return;}
    const payload={old_password:current.value,new_password:next.value};
    for(const x of [current,next,confirm])x.value="";
    submit.disabled=true;
    try{
      const r=await fetch("/api/login-password/token",{credentials:"same-origin",cache:"no-store"});
      if(!r.ok)throw Error("登录已过期，请重新登录");
      const token=await r.json();
      const response=await fetch("/api/login-password/change",{
        method:"POST",credentials:"same-origin",cache:"no-store",
        headers:{"Content-Type":"application/json","X-Crm-Login-Csrf":token.csrf},
        body:JSON.stringify(payload)
      });
      const value=await response.json().catch(()=>({}));
      if(!response.ok||!value.ok)throw Error(value.detail||"密码修改失败");
      location.assign("/_auth/login");
    }catch(err){warning.textContent=err.message;submit.disabled=false;}
  });
})();
