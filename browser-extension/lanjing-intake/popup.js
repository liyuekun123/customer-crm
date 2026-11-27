"use strict";
const $ = (selector) => document.querySelector(selector);
const status = (message, error = false) => {
  $("#status").textContent = message;
  $("#status").style.color = error ? "#9d2635" : "#126a48";
};

async function init() {
  const stored = await chrome.storage.local.get(["crmUrl", "token"]);
  $("#crmUrl").value = stored.crmUrl || "";
  $("#token").value = stored.token || "";
}

$("#submit").addEventListener("click", async () => {
  const button = $("#submit");
  const rawUrl = $("#crmUrl").value.trim().replace(/\/+$/, "");
  const token = $("#token").value.trim();
  let base;
  try {
    base = new URL(rawUrl);
    if (base.protocol !== "https:" || base.username || base.password ||
        base.search || base.hash || (base.pathname && base.pathname !== "/")) {
      throw new Error("CRM 网址必须是 HTTPS 域名根地址");
    }
    if (!/^ljint_[A-Za-z0-9_-]{36,160}$/.test(token)) {
      throw new Error("请先在 CRM「客户接入」创建并粘贴专属 Token");
    }
  } catch (e) {
    status("配置有误：" + e.message, true);
    return;
  }
  button.disabled = true;
  try {
    const permission = await chrome.permissions.request({origins: [base.origin + "/*"]});
    if (!permission) throw new Error("未授权访问该 CRM 域名");
    const [tab] = await chrome.tabs.query({active: true, currentWindow: true});
    if (!tab?.url || !/^https?:\/\//i.test(tab.url)) {
      throw new Error("请先打开一家客户的官网");
    }
    const target = new URL(tab.url);
    if (target.origin === base.origin) {
      throw new Error("当前标签是 CRM，请切换到客户官网");
    }
    // Store only the integration endpoint and scoped credential; never send
    // browsing history, cookies, email addresses or site contents.
    const payload = {
      website: target.origin,
      company_name: $("#company").value.trim() || null,
      notes: $("#notes").value.trim() || null,
      official_contact_email: $("#officialEmail").value.trim() || null,
      official_contact_url: $("#officialEmail").value.trim()
        ? target.origin + target.pathname : null
    };
    await chrome.storage.local.set({crmUrl: base.origin, token});
    const response = await fetch(base.origin + "/api/v1/integrations/customers", {
      method: "POST",
      headers: {
        "Authorization": "Bearer " + token,
        "Content-Type": "application/json"
      },
      body: JSON.stringify(payload),
      credentials: "omit",
      redirect: "error"
    });
    if (!response.ok) {
      if (response.status === 401) throw new Error("Token 已失效或无权限");
      if (response.status === 429) throw new Error("Token 当日额度已用完");
      throw new Error("CRM 接收失败（HTTP " + response.status + "）");
    }
    const result = await response.json();
    const labels = {
      pending: "已提交，待审核",
      possible_duplicate: "疑似重复，待核查",
      existing: "CRM 已有此客户，未重复建档",
      created_hold: "已建档，待核验禁发"
    };
    status((labels[result.status] || "提交成功") + "\n记录编号：" + result.submission_id);
  } catch (e) {
    status(e.message || "提交失败", true);
  } finally {
    button.disabled = false;
  }
});

init().catch(() => status("配置读取失败", true));
