/* 客户跟进系统 · 前端
 *
 * 组织方式：按「视图」分节，每节一个 render 函数 + 事件绑定。
 * 所有下拉选项都从 /api/taxonomy 拉取（单一受控词表真相源），
 * 不在前端硬编码状态/事件类型，避免与后端漂移。
 */
const $ = (s, r = document) => r.querySelector(s);
const $$ = (s, r = document) => Array.from(r.querySelectorAll(s));
const esc = (s) => (s == null ? "" : String(s)).replace(/[&<>"]/g, (c) =>
  ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
const linkifyText = (value) => String(value == null ? "" : value)
  .split(/(https?:\/\/[^\s<>\"']+)/g)
  .map((part) => {
    if (!/^https?:\/\//i.test(part)) return esc(part);
    const url = part.replace(/[.,;:，。；：）)]+$/g, "");
    const suffix = part.slice(url.length);
    return `<a class="inline-url" href="${esc(url)}" target="_blank" rel="noopener noreferrer">${esc(url)}</a>${esc(suffix)}`;
  }).join("");
const isDate = (s) => /^\d{4}-\d{2}-\d{2}/.test(String(s || ""));
const d10 = (s) => (isDate(s) ? String(s).slice(0, 10) : "—");

function beijingNowParts() {
  const parts = new Intl.DateTimeFormat("en-CA", {
    timeZone: "Asia/Shanghai",
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    hourCycle: "h23",
  }).formatToParts(new Date());
  const part = (type) => (parts.find((x) => x.type === type) || {}).value || "";
  return {
    date: `${part("year")}-${part("month")}-${part("day")}`,
    time: `${part("hour")}:${part("minute")}`,
  };
}

function todayAdvanceTimeLabel(dueDate) {
  const raw = String(dueDate || "").trim();
  const m = raw.match(/^(\d{4}-\d{2}-\d{2})(?:[ T](\d{2}):(\d{2}))?/);
  if (!m || !m[2] || !m[3]) return "今天内可推进（北京时间）";
  const dueDay = m[1];
  const dueTime = `${m[2]}:${m[3]}`;
  const now = beijingNowParts();
  if (dueDay !== now.date) return `${dueTime} 可推进（北京时间）`;
  const dueMinutes = Number(m[2]) * 60 + Number(m[3]);
  const [nowHour, nowMinute] = now.time.split(":").map(Number);
  const nowMinutes = nowHour * 60 + nowMinute;
  const delta = dueMinutes - nowMinutes;
  const duration = (minutes) => {
    const total = Math.max(0, Math.floor(minutes));
    const hours = Math.floor(total / 60);
    const mins = total % 60;
    if (!hours) return `${mins}分钟`;
    return `${hours}小时${mins ? `${mins}分` : ""}`;
  };
  if (delta > 0) {
    return `距可推进 ${duration(delta)} · ${dueTime} 北京时间`;
  }
  if (delta === 0) return `现在可推进 · ${dueTime} 北京时间`;
  const elapsed = Math.abs(delta);
  if (elapsed < 60) {
    return `已到点 ${duration(elapsed)} · 原定 ${dueTime}（北京时间）`;
  }
  return `已逾期 ${duration(elapsed)} · 原定 ${dueTime}（北京时间）`;
}

function isAgentManagedTodayTask(task) {
  if ([
    "lanjing_existing_contact_replacement",
    "lanjing_existing_country_research",
    "lanjing_existing_entity_check",
    "lanjing_existing_product_application_research",
  ].includes(String(task?.task_type || "").toLowerCase())
      && ["research_due","research_retry"].includes(
        String(task?.processing_state || "").toLowerCase())) return true;
  const type = String(task?.task_type || task?.inferred_task_type || "").trim().toLowerCase();
  const policy = String(task?.auto_policy || "").trim().toLowerCase();
  const state = String(task?.processing_state || "").trim().toLowerCase();
  if (manualTaskMode(task)) return false;
  if (policy === "human_review" || state === "needs_human") return false;
  return ["prepare_followup", "prepare_whatsapp", "low_frequency", "research_contact"].includes(policy)
    || ["no_reply_followup", "low_frequency_review", "internal_review", "bounce_recovery"].includes(type)
    || ["claimed", "running"].includes(state);
}

function todayTaskTimeLabel(task) {
  // Outbox is authoritative for approval, scheduling and delivery;
  // the linked Task due_date is only the draft's creation milestone.
  const mailStatus = String(task?.email_outbox_status || "").trim().toLowerCase();
  if (mailStatus) {
    const m = String(task?.email_send_at_beijing || "").trim().replace("T", " ")
      .match(/^(\d{4}-\d{2}-\d{2}) (\d{2}):(\d{2})/);
    const time = m ? `${m[2]}:${m[3]}` : "时间待确认";
    const when = `${time}（北京时间）`;
    if (["sent", "sent_archive_failed"].includes(mailStatus)) return `邮件已发送 · ${when}`;
    if (mailStatus === "failed") return "邮件发送失败 · 需要核查（禁止直接重发）";
    if (mailStatus === "delivery_unconfirmed") return "发送结果未确认 · 需要核查（禁止重复发送）";
    if (mailStatus === "cancelled") return "排程已取消 · 等待重新安排";
    if (mailStatus === "sending") return `发送处理中 · ${when}`;
    if (mailStatus === "scheduled") {
      if (String(task?.email_delivery_status || "") === "smtp_presend_retry_pending")
        return "SMTP连接异常 · 原编号安全重试中（请勿重发）";
      if (!m) return "已排程 · 发信时间待核对";
      const now = beijingNowParts();
      const due = Date.parse(`${m[1]}T${time}:00Z`) / 60000;
      const current = Date.parse(`${now.date}T${now.time}:00Z`) / 60000;
      // Avoid declaring an already-sent mail overdue from a stale, non-refreshing tab.
      // Only the latest server read may confirm that its Outbox is still scheduled.
      if (String(task?.email_needs_attention || "") === "1" || task?.email_schedule_overdue === true || task?.email_schedule_overdue === "1")
        return `排程超时待核查 · 原定 ${when}（请勿重发）`;
      if (current >= due) return `已到发信时间 · 等待结果同步 · ${when}`;
      return `已排程 · ${when}`;
    }
    if (mailStatus === "approved") return `已批准 · 等待排程${m ? ` · 预定 ${when}` : ""}`;
    if (["draft", "awaiting_approval"].includes(mailStatus)) return "等待人工审核 · 尚未排程";
    return `邮件状态待核查：${mailStatus}`;
  }
  // Backend owns the queue and research budget. This is not a customer
  // appointment and cannot be a human overdue deadline.
  if (isAgentManagedTodayTask(task) && [
      "lanjing_existing_contact_replacement",
      "lanjing_existing_country_research",
      "lanjing_existing_entity_check",
      "lanjing_existing_product_application_research",
  ].includes(String(task?.task_type || "").toLowerCase())) {
    const state=String(task?.processing_state || "");
    return state === "research_retry"
      ? "CRM Worker 自动研究 · 按退避时间重试"
      : "CRM Worker 自动研究 · 等待配额及调度";
  }
  const dueDate = String(task?.due_date || "").trim();
  const base = todayAdvanceTimeLabel(dueDate);
  const m = dueDate.match(/^(\d{4}-\d{2}-\d{2})(?:[ T](\d{2}):(\d{2}))?/);
  if (!m || !m[2] || !m[3]) return base;
  const now = beijingNowParts();
  if (m[1] !== now.date) return base;
  const dueMinutes = Number(m[2]) * 60 + Number(m[3]);
  const [nowHour, nowMinute] = now.time.split(":").map(Number);
  const nowMinutes = nowHour * 60 + nowMinute;
  if (dueMinutes > nowMinutes) return base;

  const dueTime = `${m[2]}:${m[3]}`;
  const state = String(task?.processing_state || "").trim().toLowerCase();
  const agentManaged = task?.agent_managed === true || task?.agent_managed === "1"
    || isAgentManagedTodayTask(task);
  const restored = task?.restored === true || task?.restored === "1"
    || String(task?.note || "").includes("【策略修复恢复】");

  if (state === "awaiting_approval" || state === "awaiting_email_approval") return "等待人工审核 · 尚未排程";
  if (state === "needs_human") return `需要人工处理 · 原定 ${dueTime}`;
  if (!agentManaged) return base;
  if (["claimed", "running"].includes(state)) return `Agent处理中 · 原定 ${dueTime}`;
  if (state === "loop_frozen") return `Agent技术冻结 · 等待系统诊断 · 原定 ${dueTime}`;
  if (["failed", "error", "blocked"].includes(state)) return `Agent异常待处理 · 原定 ${dueTime}`;

  const nextRaw = String(task?.next_worker_at || "").trim().replace("T", " ").slice(0, 16);
  const nowKey = `${now.date} ${now.time}`;
  if (state === "deferred" && nextRaw && nextRaw <= nowKey)
    return `Agent延期恢复异常 · 待系统处理 · 原定 ${dueTime}`;
  if (state === "deferred" && !nextRaw)
    return `Agent延期缺少恢复时间 · 待系统处理 · 原定 ${dueTime}`;
  if (nextRaw && nextRaw > nowKey) {
    const nm = nextRaw.match(/^(\d{4}-\d{2}-\d{2}) (\d{2}):(\d{2})$/);
    if (nm && nm[1] === now.date) return `Agent待重试 ${nm[2]}:${nm[3]} · 原定 ${dueTime}`;
  }
  return `${restored ? "Agent排队中（已恢复）" : "Agent排队中"} · 原定 ${dueTime}`;
}

function todayTaskActionLabel(task) {
  const action = String(task?.action || "").trim();
  if (action === "第7-10天跟进：只围绕最相关的最多3个产品/应用点提供新增价值，不重复完整产品列表") {
    return "第7-10天跟进：优先围绕最相关的最多3个产品/应用点推进；暂无新证据也可在原线程简短跟进，不重复完整产品列表";
  }
  if (action === "第14-21天跟进：仅在有匹配价值时提供TDS/SDS/COA/应用资料或匹配表；否则简短确认") {
    return "第14-21天跟进：有匹配资料时可提供TDS/SDS/COA/应用资料或匹配表；暂无新资料时仍可在原线程简短推进";
  }
  return action;
}

function todayTaskCountdownAttrs(task) {
  const restored = String(task?.note || "").includes("【策略修复恢复】");
  return [
    `data-due-countdown="${esc(task?.due_date || "")}"`,
    `data-agent-managed="${isAgentManagedTodayTask(task) ? "1" : "0"}"`,
    `data-processing-state="${esc(task?.processing_state || "")}"`,
    `data-task-type="${esc(task?.task_type || "")}"`,
    `data-worker-state="${esc(task?.worker_state || "")}"`,
    `data-next-worker-at="${esc(task?.next_worker_at || "")}"`,
    `data-email-outbox-status="${esc(task?.email_outbox_status || "")}"`,
    `data-email-send-at-beijing="${esc(task?.email_send_at_beijing || "")}"`,
    `data-email-delivery-status="${esc(task?.email_delivery_status || "")}"`,
    `data-email-needs-attention="${esc(task?.email_needs_attention || "")}"`,
    `data-email-schedule-grace-minutes="${esc(task?.email_schedule_grace_minutes ?? 15)}"`,
    `data-email-schedule-overdue="${task?.email_schedule_overdue ? "1" : "0"}"`,
    `data-restored="${restored ? "1" : "0"}"`,
  ].join(" ");
}

let todayCountdownTimer = null;

function refreshTodayAdvanceCountdowns() {
  const body = $("#todayBody");
  if (!body) return;
  $$("[data-due-countdown]", body).forEach((el) => {
    el.textContent = todayTaskTimeLabel({
      due_date: el.dataset.dueCountdown,
      agent_managed: el.dataset.agentManaged,
      processing_state: el.dataset.processingState,
      task_type: el.dataset.taskType,
      worker_state: el.dataset.workerState,
      next_worker_at: el.dataset.nextWorkerAt,
      email_outbox_status: el.dataset.emailOutboxStatus,
      email_send_at_beijing: el.dataset.emailSendAtBeijing,
      email_delivery_status: el.dataset.emailDeliveryStatus,
      email_needs_attention: el.dataset.emailNeedsAttention,
      email_schedule_grace_minutes: el.dataset.emailScheduleGraceMinutes,
      email_schedule_overdue: el.dataset.emailScheduleOverdue,
      restored: el.dataset.restored,
    });
  });
}

function scheduleTodayAdvanceCountdowns() {
  if (todayCountdownTimer) {
    clearTimeout(todayCountdownTimer);
    todayCountdownTimer = null;
  }
  const tick = () => {
    if (currentView !== "today") {
      todayCountdownTimer = null;
      return;
    }
    refreshTodayAdvanceCountdowns();
    todayCountdownTimer = setTimeout(tick, 30000);
  };
  todayCountdownTimer = setTimeout(tick, 30000);
}

const THEME_KEY = "luoke-crm-theme";

function applyTheme(theme, persist = true) {
  const value = theme === "light" ? "light" : "dark";
  document.documentElement.dataset.theme = value;
  const btn = $("#themeToggle");
  if (btn) {
    const next = value === "light" ? "dark" : "light";
    const nextLabel = next === "light" ? "浅色" : "深色";
    const icon = btn.querySelector(".theme-icon");
    const label = btn.querySelector(".theme-label");
    if (icon) icon.textContent = next === "light" ? "☀" : "☾";
    if (label) label.textContent = nextLabel;
    btn.setAttribute("aria-label", `切换为${nextLabel}主题`);
    btn.title = `切换为${nextLabel}主题`;
  }
  if (persist) {
    try { localStorage.setItem(THEME_KEY, value); } catch (e) {}
  }
}

function initTheme() {
  const current = document.documentElement.dataset.theme === "light" ? "light" : "dark";
  applyTheme(current, false);
  const btn = $("#themeToggle");
  if (btn) btn.addEventListener("click", () => {
    applyTheme(document.documentElement.dataset.theme === "light" ? "dark" : "light");
  });
}

async function refreshCrmRuntimeButton() {
  const btn = $("#crmRunToggle");
  if (!btn) return null;
  try {
    const state = await api("/api/runtime-control");
    const company = state.workspace?.active_company || "LUOKE";
    if (company === "LUOKE" && state.archive?.frozen) {
      btn.dataset.enabled = "0";
      btn.disabled = true;
      btn.textContent = "▣ 洛可已封存";
      btn.classList.add("warn");
      btn.title = "洛可永久只读归档；不能恢复旧公司开发任务或发送";
      return state;
    }
    // Employee safe_mode controls what an employee can WRITE; it does not
    // mean the shared CRM background automation is paused. Show the same
    // company runtime status as Alex, without granting staff a pause action.
    const enabled = state.automation_enabled !== false;
    btn.dataset.enabled = enabled ? "1" : "0";
    btn.disabled = state.can_toggle_runtime === false;
    const workerHealthy = company !== "LANJING" || state.proactive_workers?.running === true;
    btn.textContent = !enabled ? "⏸ CRM 已暂停"
      : workerHealthy ? "● CRM 运行中" : "⚠ 获客 Worker 未运行";
    btn.classList.toggle("warn", !enabled || !workerHealthy);
    btn.classList.toggle("on", enabled && workerHealthy);
    btn.title = !enabled
      ? "后台自动任务已暂停；点击恢复。客户回复/发送结果同步仍在运行"
      : workerHealthy
        ? "CRM 自动获客和 Agent Worker 正在运行；点击可暂停主动任务"
        : "自动化开关已打开，但主动获客进程未启动。请检查服务启动配置和日志，点击此按钮不能代替启动 Worker。";
    if (state.can_toggle_runtime === false) {
      btn.title = enabled
        ? "公司自动化运行状态（只读）；业务员不能切换整个 CRM 的运行状态"
        : "公司自动化已暂停（只读）；需要管理员恢复";
    }
    return state;
  } catch (err) {
    btn.textContent = "? CRM 状态";
    btn.classList.add("warn");
    btn.title = `运行状态读取失败：${err.message}`;
    return null;
  }
}

async function toggleCrmRuntime() {
  const btn = $("#crmRunToggle");
  if (!btn || btn.disabled) return;
  const currentlyEnabled = btn.dataset.enabled !== "0";
  btn.disabled = true;
  try {
    const next = !currentlyEnabled;
    await post("/api/runtime-control", { automation_enabled: next });
    toast(next ? "CRM 自动运行已恢复" : "CRM 自动运行已暂停；客户回复同步继续", next ? "ok" : "bad");
    await refreshCrmRuntimeButton();
  } catch (err) {
    toast("切换 CRM 运行状态失败：" + err.message, "bad");
  } finally {
    btn.disabled = false;
  }
}

async function hardRefreshApp() {
  const btn = $("#refreshApp");
  if (btn) btn.disabled = true;
  try {
    const reg = "serviceWorker" in navigator
      ? await navigator.serviceWorker.getRegistration("/")
      : null;
    if (reg) await reg.update();
  } catch (_) {}
  const url = new URL(window.location.href);
  url.searchParams.set("_refresh", String(Date.now()));
  window.location.replace(url.toString());
}

function isIosDevice() {
  return /iPad|iPhone|iPod/.test(navigator.userAgent) ||
    (navigator.platform === "MacIntel" && navigator.maxTouchPoints > 1);
}

function isStandaloneWebApp() {
  return window.matchMedia?.("(display-mode: standalone)")?.matches ||
    window.navigator.standalone === true;
}

function base64UrlToUint8Array(value) {
  const padding = "=".repeat((4 - value.length % 4) % 4);
  const base64 = (value + padding).replace(/-/g, "+").replace(/_/g, "/");
  const raw = atob(base64);
  return Uint8Array.from([...raw].map((c) => c.charCodeAt(0)));
}

async function pushRegistration() {
  if (!("serviceWorker" in navigator)) throw new Error("当前浏览器不支持 Service Worker");
  await navigator.serviceWorker.register("/sw.js", { scope: "/" });
  return navigator.serviceWorker.ready;
}

async function currentPushSubscription() {
  if (!("serviceWorker" in navigator) || !("PushManager" in window)) return null;
  try {
    const reg = await navigator.serviceWorker.getRegistration("/");
    return reg ? reg.pushManager.getSubscription() : null;
  } catch (_) {
    return null;
  }
}

async function refreshPushButton() {
  const btn = $("#pushToggle");
  if (!btn) return;
  btn.classList.remove("on", "warn");
  if (!("Notification" in window) || !("PushManager" in window) || !("serviceWorker" in navigator)) {
    btn.textContent = "🔕 不支持";
    btn.disabled = true;
    return;
  }
  const sub = await currentPushSubscription();
  let serverBound = false;
  try {
    await api("/api/push/status");
    if (sub && sub.endpoint) {
      const binding = await post("/api/push/binding-check", { endpoint: sub.endpoint });
      serverBound = Boolean(binding.bound);
    }
  } catch (_) {
    // Never infer this device is bound from another device's subscription.
    serverBound = false;
  }
  if (Notification.permission === "denied") {
    btn.textContent = "🔕 已拒绝";
    btn.classList.add("warn");
    btn.title = "请到 iPhone 设置中重新允许澜晶 CRM 通知";
    return;
  }
  if (sub && Notification.permission === "granted" && serverBound) {
    btn.textContent = "🔔 已开启";
    btn.classList.add("on");
    btn.title = "通知已开启；点击发送一条测试推送";
    return;
  }
  btn.textContent = "🔔 开启通知";
  if (sub && Notification.permission === "granted" && !serverBound) {
    btn.textContent = "🔔 重新绑定通知";
    btn.title = "iPhone 已允许通知，但 CRM 服务器尚未确认当前设备；点击重新绑定";
    btn.classList.add("warn");
    return;
  }
  btn.classList.add("warn");
  btn.title = isIosDevice() && !isStandaloneWebApp()
    ? "iPhone 需先用 Safari 添加到主屏幕，再从主屏幕打开澜晶 CRM"
    : "点击开启待审批 / needs_human / P1 实时通知";
}

async function enableWebPush(permissionPromise) {
  if (isIosDevice() && !isStandaloneWebApp()) {
    alert("iPhone Web Push 需要先安装为主屏幕 Web App。\n\n请用 Safari 打开 CRM → 分享 → 添加到主屏幕，然后从主屏幕的澜晶 CRM 图标重新打开，再点“开启通知”。");
    return;
  }

  const status = await api("/api/push/status");
  if (!status.enabled || !status.configured || !status.public_key) {
    throw new Error(status.key_error || "服务器 Web Push 尚未配置完成");
  }

  const reg = await pushRegistration();
  // iOS requires requestPermission() to START inside the actual tap gesture.
  // The promise is created by handlePushToggle before any network/async wait.
  const permission = await permissionPromise;
  if (permission !== "granted") {
    await refreshPushButton();
    throw new Error("你没有允许系统通知");
  }

  let subscription = await reg.pushManager.getSubscription();
  if (!subscription) {
    subscription = await reg.pushManager.subscribe({
      userVisibleOnly: true,
      applicationServerKey: base64UrlToUint8Array(status.public_key),
    });
  }

  const json = subscription.toJSON();
  await post("/api/push/subscribe", {
    endpoint: json.endpoint,
    keys: json.keys,
    user_agent: navigator.userAgent,
    device_label: isIosDevice() ? "iPhone / iOS PWA" : (navigator.platform || "Web App"),
  });
  await refreshPushButton();

  const test = await post("/api/push/test", {});
  const sent = Number(test.delivery?.sent || 0);
  if (test.delivery?.error || Number(test.delivery?.failed || 0) > 0) {
    throw new Error(test.delivery?.error || "测试推送投递失败，请检查服务器推送服务");
  }
  toast(sent > 0 ? "测试推送已提交，请确认 iPhone 实际收到" : "通知订阅已保存，测试推送尚未送达", sent > 0 ? "ok" : "bad");
}

async function handlePushToggle() {
  try {
    const permissionPromise = Notification.permission === "default"
      && (!isIosDevice() || isStandaloneWebApp())
      ? Notification.requestPermission()
      : Promise.resolve(Notification.permission);
    const sub = await currentPushSubscription();
    if (sub && Notification.permission === "granted") {
      const json = sub.toJSON();
      await post("/api/push/subscribe", {
        endpoint: json.endpoint,
        keys: json.keys,
        user_agent: navigator.userAgent,
        device_label: isIosDevice() ? "iPhone / iOS PWA" : (navigator.platform || "Web App"),
      });
      const test = await post("/api/push/test", {});
      const sent = Number(test.delivery?.sent || 0);
      if (test.delivery?.error || Number(test.delivery?.failed || 0) > 0) {
        throw new Error(test.delivery?.error || "测试推送投递失败，请检查服务器推送服务");
      }
      toast(sent > 0 ? "测试推送已提交，请确认 iPhone 实际收到" : "订阅已保存，测试推送尚未送达", sent > 0 ? "ok" : "bad");
      return;
    }
    await enableWebPush(permissionPromise);
  } catch (e) {
    toast("通知设置失败：" + e.message, "bad");
  } finally {
    await refreshPushButton();
  }
}

async function initWebPush() {
  const btn = $("#pushToggle");
  if (!btn) return;
  btn.addEventListener("click", handlePushToggle);
  try {
    if ("serviceWorker" in navigator) await navigator.serviceWorker.register("/sw.js", { scope: "/" });
  } catch (_) {}
  await refreshPushButton();
}

async function api(path, opts) {
  const r = await fetch(path, opts);
  if (!r.ok) {
    let m = r.status, code = null;
    try { const j = await r.json(); m = j.detail || JSON.stringify(j).slice(0, 200); code = j.status; } catch (e) {}
    const error = new Error(m);
    error.status = r.status;
    error.releaseDraining = r.status===503 && code==="release_draining";
    throw error;
  }
  return r.status === 204 ? {} : r.json();
}
const post = (p, b) => api(p, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(b || {}) });
const patch = (p, b) => api(p, { method: "PATCH", headers: { "Content-Type": "application/json" }, body: JSON.stringify(b || {}) });
const del = (p) => api(p, { method: "DELETE" });

let toastTimer;
function toast(msg, kind) {
  const t = $("#toast");
  t.className = "toast" + (kind ? " " + kind : "");
  t.textContent = msg;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { t.className = "toast hidden"; }, 2600);
}
async function guard(fn, okMsg) {
  try { const r = await fn(); if (okMsg) toast(okMsg, "ok"); return r; }
  catch (e) { toast("失败：" + e.message, "bad"); throw e; }
}

// Both the centralized review queue and customer detail must submit the
// actual signed-in employee identity for mailbox-bound 4193 approvals.
// Never send the old "user" placeholder through the personal writer.
function personalApprovalPayload(mail, session, reason) {
  const actor = String(session?.user?.id || "").trim();
  if (!actor) throw new Error("当前账号身份核验失败，请重新登录后审批");
  if (mail.sales_owner_user_id && mail.sales_owner_user_id !== actor) {
    throw new Error("此邮件属于其他员工，请由客户负责人登录后审批");
  }
  return {
    expected_content_hash: mail.content_hash,
    approved_by: actor,
    confirm_country_policy_exception: false,
    reason,
  };
}

// related_products / attachments 在库里是 JSON 串，也可能是逗号串，统一解析为数组
function parseList(v) {
  if (!v) return [];
  if (Array.isArray(v)) return v.map(String).filter((x) => x.trim());
  const s = String(v).trim();
  if (!s || s === "[]" || s === "[ ]") return [];
  if (s[0] === "[") {
    try { const a = JSON.parse(s); if (Array.isArray(a)) return a.map(String).filter((x) => x.trim()); } catch (e) {}
  }
  return s.split(/[,;、]/).map((x) => x.trim()).filter(Boolean);
}

// 统一邮件附件选择器：浏览器选择并上传到 CRM 所在电脑，保存草稿前不触发发送。
function emailAttachmentPickerMarkup(id) {
  return `<div class="mail-attachment-picker" id="${id}">
    <div class="mail-attachment-toolbar">
      <button class="ghost" type="button" data-attach-choose>＋ 添加附件</button>
      <input type="file" data-attach-input multiple hidden
        accept=".pdf,.doc,.docx,.xls,.xlsx,.ppt,.pptx,.jpg,.jpeg,.png,.txt,.csv,.zip">
      <span class="hint">可多选 · 单个最大 20 MB</span>
    </div>
    <div class="mail-attachment-list" data-attach-list aria-live="polite"></div>
    <div class="hint" data-attach-progress hidden>正在上传，请等待完成后保存草稿…</div>
  </div>`;
}

function bindEmailAttachmentPicker(id, existing, saveButtonId) {
  const root = document.getElementById(id);
  const choose = root.querySelector("[data-attach-choose]");
  const input = root.querySelector("[data-attach-input]");
  const list = root.querySelector("[data-attach-list]");
  const progress = root.querySelector("[data-attach-progress]");
  const save = document.getElementById(saveButtonId);
  const items = [...new Map((existing || []).map((x) => {
    const path = typeof x === "string" ? x : x.path;
    return [path, {
      path,
      name: typeof x === "string" ? path.split(/[\\/]/).pop() : x.name || path.split(/[\\/]/).pop(),
      size: typeof x === "string" ? null : x.size_bytes ?? null,
    }];
  }).filter(([path]) => !!path)).values()];
  let busy = false;
  const sizeLabel = (n) => n == null ? "已关联" : n >= 1048576
    ? `${(n / 1048576).toFixed(1)} MB` : n >= 1024 ? `${(n / 1024).toFixed(1)} KB` : `${n} B`;
  const render = () => {
    list.innerHTML = items.length ? items.map((file, index) =>
      `<div class="mail-attachment-row">
        <span class="mail-attachment-icon" aria-hidden="true">📎</span>
        <span class="mail-attachment-info"><strong title="${esc(file.name)}">${esc(file.name)}</strong>
          <small>${esc(sizeLabel(file.size))}</small></span>
        <button class="ghost mini" type="button" data-attach-remove="${index}"
          ${busy ? "disabled" : ""} aria-label="移除 ${esc(file.name)}">移除</button>
      </div>`).join("") : `<div class="mail-attachment-empty">还没有附件。点击「添加附件」，选择电脑或手机上的文件。</div>`;
    progress.hidden = !busy;
    choose.disabled = busy;
    save.disabled = busy;
  };
  list.addEventListener("click", (event) => {
    const button = event.target.closest("[data-attach-remove]");
    if (!button || busy) return;
    items.splice(Number(button.dataset.attachRemove), 1);
    render();
  });
  choose.addEventListener("click", () => input.click());
  input.addEventListener("change", async () => {
    const selected = [...(input.files || [])];
    input.value = "";
    if (!selected.length || busy) return;
    busy = true; render();
    try {
      for (const file of selected) {
        if (file.size <= 0 || file.size > 20 * 1024 * 1024) {
          throw new Error(`${file.name} 大小不符合要求（1 B–20 MB）`);
        }
        progress.textContent = `正在上传 ${file.name}…`;
        const uploaded = await api("/api/email-attachments/upload", {
          method: "POST",
          headers: { "Content-Type": "application/octet-stream", "X-Filename": encodeURIComponent(file.name) },
          body: file,
        });
        const row = { path: uploaded.path, name: uploaded.name, size: uploaded.size_bytes };
        const duplicate = items.findIndex((x) => x.name === row.name);
        if (duplicate >= 0) items.splice(duplicate, 1, row);
        else items.push(row);
      }
      toast(`已添加 ${selected.length} 个附件，保存草稿后生效`, "ok");
    } catch (error) {
      toast("附件上传失败：" + error.message, "bad");
    } finally {
      busy = false; render();
    }
  });
  render();
  return { values: () => items.map((x) => x.path), isBusy: () => busy };
}

// CC 地址编辑器：逐个添加并以标签展示，保存时仍按标准逗号格式写入 CRM。
function ccEditorMarkup(id) {
  return `<div class="cc-editor" id="${id}">
    <div class="cc-tags" data-cc-tags></div>
    <div class="cc-quick" aria-label="常用抄送邮箱">
      <span>常用：</span>
      <button type="button" class="mini ghost" data-cc-quick="iris@lanjingchemical.com">+ Iris</button>
    </div>
    <div class="cc-add-row">
      <input type="email" data-cc-input placeholder="输入一个邮箱，例如 colleague@company.com">
      <button type="button" class="mini ghost" data-cc-add>添加</button>
    </div>
    <div class="hint cc-hint">每次输入一个邮箱后点“添加”或按 Enter。也可一次粘贴多个地址，用逗号、分号、空格或换行分隔。</div>
  </div>`;
}

function bindCcEditor(id, initialValue) {
  const root = $("#" + id);
  const input = $("[data-cc-input]", root);
  const tags = $("[data-cc-tags]", root);
  let values = [];
  const split = (raw) => String(raw || "").split(/[\s,;，；]+/).map((x) => x.trim()).filter(Boolean);
  const valid = (value) => /^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(value);

  function render() {
    tags.innerHTML = values.length
      ? values.map((value, index) => `<span class="cc-tag">${esc(value)}<button type="button" aria-label="移除 ${esc(value)}" data-cc-remove="${index}">×</button></span>`).join("")
      : `<span class="cc-empty">未添加抄送邮箱</span>`;
    $$('[data-cc-remove]', tags).forEach((button) => button.addEventListener("click", () => {
      values.splice(Number(button.dataset.ccRemove), 1);
      render();
    }));
  }

  function add(raw, showError = true) {
    const candidates = split(raw);
    const invalid = candidates.filter((value) => !valid(value));
    const usable = candidates.filter(valid);
    usable.forEach((value) => {
      if (!values.some((existing) => existing.toLowerCase() === value.toLowerCase())) values.push(value);
    });
    if (invalid.length && showError) toast("邮箱格式不正确：" + invalid.join("、"), "bad");
    if (usable.length) input.value = "";
    render();
    return invalid.length === 0;
  }

  add(initialValue, false);
  $$('[data-cc-quick]', root).forEach((button) => button.addEventListener("click", () => add(button.dataset.ccQuick)));
  $("[data-cc-add]", root).addEventListener("click", () => add(input.value));
  input.addEventListener("keydown", (event) => {
    if (event.key === "Enter" || event.key === "," || event.key === ";") {
      event.preventDefault();
      add(input.value);
    }
  });
  input.addEventListener("paste", () => setTimeout(() => {
    if (/[\s,;，；]/.test(input.value.trim())) add(input.value);
  }, 0));

  return {
    value() {
      if (input.value.trim() && !add(input.value)) throw new Error("请修正 CC 邮箱格式");
      return values.join(", ") || null;
    },
  };
}

// 正文超过阈值 → 首页只显示前 N 字预览，「查看详细」在弹框里看全文
// （邮件正文 / WhatsApp 原文 / 待办备注往往很长，平铺会把时间线挤爆）
const CLAMP_CHARS = 240, CLAMP_LINES = 4;
const isLongText = (t) => t.length > CLAMP_CHARS || t.split("\n").length > CLAMP_LINES;
const PREVIEW_CHARS = 160;

// 全文放内存注册表，不塞进 DOM 属性（避免超长/转义问题）
let DETAIL_SEQ = 0;
const DETAIL_STORE = new Map();
function detailButton(text, title, meta) {
  const t = String(text || "");
  const id = "D" + (++DETAIL_SEQ);
  DETAIL_STORE.set(id, { text: t, title: title || "详细内容", meta: (meta || []).filter(Boolean) });
  return `<button class="mini detail-btn" type="button" data-detail="${id}">查看详细 · ${t.length} 字</button>`;
}
const previewOf = (t) => String(t || "").slice(0, PREVIEW_CHARS).replace(/\s+$/, "") + "…";

// 事件正文（邮件 / WhatsApp 原文）
function msgBlock(e) {
  const t = String(e.body || "");
  if (!isLongText(t)) return `<div class="text">${esc(t)}</div>`;
  const meta = [];
  if (e.occurred_at_bj) meta.push("时间：" + e.occurred_at_bj +
    (e.occurred_at_local ? `（当地 ${String(e.occurred_at_local).slice(0, 16)}）` : ""));
  if (e.subject) meta.push("主题：" + e.subject);
  if (e.contact_name || e.contact_email) meta.push("联系人：" + [e.contact_name, e.contact_email].filter(Boolean).join(" "));
  const isManual = String(e.source || "").startsWith("signed_manual_private:")
    || String(e.source || "").startsWith("signed_manual_public:");
  const title = isManual ? "人工登记的消息正文（未经平台核验）"
    : `${CH[e.channel] || e.channel || "消息"} · ${e.direction === "in" ? "客户原文" : "我方原文"}`;
  return `<div class="text msg"><div class="msg-preview">${esc(previewOf(t))}</div>${detailButton(t, title, meta)}</div>`;
}

// 待办备注 / 后续计划正文
function noteBlock(text) {
  const t = String(text || "");
  if (!isLongText(t)) return `<div class="who">${esc(t)}</div>`;
  return `<div class="who msg"><div class="msg-preview">${esc(previewOf(t))}</div>${detailButton(t, "待办 · 原文", null)}</div>`;
}

// 点「查看详细」→ 弹框展示全文
function openDetailModal(id, anchor) {
  const d = DETAIL_STORE.get(id);
  if (!d) return;
  const modal = $("#modal");
  // Detail modals use a stable top position on mobile. Following the tapped
  // row made long timeline/task entries open too low on small screens.
  modal.style.removeProperty("--detail-anchor-y");
  modal.className = "modal detail-modal";
  $("#modal").innerHTML = `
    <div class="modal-card detail-card">
      <h3>${esc(d.title)}</h3>
      ${d.meta.length ? `<div class="detail-meta">${d.meta.map((m) => `<div>${esc(m)}</div>`).join("")}</div>` : ""}
      <div class="detail-body">${linkifyText(d.text)}</div>
      <div class="modal-actions">
        <button id="d_copy" class="ghost">复制原文</button>
        <button id="d_close" class="primary">关闭</button>
      </div>
    </div>`;
  $("#d_copy").addEventListener("click", () => copy(d.text));
  $("#d_close").addEventListener("click", closeModal);
}

const CH = { email: "邮件", whatsapp: "WhatsApp", phone: "电话", linkedin: "LinkedIn", web_form: "官网表单", wechat: "微信", other: "其他" };
const CH_OPTS = ["email", "whatsapp", "phone", "linkedin", "web_form", "wechat", "other"];
// taxonomy 拉取前的兜底（与 server/taxonomy.py 一致）
let TAX = {
  statuses: ["待背调", "背调中", "背调完成，待发送确认", "已发邮件", "已发WhatsApp", "已双渠道发送",
    "已回复", "样品/报价中", "暂停", "无效联系人", "不再开发"],
  event_types: ["准备", "首轮开发", "跟进", "客户回复", "询价", "报价", "寄样", "资料发送",
    "退信", "转介", "自动回复", "状态变更", "其他"],
  intents: ["询价", "索样", "要资料", "技术交流", "转介", "拒绝", "自动回复", "休假中", "无关推销", "其他"],
  stop_development_reasons: ["行业不匹配", "重复客户", "无业务相关性", "明确拒绝", "无采购需求", "联系人无效", "竞争对手/同行", "合规/风险限制", "其他"],
  non_effective_intents: ["自动回复", "休假中", "无关推销"],
  verify_results: ["待核验", "通过", "无MX", "语法非法", "退信", "封禁"],
  phase_of: {},
  stage_of: {},
};

let currentView = "customers";
let currentId = null, currentContacts = [], currentCustomer = null, currentChanges = [], currentTasks = [], currentEmails = [], currentQuotes = [], currentOpportunities = [];
let currentSignedActorId = null; // read from the authenticated session; never inferred from customer ownership
let currentTimelineEvents = [];
let currentEngagementByEvent = new Map(); // signed owner read model, keyed by exact CRM event id
let approvalItems = [];
let parallelResearchItems = [];
let waApprovalItems = [];
// In-flight immediate sends live outside the approval-card DOM: a rerender
// must not reopen the Send button or silently lose transport feedback.
const immediateSendOps = new Map();
let approvalFocus = null; // { channel: 'email'|'whatsapp', id, sourceTaskId }; only navigates/highlights; never dispatches.
let p1RetryContext = null; // { channel, id, taskId, verificationId }; backend revalidates before any retry.
let p1HistoryPreset = null;
let uiPulseTimer = null;
let uiPulseSnapshot = null;
const UI_PULSE_MS = 30000;
const CRM_BROWSER_TITLE = document.title;

async function syncAppBadge(value) {
  const count = Math.max(0, Number(value || 0));
  try {
    if (count > 0 && typeof navigator.setAppBadge === "function") {
      await navigator.setAppBadge(count);
      return;
    }
    if (count === 0 && typeof navigator.clearAppBadge === "function") {
      await navigator.clearAppBadge();
    }
  } catch (_) {
    // Badge support is optional; never let it affect CRM operation.
  }
}

function updateApprovalIndicator(value) {
  // Use the same read-only pulse count as the navbar, including Email and WA.
  // Excluded held, approved, scheduled and sent items are filtered by the API.
  const n = Math.max(0, Number(value || 0));
  const browserTitle = n ? `(${n}) ${CRM_BROWSER_TITLE}` : CRM_BROWSER_TITLE;
  if (document.title !== browserTitle) document.title = browserTitle;
  const dot = $("#approvalDot");
  if (dot) {
    const nextClass = "dot" + (n ? " on" : "");
    if (dot.className !== nextClass) dot.className = nextClass;
    dot.title = n ? `${n} 条消息等待审批` : "没有待审批消息";
  }
  const count = $("#approvalPulseCount");
  if (count) {
    const label = n > 99 ? "99+" : String(n || "");
    if (count.textContent !== label) count.textContent = label;
    const nextClass = "tab-count" + (n ? " on" : "");
    if (count.className !== nextClass) count.className = nextClass;
    count.title = dot?.title || "";
  }
}

function applyUiPulseIndicators(pulse) {
  const p = pulse || {};
  updateApprovalIndicator((p.approvals || {}).count || 0);
  syncAppBadge(p.badge_count || 0);
  const setDot = (selector, n, onTitle, offTitle) => {
    const d = $(selector); if (!d) return;
    const count = Math.max(0, Number(n || 0));
    const cls = "dot" + (count ? " on" : "");
    if (d.className !== cls) d.className = cls;
    d.title = count ? onTitle(count) : offTitle;
  };
  setDot("#notificationDot", p.notifications_unread, n => `${n} 条未读系统消息`, "没有未读系统消息");
  setDot("#waInboxDot", p.wa_unmatched_count, n => `${n} 条 WhatsApp 消息待关联`, "没有待关联 WhatsApp 消息");
  if (p.ai_reply_pending_count !== undefined)
    updateAiAnswerIndicator(p.ai_reply_pending_count,lastOrdinaryTodayCount);
}

function hideApprovalLiveNotice() {
  const el = $("#approvalLiveNotice");
  if (!el) return;
  if (el._approvalSwipeTimer) clearTimeout(el._approvalSwipeTimer);
  el._approvalSwipeTimer = null;
  el.hidden = true;
  el.style.transition = "";
  el.style.transform = "";
  el.style.opacity = "";
}

function bindApprovalLiveNoticeSwipe(el) {
  if (!el || el.dataset.swipeBound === "1") return;
  el.dataset.swipeBound = "1";

  let tracking = false;
  let horizontal = false;
  let startX = 0;
  let startY = 0;
  let deltaX = 0;
  let suppressClickUntil = 0;

  const reset = () => {
    tracking = false;
    horizontal = false;
    deltaX = 0;
    el.style.transition = "transform 160ms ease-out, opacity 160ms ease-out";
    el.style.transform = "translateX(0)";
    el.style.opacity = "1";
    if (el._approvalSwipeTimer) clearTimeout(el._approvalSwipeTimer);
    el._approvalSwipeTimer = setTimeout(() => {
      if (!el.hidden) {
        el.style.transition = "";
        el.style.transform = "";
        el.style.opacity = "";
      }
      el._approvalSwipeTimer = null;
    }, 170);
  };

  const dismiss = (direction) => {
    tracking = false;
    horizontal = false;
    const distance = Math.max(window.innerWidth, el.offsetWidth * 1.25);
    el.style.transition = "transform 180ms ease-out, opacity 180ms ease-out";
    el.style.transform = "translateX(" + (direction * distance) + "px)";
    el.style.opacity = "0";
    if (el._approvalSwipeTimer) clearTimeout(el._approvalSwipeTimer);
    el._approvalSwipeTimer = setTimeout(() => {
      el.hidden = true;
      el.style.transition = "";
      el.style.transform = "";
      el.style.opacity = "";
      el._approvalSwipeTimer = null;
    }, 190);
  };

  el.addEventListener("touchstart", (ev) => {
    if (el.hidden || ev.touches.length !== 1) return;
    const touch = ev.touches[0];
    tracking = true;
    horizontal = false;
    deltaX = 0;
    startX = touch.clientX;
    startY = touch.clientY;
    if (el._approvalSwipeTimer) clearTimeout(el._approvalSwipeTimer);
    el._approvalSwipeTimer = null;
    el.style.transition = "none";
  }, { passive: true });

  el.addEventListener("touchmove", (ev) => {
    if (!tracking || ev.touches.length !== 1) return;
    const touch = ev.touches[0];
    deltaX = touch.clientX - startX;
    const deltaY = touch.clientY - startY;
    const absX = Math.abs(deltaX);
    const absY = Math.abs(deltaY);

    if (!horizontal) {
      if (absY > 8 && absY > absX) {
        tracking = false;
        el.style.transition = "";
        return;
      }
      if (absX < 8 || absX <= absY * 1.15) return;
      horizontal = true;
    }

    ev.preventDefault();
    const width = Math.max(1, el.offsetWidth);
    el.style.transform = "translateX(" + deltaX + "px)";
    el.style.opacity = String(Math.max(0.35, 1 - (absX / width) * 0.75));
  }, { passive: false });

  el.addEventListener("touchend", () => {
    if (!tracking) return;
    const didSwipe = horizontal;
    const width = Math.max(1, el.offsetWidth);
    const threshold = Math.min(120, Math.max(64, width * 0.2));
    if (didSwipe) suppressClickUntil = Date.now() + 350;
    if (didSwipe && Math.abs(deltaX) >= threshold) {
      dismiss(deltaX < 0 ? -1 : 1);
    } else {
      reset();
    }
  }, { passive: true });

  el.addEventListener("touchcancel", reset, { passive: true });
  el.addEventListener("click", (ev) => {
    if (Date.now() >= suppressClickUntil) return;
    ev.preventDefault();
    ev.stopImmediatePropagation();
  }, true);
}

function showApprovalLiveNotice(delta, total) {
  let el = $("#approvalLiveNotice");
  if (!el) {
    el = document.createElement("div");
    el.id = "approvalLiveNotice";
    el.className = "approval-live-notice";
    document.body.appendChild(el);
    bindApprovalLiveNoticeSwipe(el);
  }
  if (el._approvalSwipeTimer) clearTimeout(el._approvalSwipeTimer);
  el._approvalSwipeTimer = null;
  el.style.transition = "";
  el.style.transform = "";
  el.style.opacity = "";
  const added = Math.max(1, Number(delta || 1));
  el.innerHTML = `<span>新增 <b>${added}</b> 条待审批消息 · 当前共 ${Number(total || 0)} 条</span><button class="mini primary" type="button">查看</button>`;
  el.hidden = false;
  el.querySelector("button").addEventListener("click", async () => {
    hideApprovalLiveNotice();
    if (currentView === "approvals") await renderApprovals({ preservePosition: true });
    else setView("approvals");
  }, { once: true });
}

async function refreshVisibleApprovalsIfIdle({ initial, approvalChanged, transportChanged }) {
  // Background counts and the visible approval cards must not drift apart.
  // Never interrupt an expanded email, an edit modal, or a user action.
  if (initial || (!approvalChanged && !transportChanged)
      || currentView !== "approvals" || document.hidden || approvalsRenderBusy
      || $("#approvalsBody")?.querySelector("details[open]")
      || $("#modal")?.classList.contains("show")) return false;
  await renderApprovals({ preservePosition: true });
  return true;
}

async function pollUiPulse({ initial = false } = {}) {
  try {
    const pulse = await api("/api/ui-pulse");
    const next = pulse.approvals || {};
    const previous = uiPulseSnapshot?.approvals || null;
    const transport = pulse.email_transport || null;
    const oldTransport = uiPulseSnapshot?.email_transport || null;
    applyUiPulseIndicators(pulse);
    const approvalChanged = !!(previous && next.version !== previous.version);
    const transportChanged = !!(transport && oldTransport
      && transport.version !== oldTransport.version);
    uiPulseSnapshot = pulse;
    // Recover failed Today reads only after a successful authenticated heartbeat.
    recoverTodayOnPulse();
    // New drafts, approval decisions and SMTP results can all change the
    // visible queue. Refresh it when idle, not only on SMTP transport changes.
    const refreshed = await refreshVisibleApprovalsIfIdle({
      initial, approvalChanged, transportChanged,
    });
    if (!initial && approvalChanged && !refreshed
        && Number(next.count || 0) > Number(previous?.count || 0)) {
      showApprovalLiveNotice(Number(next.count || 0) - Number(previous.count || 0), next.count || 0);
    }
  } catch (e) {
    // Heartbeat failure is intentionally silent: it must never interrupt the active page.
  } finally {
    clearTimeout(uiPulseTimer);
    uiPulseTimer = setTimeout(() => pollUiPulse(), UI_PULSE_MS);
  }
}

function startUiPulse() {
  clearTimeout(uiPulseTimer);
  pollUiPulse({ initial: true });
  // A background tab can have throttled timers. Refresh the count on return.
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) void pollUiPulse({ initial: true });
  });
}

// ============================================================ 可分享深链接
const ROUTE_VIEW_ALIASES = { discovery: "prospects" };
let routeRestoring = false;
function routeViewName(v) { return ROUTE_VIEW_ALIASES[v] || v || "today"; }
function publicRouteView(v) { return v === "prospects" ? "discovery" : v; }
function routeParams() { return new URLSearchParams(location.search); }
function updateRoute(v, ids = {}, mode = "push") {
  if (routeRestoring) return;
  const url = new URL(location.href);
  url.search = "";
  url.searchParams.set("view", publicRouteView(v));
  ["customer", "email", "prospect", "opportunity"].forEach((k) => { if (ids[k]) url.searchParams.set(k, ids[k]); });
  url.hash = "#" + v;
  const fn = mode === "replace" ? "replaceState" : "pushState";
  history[fn]({ view: v, ...ids }, "", url);
}
function clearRecordRoute(v, mode = "push") { updateRoute(v, {}, mode); }
async function restoreRoute() {
  const p = routeParams();
  const requested = routeViewName(p.get("view") || location.hash.slice(1) || "today");
  const v = $("#view-" + requested) ? requested : "today";
  routeRestoring = true;
  try {
    setView(v, { history: false,
                  renderProspects: !(v === "prospects" && p.get("prospect")),
                  renderHeld: !(v === "held" && p.get("email")) });
    if (v === "customers" && p.get("customer")) {
      await ensureCustomerListLoaded();
      await selectCustomer(p.get("customer"), { history: false, opportunityId: p.get("opportunity") });
    } else if (v === "approvals" && p.get("email")) {
      approvalFocus = { channel: "email", id: p.get("email"), sourceTaskId: null };
      await renderApprovals({ preservePosition: false });
    } else if (v === "held" && p.get("email")) {
      await renderHeldEmails({ focusId: p.get("email") });
    } else if (v === "prospects" && p.get("prospect")) {
      const prospectId=p.get("prospect");
      await renderProspects({focusId:prospectId});
      focusProspectTarget(prospectId, { history: false, instant: true });
    }
  } catch (e) {
    toast("深链接定位失败：" + e.message, "bad");
  } finally {
    routeRestoring = false;
  }
}

// ============================================================ 视图切换
function setView(v, opts = {}) {
  if (v === "agentlog" && currentSignedActorId !== "usr_alex") v = "today";
  const sameView = currentView === v && $("#view-" + v)?.classList.contains("active");
  if (sameView && opts.force !== true) {
    if (opts.history !== false && !routeRestoring) clearRecordRoute(v);
    return;
  }
  if (v !== "approvals") p1RetryContext = null;
  currentView = v;
  $$(".tab").forEach((b) => b.classList.toggle("active", b.dataset.view === v));
  $$(".view").forEach((m) => m.classList.toggle("active", m.id === "view-" + v));
  if (opts.history !== false && !routeRestoring) clearRecordRoute(v);
  if (v === "today") renderToday();
  if (v === "agentlog") renderAgentLog();
  if (v === "knowledge") renderKnowledge();
  if (v === "customers") ensureCustomerListLoaded();
  if (v === "prospects" && opts.renderProspects !== false) renderProspects();
  if (v === "promotion-ledger" && typeof renderPromotionLedger === "function") renderPromotionLedger();
  if (v === "customs-radar" && typeof renderCustomsRadar === "function") renderCustomsRadar();
  if (v === "notifications") renderNotifications();
  if (v === "attention") renderAttention();
  if (v === "approvals") renderApprovals();
  if (v === "held" && opts.renderHeld !== false) renderHeldEmails();
  if (v === "wa-inbox") renderWaInbox();
  if (v === "board") renderBoard();
  if (v === "tools") renderTool(currentTool);
  if (v === "search") setTimeout(() => $("#sq").focus(), 50);
}

// ============================================================ 顶部统计
// Reuse today's freshly loaded owner-scoped counts on the Today view,
// instead of launching an identical expensive workbench summary request.
let todayHeaderSnapshot=null;
function applyTodayHeaderCounts(counts) {
  if (!counts) return;
  const a=$("#actionableCount");
  if (a) a.textContent=counts.actionable_customers ?? "—";
}
async function loadStats() {
  try {
    const s = await api("/api/stats");
    $("#stats").innerHTML = `
      <span class="stat-item"><span class="stat-label">客户</span><b>${s.customers}</b></span>
      <span class="stat-item"><span class="stat-label">排除</span><b>${s.excluded}</b></span>
      <span class="stat-item"><span class="stat-label">事件</span><b>${s.events}</b></span>
      <span class="stat-item"><span class="stat-label">回复</span><b>${s.inbound}</b></span>
      <span class="stat-item" id="p1Stat" title="点击查看 P1 风险历史"><span class="stat-label">P1</span><b>${(s.p1 || {}).open || 0}</b></span>
      <span class="stat-item"><span class="stat-label">需处理</span><b id="actionableCount">—</b></span>`;
    const p1s = $("#p1Stat");
    if (p1s) p1s.addEventListener("click", () => { currentTool = "p1-history"; p1HistoryPreset = { status: "open" }; setView("tools"); });
    const nd = $("#notificationDot");
    const nn = Number(s.notifications_unread || 0);
    if (nd) {
      nd.className = "dot" + (nn ? " on" : "");
      nd.title = nn ? `${nn} 条未读系统消息` : "没有未读系统消息";
    }
  } catch (e) { $("#stats").textContent = ""; }
  if (currentView==="today") {
    if (currentSignedActorId && todayHeaderSnapshot?.actor===currentSignedActorId
        && Date.now()-todayHeaderSnapshot.at<60000) {
      applyTodayHeaderCounts(todayHeaderSnapshot.counts);
    }
    // renderTodayContent updates this count as soon as its real read returns.
    // The lightweight UI pulse below supplies the AI reply indicator.
  } else {
    try {
      const [w, clarification] = await Promise.all([
        api("/api/workbench?compact=1&summary=1"),
        api("/api/ai-reply/clarifications").catch(() => null),
      ]);
      const n = Number(w.counts.reply_pending || 0) + Number(w.counts.overdue || 0) + Number(w.counts.due_today || 0);
      applyTodayHeaderCounts(w.counts);
      if (clarification) updateAiAnswerIndicator(clarification?.counts?.pending ?? clarification?.items?.length ?? 0, n);
    } catch (e) {}
  }
  try {
    const pulse = await api("/api/ui-pulse");
    applyUiPulseIndicators(pulse);
  } catch (e) {}
  try {
    const attn = await api("/api/attention-center?limit=500");
    const n = Number((attn.counts || {}).total || 0), d = $("#attentionDot");
    if (d) {
      d.className = "dot" + (n ? " on" : "");
      d.title = n ? `${n} 条异常待处理` : "当前没有异常待处理";
    }
  } catch (e) {}
}

// ============================================================ WhatsApp 未关联消息
async function renderWaInbox(){
  const body=$("#waInboxBody"); if(!body)return; body.innerHTML='<div class="empty">加载 WhatsApp 消息…</div>';
  const r=await guard(()=>api("/api/whatsapp-inbound?limit=200")); const rows=r.items||[];
  const pending=rows.filter(x=>["unmatched","ambiguous"].includes(x.match_status));
  body.innerHTML=`<div class="notification-head"><div><h2>WhatsApp 消息归属</h2><div class="faint">只读入站消息。唯一精确号码匹配会自动写入时间线；未匹配或有歧义的消息只暂存，人工确认前不会入时间线，也不会产生任何发送任务。</div></div><span class="pill ${pending.length?"warn":"ok"}">待关联 ${pending.length}</span></div>
  <div class="notification-list">${pending.length?pending.map(x=>`<div class="notification-card"><div class="notification-top"><div><div class="notification-title">+${esc(x.phone_e164)}</div><div class="notification-meta">${esc(x.timestamp_text||"")} · ${esc(x.message_type||"text")}</div></div><span class="pill warn">${esc(x.match_status)}</span></div><div class="notification-body">${esc(x.body||x.attachment_name||"（无文本）")}</div><div class="wa-candidates" data-wa-candidates="${esc(x.id)}"><span class="faint">正在查找 CRM 候选…</span></div><div class="notification-actions wa-match-actions"><input data-wa-contact-search="${esc(x.id)}" placeholder="搜索客户 / 联系人 / 电话 / 邮箱" autocomplete="off"/><select data-wa-contact-select="${esc(x.id)}"><option value="">先搜索联系人…</option></select><button class="mini primary" data-wa-confirm="${esc(x.id)}">确认归属</button></div></div>`).join(""):'<div class="empty">暂无待关联 WhatsApp 消息</div>'}</div>`;
  await Promise.all($$("[data-wa-candidates]",body).map(async box=>{ try{ const r=await api(`/api/whatsapp-inbound/${box.dataset.waCandidates}/candidates?limit=5`), items=r.items||[]; box.innerHTML=items.length?`<div class="faint">候选（仅供人工确认）：</div>${items.map(k=>`<button class="mini ghost wa-candidate" data-contact="${esc(k.contact_id)}" data-inbound="${esc(box.dataset.waCandidates)}">${esc(k.customer_name)} · ${esc(k.contact_name||k.contact_id)} · ${esc((k.candidate_reasons||[]).join(' / '))}</button>`).join(' ')}`:'<span class="faint">CRM 暂无号码相似候选，请手动搜索。</span>'; }catch(e){box.innerHTML='<span class="faint">候选加载失败，可手动搜索。</span>';} }));
  $$(".wa-candidate",body).forEach(b=>b.addEventListener("click",async()=>{ const id=b.dataset.inbound, cid=b.dataset.contact; const sel=body.querySelector(`[data-wa-contact-select="${id}"]`); const input=body.querySelector(`[data-wa-contact-search="${id}"]`); if(input) input.value=cid; const r=await api(`/api/whatsapp-inbound/contact-options?q=${encodeURIComponent(cid)}&limit=5`); sel.innerHTML='<option value="">选择联系人…</option>'+(r.items||[]).map(k=>`<option value="${esc(k.contact_id)}" ${k.contact_id===cid?'selected':''}>${esc(k.customer_name)} · ${esc(k.contact_name||k.contact_id)}${k.role?' · '+esc(k.role):''}</option>`).join(''); }));
  $$("[data-wa-contact-search]",body).forEach(input=>{ let timer; const id=input.dataset.waContactSearch; const sel=body.querySelector(`[data-wa-contact-select="${id}"]`); const search=async()=>{ const q=input.value.trim(); if(q.length<2){sel.innerHTML='<option value="">至少输入 2 个字符…</option>';return;} const r=await guard(()=>api(`/api/whatsapp-inbound/contact-options?q=${encodeURIComponent(q)}&limit=30`)); const items=r.items||[]; sel.innerHTML='<option value="">选择联系人…</option>'+items.map(k=>`<option value="${esc(k.contact_id)}">${esc(k.customer_name)} · ${esc(k.contact_name||k.contact_id)}${k.role?' · '+esc(k.role):''}${k.whatsapp?' · WA '+esc(k.whatsapp):(k.phone?' · '+esc(k.phone):'')}</option>`).join(''); }; input.addEventListener('input',()=>{clearTimeout(timer);timer=setTimeout(search,250);}); });
  $$("[data-wa-confirm]",body).forEach(b=>b.addEventListener("click",async()=>{ const id=b.dataset.waConfirm; const sel=body.querySelector(`[data-wa-contact-select="${id}"]`); const cid=(sel?.value||"").trim(); const label=sel?.selectedOptions?.[0]?.textContent||cid; if(!cid){toast("请先搜索并选择 CRM 联系人","bad");return;} if(!confirm(`确认将该 WhatsApp 身份绑定到：\n${label}？\n\n系统会校验号码冲突后，把该号码的入站消息写入对应客户时间线。`))return; await guard(()=>post(`/api/whatsapp-inbound/${id}/confirm`,{contact_id:cid}),"WhatsApp 身份已确认"); await renderWaInbox(); await loadStats(); }));
}

// ============================================================ 站内消息
async function renderNotifications() {
  const body = $("#notificationsBody");
  if (!body) return;
  const r = await guard(() => api("/api/notifications?limit=150"));
  const rows = r.items || [];
  const counts = r.counts || {};
  const unread = Number(counts.unread || 0);
  const open = Number(counts.open || 0);

  body.innerHTML = `
    <div class="notification-head">
      <div>
        <h2>系统消息</h2>
        <div class="faint">退信、AI Agent 调用失败/安全拦截、旧回复草稿失效、发送取消失败等需要关注的系统事件会保存在这里，不依赖临时弹窗。</div>
      </div>
      <div class="row-flex">
        <span class="pill ${unread ? "warn" : "ok"}">未读 ${unread}</span>
        <span class="pill ${open ? "bad" : "ok"}">待处理 ${open}</span>
        ${unread ? '<button class="ghost" id="notificationReadAll">全部已读</button>' : ""}
      </div>
    </div>
    <div class="notification-list">
      ${rows.length ? rows.map((x) => {
        const level = ["error", "warning", "info"].includes(x.severity) ? x.severity : "info";
        const state = x.is_resolved ? '<span class="pill ok">已恢复</span>' : '<span class="pill warn">待处理</span>';
        const customer = x.customer_id
          ? `<button class="mini" data-notice-customer="${esc(x.customer_id)}">${esc(x.customer_name || x.customer_id)}</button>`
          : "";
        return `<div class="notification-card ${level} ${x.is_read ? "" : "unread"}">
          <div class="notification-top">
            <div>
              <div class="notification-title">${esc(x.title || "系统消息")}</div>
              <div class="notification-meta">${esc(String(x.last_occurred_at || x.created_at || "").slice(0, 19))}
                ${Number(x.occurrence_count || 1) > 1 ? ` · 已发生 ${Number(x.occurrence_count)} 次` : ""}
              </div>
            </div>
            <div class="row-flex">
              ${state}
              ${x.is_read ? '<span class="pill st">已读</span>' : '<span class="pill bad">未读</span>'}
            </div>
          </div>
          <div class="notification-body">${esc(x.body || "")}</div>
          <div class="notification-actions">
            ${customer}
          ${!x.is_resolved && String(x.dedupe_key || "").startsWith("reply-clarification:") ? `<button class="mini primary" data-ai-clarification-customer="${esc(x.customer_id)}">回答 AI</button>` : ""}
            ${x.is_read ? "" : `<button class="mini primary" data-notice-read="${esc(x.id)}">标为已读</button>`}
          </div>
        </div>`;
      }).join("") : '<div class="empty">暂无系统消息</div>'}
    </div>`;

  const all = $("#notificationReadAll");
  if (all) all.addEventListener("click", async () => {
    await guard(() => post("/api/notifications/read-all", {}), "已全部标为已读");
    await renderNotifications();
    await loadStats();
  });
  $$("[data-notice-read]", body).forEach((b) => b.addEventListener("click", async () => {
    await guard(() => post(`/api/notifications/${b.dataset.noticeRead}/read`, {}), "已标为已读");
    await renderNotifications();
    await loadStats();
  }));
  $$("[data-notice-customer]", body).forEach((b) => b.addEventListener("click", () => {
    openCustomerFromAnywhere(b.dataset.noticeCustomer);
  }));
}


function p1VerificationLabel(v) {
  return ({pending:"待核验",confirmed_sent:"已确认发送",confirmed_not_sent:"已确认未发送",cancel_confirmed:"取消已确认",conflict:"证据冲突"})[v] || v || "尚无核验记录";
}

function p1ChainLabel(v) {
  return ({unverified:"尚未核验",verified:"已核验，尚未重排",retry_linked:"已进入安全重排链路",waiting_result:"已安全重排，等待最终结果",retry_failed:"安全重排再次失败",completed_sent:"最终已发送并闭环",completed_cancelled:"最终已取消并闭环",final_unknown:"最终状态待确认",unknown:"链路未知"})[v] || v || "链路未知";
}

function p1RiskLabel(v) {
  return ({
    send_result_unconfirmed:"发送结果未确认",
    transport_result_uncertain:"传输结果未确认",
    cancel_unconfirmed:"取消未确认",
    cancel_failed_notification:"取消失败",
    state_conflict_sent_vs_unsent:"状态冲突：已有发送证据",
    state_conflict_sent_vs_failed:"状态冲突：发送成功但标记失败",
    high_risk_transport:"高风险传输异常",
    awaiting_not_sent_verification:"等待确认是否未发送",
    confirmed_not_sent_retry_review:"已确认未发送，等待安全重排审查",
  })[v] || v || "未分类高风险";
}

function p1ChainHtml(c) {
  if (!c) return "";
  const steps = [];
  (c.verifications || []).forEach(v => steps.push(`<div class="faint">✓ 核验 ${esc(v.id)} · ${esc(p1VerificationLabel(v.conclusion))} · ${esc(v.checked_at || '')}</div>`));
  if (c.provenance) steps.push(`<div class="faint">→ 安全重排已关联 · ${esc(c.provenance.verification_id || '')} · ${esc(c.provenance.linked_at || '')}</div>`);
  if (c.provenance && !c.final_result) steps.push(`<div class="faint">… 当前发送状态：${esc(c.outbox_status || '等待同步')}</div>`);
  if (c.final_result) steps.push(`<div class="faint">● 最终结果：${esc(c.final_result.status || '')}${c.final_result.event_id ? ` · CRM Event ${esc(c.final_result.event_id)}` : ''} · ${esc(c.final_result.changed_at || '')}</div>`);
  const cls = c.phase === "retry_failed" ? "error" : (c.phase === "completed_sent" || c.phase === "completed_cancelled" ? "" : "warning");
  return `<div class="notification-card ${cls}"><div class="notification-top"><b>P1 闭环状态</b><span class="pill st">${esc(p1ChainLabel(c.phase))}</span></div><div class="notification-body">${esc(c.issue_key || '')} · task ${esc(c.task_status || '')}</div>${c.risk_code ? `<div class="faint"><b>风险类型：</b>${esc(p1RiskLabel(c.risk_code))}${c.risk_reason ? ` · ${esc(c.risk_reason)}` : ''}</div>` : ''}${steps.join('')}</div>`;
}

async function openP1Verification(taskId, prefill = null) {
  const [r, dres, cres] = await Promise.all([
    guard(() => api(`/api/tasks/${encodeURIComponent(taskId)}/p1-verifications`)),
    guard(() => api(`/api/tasks/${encodeURIComponent(taskId)}/p1-disposition`)),
    guard(() => api(`/api/tasks/${encodeURIComponent(taskId)}/p1-chain`)),
  ]);
  if (!r || !dres || !cres) return;
  const rows = r.items || [], disp = dres.disposition || {}, chain = cres.chain || {};
  const latest = rows[0] || null;
  const needsUserResolution = !!(latest && ["pending","conflict"].includes(latest.conclusion));
  const history = rows.length ? rows.map(v => `<div class="notification-card ${v.conclusion === 'conflict' ? 'error' : 'warning'}"><div class="notification-top"><b>${esc(p1VerificationLabel(v.conclusion))}</b><span class="faint">${esc(v.checked_at || '')} · ${esc(v.checked_by || '')}</span></div><div class="notification-body">${v.email_mcp_state ? `Email MCP: ${esc(v.email_mcp_state)} · ` : ''}${v.smtp_status ? `SMTP: ${esc(v.smtp_status)} · ` : ''}${v.bridge_state ? `Bridge: ${esc(v.bridge_state)} · ` : ''}${v.extension_status ? `Extension: ${esc(v.extension_status)} · ` : ''}${v.message_id ? `Message-ID: ${esc(v.message_id)} · ` : ''}${v.crm_event_id ? `CRM Event: ${esc(v.crm_event_id)}` : ''}</div>${v.note ? `<div class="faint">${esc(v.note)}</div>` : ''}</div>`).join('') : '<div class="empty">尚无结构化核验记录</div>';
  $("#modal").className = "modal";
  $("#modal").innerHTML = `<div class="modal-card"><h3>P1 高风险异常 · 核验</h3><div class="faint" style="margin-bottom:10px">${esc(taskId)} · 记录证据不会批准、重试、排程、取消或发送。</div>${p1ChainHtml(chain)}${needsUserResolution ? `<div class="notification-card error" style="margin-bottom:12px"><div class="notification-top"><b>需要你确认发送结果</b><span class="pill bad">${esc(p1VerificationLabel(latest.conclusion))}</span></div><div class="notification-body">自动核验仍不能唯一判断是否真实发送。系统现在保持 fail-closed，不会自动重发。</div><div class="faint">“已发送”只回写 CRM/时间线并关闭重复发送风险；“未发送”只形成安全重排凭据，不会自动重排或发送。</div><div class="modal-actions"><button id="p1vUserSent" class="primary">我确认已发送</button><button id="p1vUserNotSent" class="ghost">我确认未发送</button></div></div>` : ''}<div class="card ${disp.level === 'danger' ? 'error' : ''}" style="margin-bottom:12px"><div class="row-flex"><h4>安全处置建议</h4><span class="pill ${disp.level === 'danger' ? 'bad' : 'st'}">${esc(disp.action || 'verify')}</span></div><b>${esc(disp.title || '继续核验')}</b><div class="faint" style="margin-top:6px">${esc(disp.detail || '')}</div>${disp.can_enter_retry_review ? `<div class="faint" style="margin-top:6px">注意：这里只说明“可以进入检查”，不会自动重排或发送。</div><div class="modal-actions"><button id="p1vRetryReview" class="primary">进入安全重排检查</button></div>` : ''}</div><div class="card" style="margin-bottom:12px"><div class="row-flex"><h4>新增核验记录</h4><button id="p1vProbe" class="mini">自动读取当前状态</button></div><div class="faint" id="p1vProbeState" style="margin-bottom:8px">尚未读取传输端；自动读取只会预填，不会保存结论。</div><label>结论<select id="p1vConclusion"><option value="pending">待核验</option><option value="confirmed_sent">确认已发送</option><option value="confirmed_not_sent">确认未发送</option><option value="cancel_confirmed">取消已确认</option><option value="conflict">证据冲突</option></select></label><div class="grid2"><label>Email MCP 状态<input id="p1vEmailMcp" placeholder="sent / cancelled / not_found ..."></label><label>SMTP 状态<input id="p1vSmtp" placeholder="sent / failed ..."></label><label>Message-ID<input id="p1vMsgId" placeholder="可选"></label><label>CRM Event ID<input id="p1vEvent" placeholder="EVT-..."></label><label>Bridge 状态<input id="p1vBridge" placeholder="sent / cancelled / failed ..."></label><label>Extension 状态<input id="p1vExt" placeholder="sent / cancelled / failed ..."></label></div><label>补充证据 / 说明<textarea id="p1vNote" rows="3" placeholder="写清楚查了什么，以及为什么得出这个结论"></textarea></label><div class="faint" id="p1vHint">确认已发送必须提供至少一项 sent 证据；确认未发送必须提供可核查的传输端证据；取消已确认必须有 cancelled 证据。</div><div class="modal-actions"><button id="p1vSave" class="primary">保存核验记录</button></div></div><h4>历史核验</h4>${history}<div class="modal-actions"><button id="p1vclose" class="ghost">关闭</button></div></div>`;
  const value = id => ($(id).value || "").trim() || null;
  let pendingEvidence = null;
  if (prefill) {
    const putPrefill = (id, v) => { if (v != null && v !== "") $(id).value = v; };
    putPrefill("#p1vConclusion", prefill.conclusion || "pending");
    putPrefill("#p1vBridge", prefill.bridge_state); putPrefill("#p1vExt", prefill.extension_status);
    putPrefill("#p1vEvent", prefill.crm_event_id); putPrefill("#p1vNote", prefill.note);
    pendingEvidence = prefill.evidence || null;
    $("#p1vProbeState").textContent = "已从完整只读核验预填证据。请人工检查结论和说明后，再点击“保存核验记录”；当前尚未写入 P1。";
  }
  const userSentBtn = $("#p1vUserSent");
  if (userSentBtn) userSentBtn.addEventListener("click", () => {
    openBeijingTimePicker({
      title: "确认实际发送时间",
      subtitle: `${taskId} · 这里只回写真实发送时间，不会再次发送`,
      current: beijingDateTimeInput(new Date()),
      confirmText: "继续确认",
      quickPresets: false,
      onCancel: () => openP1Verification(taskId),
      onConfirm: async (normalized) => {
        const note = prompt("请填写你确认已发送的依据", "已人工核对 Sent/WhatsApp Web，确认本次真实发出") || "";
        if (!confirm("确认本次实际已经发送？\\n\\n本操作不会再次发送，只会补齐 CRM 发送状态/时间线并关闭重复发送风险。")) {
          await openP1Verification(taskId);
          return;
        }
        const resolved = await guard(() => post(`/api/tasks/${encodeURIComponent(taskId)}/p1-user-resolution`, {
          outcome: "sent", sent_at: normalized, note,
        }), "已确认发送，CRM 已安全收口");
        if (!resolved) return;
        closeModal();
        if (currentView === "attention") await renderAttention();
        if (currentView === "today") await renderToday();
        await loadStats();
      },
    });
  });
  const userNotSentBtn = $("#p1vUserNotSent");
  if (userNotSentBtn) userNotSentBtn.addEventListener("click", async () => {
    const note = prompt("请填写你确认未发送的依据", "已人工核对传输端/发送记录，确认本次未发送") || "";
    if (!confirm("确认本次实际没有发送？\\n\\n本操作不会取消、重排或发送消息，只会记录 confirmed_not_sent，并交给现有安全重排门禁继续判断。")) return;
    const resolved = await guard(() => post(`/api/tasks/${encodeURIComponent(taskId)}/p1-user-resolution`, {
      outcome: "not_sent", note,
    }), "已确认未发送；未执行重排或发送");
    if (!resolved) return;
    closeModal();
    if (currentView === "attention") await renderAttention();
    if (currentView === "today") await renderToday();
    await loadStats();
    await openP1Verification(taskId);
  });

  const retryBtn = $("#p1vRetryReview");
  if (retryBtn) retryBtn.addEventListener("click", async () => {
    approvalFocus = { channel: disp.source_kind, id: disp.source_ref_id, sourceTaskId: taskId };
    p1RetryContext = { channel: disp.source_kind, id: disp.source_ref_id, taskId, verificationId: (disp.latest_verification || {}).id || null };
    closeModal();
    setView("approvals");
  });
  $("#p1vProbe").addEventListener("click", async () => {
    const got = await guard(() => api(`/api/tasks/${encodeURIComponent(taskId)}/p1-probe`));
    if (!got) return;
    const p = got.probe || {};
    const put = (id, v) => { if (v != null && v !== "") $(id).value = v; };
    put("#p1vEmailMcp", p.email_mcp_state); put("#p1vSmtp", p.smtp_status); put("#p1vMsgId", p.message_id);
    put("#p1vEvent", p.crm_event_id); put("#p1vBridge", p.bridge_state); put("#p1vExt", p.extension_status);
    if (p.suggested_conclusion) $("#p1vConclusion").value = p.suggested_conclusion;
    const parts = [`自动读取建议：${p1VerificationLabel(p.suggested_conclusion)}`];
    if (p.transport_error) parts.push(`传输端：${p.transport_error}`);
    else parts.push("已读取当前 CRM + 传输端状态");
    $("#p1vProbeState").textContent = parts.join(" · ") + "。请人工确认后再保存。";
    const snapshot = JSON.stringify(p.evidence || {}, null, 2);
    $("#p1vNote").value = [$("#p1vNote").value.trim(), `自动读取快照：${snapshot}`].filter(Boolean).join("\n");
  });
  $("#p1vSave").addEventListener("click", async () => {
    const payload = { conclusion: $("#p1vConclusion").value, email_mcp_state: value("#p1vEmailMcp"), smtp_status: value("#p1vSmtp"), message_id: value("#p1vMsgId"), crm_event_id: value("#p1vEvent"), bridge_state: value("#p1vBridge"), extension_status: value("#p1vExt"), evidence: pendingEvidence, note: value("#p1vNote"), checked_by: "web" };
    const saved = await guard(() => post(`/api/tasks/${encodeURIComponent(taskId)}/p1-verifications`, payload), "P1 核验证据已记录");
    if (!saved) return;
    closeModal();
    if (currentView === "attention") await renderAttention();
    if (currentView === "today") await renderToday();
    await loadStats();
    await openP1Verification(taskId);
  });
  $("#p1vclose").addEventListener("click", closeModal);
}

async function renderAttention() {
  const body = $("#attentionBody"); if (!body) return;
  const r = await guard(() => api("/api/attention-center?limit=250")); const rows = r.items || [];
  const groups = []; rows.forEach(x => { let g=groups.find(v=>v.name===x.priority_group); if(!g){g={name:x.priority_group||"其他异常",items:[]};groups.push(g);} g.items.push(x); });
  const card = x => `<div class="notification-card ${x.severity === "error" ? "error" : "warning"}"><div class="notification-top"><div><div class="notification-title">${esc(x.title || "异常")}</div><div class="notification-meta">P${esc(x.priority || "-")} · ${esc(x.kind || "")} · ${esc(x.ref_id || "")} · ${esc(String(x.updated_at || "").slice(0,19))}</div></div><span class="pill warn">${esc(x.status || "待处理")}</span></div><div class="notification-body">${esc(x.detail || "")}</div><div class="faint"><b>为什么还在这里：</b>${esc(x.why_open || "")}</div><div class="faint"><b>下一步：</b>${esc(x.next_step || "")}</div><div class="faint"><b>何时自动消失：</b>${esc(x.resolves_when || "")}</div>${x.p1_risk_code ? `<div class="faint"><b>P1 风险类型：</b>${esc(p1RiskLabel(x.p1_risk_code))}${x.p1_risk_reason ? ` · ${esc(x.p1_risk_reason)}` : ''}</div>` : ''}${x.p1_waiting_final ? '<div class="faint"><b>P1：已安全重排，正在等待真实最终结果；此时不会自动关闭。</b></div>' : ''}${x.latest_verification ? `<div class="faint">最近核验：${esc(p1VerificationLabel(x.latest_verification.conclusion))} · ${esc(x.latest_verification.checked_at || '')} · ${esc(x.latest_verification.checked_by || '')}</div>` : (x.p1_task_id ? '<div class="faint">最近核验：尚无结构化记录</div>' : '')}<div class="faint">建议：${esc(x.kind === "identity" ? "到 WA消息核对号码和联系人，只有唯一身份确认后才能导入 CRM" : x.kind === "email" ? "先核对退信/发送结果；确认未送达后再决定是否更换邮箱或重新审批发送" : x.kind === "whatsapp" ? "先核对 WhatsApp Web/Bridge 实际状态；确认未发送且批准版本有效时才安全重排" : "核对最新客户回复和旧草稿/取消结果，不要沿用失效上下文")}</div><div class="notification-actions">${x.customer_id ? `<button class="mini" data-attn-customer="${esc(x.customer_id)}">${esc(x.customer_name || x.customer_id)}</button>` : ""}${x.kind === "identity" ? `<button class="mini primary" data-attn-wa="1">去 WA消息处理</button>` : ""}${["email","whatsapp","stale_reply_draft","whatsapp_cancel_failed"].includes(x.kind) ? `<button class="mini" data-attn-approval="1">去待审批/发送状态</button>` : ""}${x.kind === "email" && x.can_acknowledge ? `<button class="mini primary" data-attn-ack-bounce="${esc(x.ref_id)}">退信已核对，收口此异常</button>` : ""}${x.kind === "whatsapp" ? `<button class="mini primary" data-attn-wa-probe="${esc(x.ref_id)}" data-attn-wa-probe-task="${esc(x.p1_task_id || '')}">完整只读核验</button>` : ""}${x.p1_task_id ? (x.requires_user_confirmation ? `<button class="mini primary" data-p1verify="${esc(x.p1_task_id)}">需要你确认发送结果</button>` : `<button class="mini" data-p1verify="${esc(x.p1_task_id)}">核验记录</button>`) : ""}</div></div>`;
  body.innerHTML = `<div class="notification-head"><div><h2>异常处理中心</h2><div class="faint">按风险优先级排序：先处理可能重复发送/取消未确认，再处理发送失败与退信，最后处理身份匹配。</div></div><span class="pill ${rows.length ? "bad" : "ok"}">待处理 ${rows.length}</span></div>${groups.length ? groups.map(g=>`<section class="attention-group"><div class="row-flex"><h3>${esc(g.name)}</h3><span class="pill st">${g.items.length}</span></div><div class="notification-list">${g.items.map(card).join("")}</div></section>`).join("") : '<div class="empty">当前没有集中异常项</div>'}`;
  $$("[data-attn-customer]", body).forEach(b => b.addEventListener("click", () => openCustomerFromAnywhere(b.dataset.attnCustomer)));
  $$("[data-attn-wa]", body).forEach(b => b.addEventListener("click", () => setView("wa-inbox")));
  $$("[data-attn-approval]", body).forEach(b => b.addEventListener("click", () => setView("approvals")));
  $$("[data-attn-ack-bounce]", body).forEach(b => b.addEventListener("click", async () => { if (!confirm("确认已经核对该永久退信？\n\n这只会把它从异常待处理队列收口；退信记录、禁发状态和审计历史都会保留。")) return; await guard(() => post(`/api/attention-center/email/${b.dataset.attnAckBounce}/acknowledge-bounce`, {}), "退信异常已收口，历史证据仍保留"); await renderAttention(); await loadStats(); }));
  $$("[data-attn-wa-probe]", body).forEach(b => b.addEventListener("click", async () => {
    const id=b.dataset.attnWaProbe, p1TaskId=(b.dataset.attnWaProbeTask||'').trim();
    const quick=await guard(()=>api(`/api/attention-center/whatsapp/${encodeURIComponent(id)}/probe`)); if(!quick)return;
    const qp=quick.probe||{}, ev=(qp.sent_evidence||[]).join(' · ') || '无';
    $("#modal").className="modal";
    $("#modal").innerHTML=`<div class="modal-card"><h3>WhatsApp 完整只读核验 · ${esc(id)}</h3><div class="notification-card"><div class="notification-body"><b>CRM:</b> ${esc(qp.crm_status||'—')}<br><b>Bridge:</b> ${esc(qp.bridge_state||'—')}<br><b>Extension:</b> ${esc(qp.extension_status||'—')}<br><b>sent_event_id:</b> ${esc(qp.sent_event_id||'—')}<br><b>当前 sent 证据:</b> ${esc(ev)}</div></div><div id="waWebProbeState" class="card"><b>WhatsApp Web：</b>准备启动只读历史核验…<div class="faint">可能在 WhatsApp Web 中切换到目标会话，但不会发送、重试或改排程。</div></div><div class="modal-actions"><button id="waProbeClose" class="ghost">关闭</button></div></div>`;
    $("#waProbeClose").addEventListener("click",closeModal);
    const started=await guard(()=>post(`/api/attention-center/whatsapp/${encodeURIComponent(id)}/web-probe`,{})); if(!started)return;
    const jobId=started.job_id, stateBox=$("#waWebProbeState");
    if(!jobId){ if(stateBox)stateBox.innerHTML='<b>WhatsApp Web：</b>未取得核验任务 ID'; return; }
    let finalProbe=null;
    for(let i=0;i<80;i++){
      await new Promise(resolve=>setTimeout(resolve,1000));
      const current=await guard(()=>api(`/api/attention-center/whatsapp/${encodeURIComponent(id)}/web-probe/${encodeURIComponent(jobId)}`));
      if(!current)break;
      const p=current.probe||{};
      if(stateBox) stateBox.innerHTML=`<b>WhatsApp Web：</b>${esc(p.job_state==='pending'?'正在读取目标会话…':p.job_state||'未知状态')}<div class="faint">结论：${esc(p.conclusion_label||'仍不确定')}</div>`;
      if(p.job_state!=='pending'){ finalProbe=p; break; }
    }
    if(!finalProbe){ if(stateBox)stateBox.innerHTML='<b>WhatsApp Web：</b>等待超时，当前仍不确定。请稍后重新核验；不要重发。'; return; }
    const p=finalProbe, t=p.transport||{}, w=p.web||{}, matches=w.exact_outbound_matches||[];
    const cls=p.conclusion==='confirmed_sent'?'warning':p.conclusion==='confirmed_not_sent'?'':'error';
    if(stateBox) stateBox.className=`notification-card ${cls}`;
    if(stateBox) stateBox.innerHTML=`<div class="notification-top"><b>${esc(p.conclusion_label||'仍不确定')}</b><span class="pill st">证据链</span></div><div class="notification-body"><b>CRM:</b> ${esc(t.crm_status||'—')} · <b>Bridge:</b> ${esc(t.bridge_state||'—')} · <b>Extension:</b> ${esc(t.extension_status||'—')}<br><b>WhatsApp Web 完整读取:</b> ${w.clean_complete_read?'是':'否'} · <b>本轮读取消息:</b> ${esc(w.fresh_message_count??0)} · <b>精确 outbound 命中:</b> ${matches.length}</div><div class="faint">${(p.reasons||[]).map(esc).join('；')}</div>${matches.length?`<div class="faint">可见消息时间：${matches.map(m=>esc(m.timestamp_text||'未知')).join('、')}</div>`:''}<div class="faint"><b>${p.conclusion==='confirmed_sent'?'已有发送证据，禁止重发。':p.conclusion==='confirmed_not_sent'?'当前证据支持“未发送”；若要重排仍必须走现有安全重排与审批门禁。':'证据不足，保持 fail-closed，不要重发。'}</b></div>${p1TaskId?'<div class="modal-actions"><button id="waProbeToP1" class="primary">填入 P1 核验表单</button></div>':'<div class="faint">当前异常尚未绑定 P1 task，因此不会写入结构化 P1 核验。</div>'}`;
    const toP1=$("#waProbeToP1");
    if(toP1) toP1.addEventListener("click", async()=>{
      const evidence={source:"attention_complete_whatsapp_probe",outbox_id:id,history_job_id:p.job_id,conclusion:p.conclusion,transport:{crm_status:t.crm_status,bridge_state:t.bridge_state,extension_status:t.extension_status,sent_event_id:t.sent_event_id,has_sent_evidence:t.has_sent_evidence},web:{job_state:w.job_state,clean_complete_read:w.clean_complete_read,fresh_message_count:w.fresh_message_count,exact_outbound_matches:matches.map(m=>({message_key:m.message_key,timestamp_text:m.timestamp_text,synced_at:m.synced_at}))},reasons:p.reasons||[]};
      const note=[`完整只读核验建议：${p.conclusion_label||'仍不确定'}`, ...(p.reasons||[]), `WhatsApp Web 完整读取=${w.clean_complete_read?'是':'否'}；本轮消息=${w.fresh_message_count??0}；精确 outbound 命中=${matches.length}`].join("\n");
      const conclusion=p.conclusion==='confirmed_sent'?'confirmed_sent':p.conclusion==='confirmed_not_sent'?'confirmed_not_sent':'pending';
      closeModal();
      await openP1Verification(p1TaskId,{conclusion,bridge_state:t.bridge_state,extension_status:t.extension_status,crm_event_id:t.sent_event_id,evidence,note});
    });
  }));
  const dot = $("#attentionDot");
  if (dot) {
    dot.className = "dot" + (rows.length ? " on" : "");
    dot.title = rows.length ? `${rows.length} 条异常待处理` : "当前没有异常待处理";
  }
  $$("[data-p1verify]", body).forEach(b => b.addEventListener("click", () => openP1Verification(b.dataset.p1verify)));
}

// ============================================================ 手机访问地址
function luokeArchiveLink(c, legacy) {
  const source = String(c?.source_ref || "");
  if (!/^LUOKE:CUS-[0-9]+$/.test(source) && !legacy?.has_legacy_history) return "";
  return `<button class="mini ghost" id="btnOpenLuokeArchive" type="button">查看洛可客户信息</button>`;
}
// Original Luoke customer details are rendered inline in the EXISTING
// Lanjing customer pane. This is display-only and never offers a send/edit action.
function luokeArchivePanel(c, legacy) {
  if (!luokeArchiveLink(c, legacy)) return "";
  return `<details class="sect luoke-inline-panel" id="luokeInlinePanel">
    <summary>洛可历史客户信息 · 只读 <span class="faint">展开查看原客户资料、全部存档互动与通信</span></summary>
    <div id="luokeArchiveBody" class="luoke-history-body"><div class="faint">展开后从洛可只读档案读取，不会改动澜晶客户。</div></div>
  </details>`;
}

function renderLuokeFullArchive(p) {
  if (!p?.read_only || p.historical_source !== "LUOKE" || !p.full_history)
    throw new Error("只读历史数据格式不正确");
  const d = p.full_history, identity = d.customer || {};
  const val = value => value === undefined || value === null || value === "" ? "—" : String(value);
  const field = (label, value) => `<div class="luoke-fact"><span class="faint">${esc(label)}</span><b>${esc(val(value))}</b></div>`;
  const text = value => value ? `<pre class="luoke-original-text">${esc(value)}</pre>` : "";
  const lines = items => (items || []).filter(Boolean).map(x => esc(String(x))).join(" · ");
  const list = (title, key, renderer, expanded = false) => {
    const rows = Array.isArray(d[key]) ? d[key] : [];
    return `<details class="luoke-history-group" ${expanded ? "open" : ""}>
      <summary>${esc(title)} · ${rows.length} 条</summary>
      <div class="luoke-history-list">${rows.length ? rows.map(renderer).join("") : '<div class="faint">本次可用快照中没有相关记录</div>'}</div>
    </details>`;
  };
  const record = (title, info, body, meta = "") =>
    `<details class="luoke-history-record">
      <summary><b>${esc(val(title))}</b><span class="faint">${esc(info || "")}</span></summary>
      ${meta ? `<div class="faint">${esc(meta)}</div>` : ""}
      ${text(body)}
    </details>`;
  const customerFields = [
    ["洛可客户编号", p.legacy_customer_id], ["公司名称", identity.name],
    ["曾用名/别名", identity.aliases], ["官网", identity.domain],
    ["国家", identity.country], ["地区", identity.region],
    ["客户类型", identity.customer_type], ["行业匹配", identity.size_match],
    ["原客户状态", identity.status], ["原负责人", identity.owner],
    ["原优先级", identity.priority], ["原评分", identity.score],
    ["原分组", identity.group_name], ["原来源", identity.source_primary],
    ["原排除原因", identity.exclude_reason], ["原合并目标", identity.merged_into],
    ["首次触达", identity.first_touch_at], ["最后互动", identity.last_touch_at],
    ["建立时间", identity.created_at], ["最后更新", identity.updated_at],
  ];
  const limitations = p.history_warning
    ? `<div class="alert warn"><b>历史备份不完整：</b>${esc(p.history_warning)}</div>` : "";
  const merge = p.archive_merge_target ? `<div class="alert warn">洛可旧档合并至：${esc(p.archive_merge_target.name || p.archive_merge_target.legacy_customer_id)}。此关联不改变澜晶客户关系。</div>` : "";
  const restrictions = (p.luoke_contact_restrictions || []).map(x =>
    `<div class="luoke-history-item">${lines([x.severity, x.channel, x.reason])}</div>`).join("");
  return `
    <div class="luoke-history-source"><b>Qingdao Luoke Chemical · 历史只读档案</b>
      <span class="faint">来源：${esc(p.legacy_customer_id)} · 对应澜晶 ${esc(p.lanjing_customer_id || "")} · 不代表澜晶已联系</span></div>
    ${limitations}${merge}
    ${p.knowledge_projection_warning ? `<div class="alert warn">${esc(p.knowledge_projection_warning)}</div>` : ""}
    <div class="section-title">洛可原客户资料</div>
    <div class="luoke-facts">${customerFields.map(([label, value]) => field(label, value)).join("")}</div>
    ${identity.notes ? `<div class="luoke-history-notes"><b>原客户备注</b>${text(identity.notes)}</div>` : ""}
    <details class="luoke-history-group" ${identity.profile_md ? "open" : ""}>
      <summary>洛可原始背调资料 ${identity.profile_md ? "· " + identity.profile_md.length + " 字" : ""}</summary>
      ${identity.profile_md ? `<div class="md">${mdHtml(identity.profile_md)}</div>` : '<div class="faint">备份中未保存背调正文</div>'}
    </details>
    ${restrictions ? `<details class="luoke-history-group"><summary>历史联系限制 · ${(p.luoke_contact_restrictions || []).length} 条</summary>${restrictions}</details>` : ""}
    ${list("历史联系人", "contacts", x =>
       `<div class="luoke-history-item"><b>${esc(x.name || "未记录姓名")}</b>
       <span class="faint">${lines([x.role, x.role_class, x.level])}</span>
       <div>${lines([x.email, x.phone, x.whatsapp])}</div>
       ${x.notes ? text(x.notes) : ""}
       ${x.is_do_not_send ? '<div class="alert warn">洛可历史禁联联系人（只读）</div>' : ""}
       </div>`, true)}
    ${list("历史互动时间线（含邮件／WhatsApp 事件）", "events", x =>
       record(lines([x.occurred_at_bj, x.channel, x.direction, x.event_type]),
         x.subject || x.summary || x.id, x.body,
         lines([x.summary, x.outcome, x.related_products, x.source])), true)}
    ${list("历史客户任务／跟进计划", "tasks", x =>
       record(x.action || x.id, lines([x.due_date, x.status, x.kind]),
         x.note, lines([x.priority, x.done_at ? "完成：" + x.done_at : ""])))}
    ${list("历史报价", "quotes", x =>
       record(x.product_code || x.product_name || x.id,
         lines([x.price, x.currency, x.unit, x.qty, x.incoterm, x.created_at]),
         x.note, lines([x.moq, x.packing, x.destination, x.valid_until])))}
    ${list("洛可邮件发件箱（包含未发草稿状态）", "email_outbox", x =>
       record(x.subject || x.id,
         lines([x.sent_at || x.send_at_beijing || x.created_at, x.status, x.to_addr]),
         x.body_text, lines([x.cc, x.smtp_status, x.archive_status, x.attachments_json, x.error])))}
    ${list("洛可收到的邮件", "email_inbound", x =>
       record(x.subject || x.id,
         lines([x.received_at_bj, x.from_addr, x.kind]),
         x.body_text, lines([x.to_json, x.cc_json, x.match_status, x.attachments_json])))}
    ${list("洛可 WhatsApp 发件箱", "whatsapp_outbox", x =>
       record(x.recipient_name || x.phone_e164 || x.id,
         lines([x.executed_at || x.scheduled_at || x.created_at, x.status, x.approval_status]),
         x.message))}
    ${list("洛可 WhatsApp 收件箱", "whatsapp_inbound", x =>
       record(x.phone_e164 || x.id,
         lines([x.timestamp_text || x.created_at, x.direction, x.message_type]),
         x.body, lines([x.match_status, x.attachment_name])))}
    <div class="faint luoke-history-foot">这里只展示该历史编号在当前可用快照中的原始业务记录；不包括未匹配至此客户的独立邮箱或 WhatsApp 对话。所有字段不可编辑，也不产生新任务、报价、邮件或发信授权。</div>`;
}

function bindLuokeArchiveInline(id) {
  const panel = document.querySelector("#luokeInlinePanel");
  if (!panel) return;
  const load = async () => {
    if (panel.dataset.loaded === "1" || panel.dataset.loaded === "loading") return;
    panel.dataset.loaded = "loading";
    const body = panel.querySelector("#luokeArchiveBody");
    if (body) body.innerHTML = '<div class="faint">正在读取洛可历史客户资料…</div>';
    try {
      const p = await api(`/api/lanjing/accounts/${encodeURIComponent(id)}/luoke-archive?full=true`);
      if (currentId !== id || !document.contains(panel)) return;
      if (body) body.innerHTML = renderLuokeFullArchive(p);
      panel.dataset.loaded = "1";
    } catch (e) {
      panel.dataset.loaded = "";
      if (body) body.innerHTML = `<div class="alert bad">洛可历史记录读取失败：${esc(e.message)}。关闭后重新展开即可重试。</div>`;
    }
  };
  panel.addEventListener("toggle", () => { if (panel.open) void load(); });
  document.querySelector("#btnOpenLuokeArchive")?.addEventListener("click", () => {
    panel.open = true;
    panel.scrollIntoView({ behavior: "smooth", block: "start" });
    void load();
  });
}

async function loadAccess() {
  const chip = $("#accessChip");
  try {
    const a = await api("/api/access");
    const urls = a.urls || [];
    if (!urls.length) return;                     // 只监听本机时不显示
    chip.textContent = "手机访问 " + urls[0];
    chip.title = (a.authentication_required ? "点击复制。在手机浏览器打开并登录 CRM。" : "点击复制。同一 Wi-Fi 下手机浏览器打开即可。") +
      (urls.length > 1 ? " 其他地址：" + urls.slice(1).join("、") : "");
    chip.classList.add("on");
    chip.addEventListener("click", () => copy(urls[0]));
  } catch (e) { /* 老版本后端没有这个接口，静默跳过 */ }
}

/* ============================================================
 * 待审批邮件集中页
 * ============================================================ */
function approvalSourceHtml(m) {
  const initialMeta = (m.ai_metadata && typeof m.ai_metadata === "object") ? m.ai_metadata : {};
  const risks = initialMeta.quote_preparation_policy ? parseList(initialMeta.draft_review_warnings) : []
    .concat(parseList(m.ai_risk_flags))
    .concat(parseList(m.followup_risk_flags))
    .concat(parseList(initialMeta.risk_flags))
    .concat(parseList(initialMeta.draft_review_warnings));
  const labels = {
    legacy_template: "原始历史草稿",
    ai_initial_outreach: "AI 个性化首轮开发",
    semi_auto_followup: "半自动跟进",
    ai_reply: "AI 客户回复建议",
    task: "关联待办草稿",
    manual: "人工/Agent 草稿",
  };
  const pieces = [`来源：${labels[m.source_kind] || m.source_kind || "草稿"}`];
  if (initialMeta.quote_preparation_policy) pieces.push("报价先准备、人工再审核；背调/国家提示不阻止生成草稿，不代表已获发送许可。");
  if (m.task_id) pieces.push(`来源待办：${m.task_id}${m.task_action ? ` · ${m.task_action}` : ""}${m.task_due_date ? ` · ${m.task_due_date}` : ""}`);
  if (m.followup_generation_id) pieces.push(`跟进生成：${m.followup_generation_id}${m.followup_task_id ? ` · 待办 ${m.followup_task_id}` : ""}${m.followup_anchor_at ? ` · 锚点 ${m.followup_anchor_at}` : ""}`);
  if (m.ai_analysis_id) pieces.push(`AI分析：${m.ai_analysis_id}${m.ai_analysis_status ? ` · ${m.ai_analysis_status}` : ""}`);
  if (m.reply_assist_id) pieces.push(`WA回复辅助：${m.reply_assist_id}${m.reply_assist_status ? ` · ${m.reply_assist_status}` : ""}`);
  if (m.followup_summary) pieces.push(`跟进摘要：${m.followup_summary}`);
  if (m.ai_summary) pieces.push(`AI摘要：${m.ai_summary}`);
  if (m.reply_assist_summary) pieces.push(`AI摘要：${m.reply_assist_summary}`);
  if (m.reply_assist_next_step) pieces.push(`建议下一步：${m.reply_assist_next_step}`);
  if (m.followup_block_reason) pieces.push(`阻止原因：${m.followup_block_reason}`);
  if (["codex","http"].includes(String(m.ai_provider || "").toLowerCase())
      && String(m.ai_prompt_version || "").startsWith("initial-outreach")) {
    pieces.push(`AI生成：${m.ai_provider}${m.ai_model ? " · " + m.ai_model : ""} · ${m.ai_prompt_version}`);
    if (initialMeta.draft_strategy) pieces.push(`开发策略：${initialMeta.draft_strategy}`);
    if (initialMeta.summary) pieces.push(`AI摘要：${initialMeta.summary}`);
    const focus = parseList(initialMeta.focus_products);
    if (focus.length) pieces.push(`重点产品：${focus.join(" · ")}`);
    const basis = parseList(initialMeta.personalization_basis);
    if (basis.length) pieces.push(`个性化依据：${basis.join("；")}`);
    if (initialMeta.workflow === "selected_legacy_first_touch_v1") {
      pieces.push(`历史参考：洛可 ${initialMeta.legacy_customer_id || ""}；澜晶新供应商介绍，使用 ${initialMeta.catalog_count || 0} 个产品的当前目录`);
      for (const product of initialMeta.allowed_products || []) {
        if (!focus.includes(product.code)) continue;
        const refs = (product.evidence_refs || []).slice(0, 2).map(r =>
          [r.evidence_id, r.observed_at].filter(Boolean).join(" · "));
        if (refs.length) pieces.push(`产品依据 ${product.code}：${refs.join("；")}`);
      }
    }
    if (Number.isFinite(Number(initialMeta.confidence))) pieces.push(`AI置信度：${Number(initialMeta.confidence).toFixed(2)}`);
  }
  return `<div class="ac-source">${pieces.map((x) => `<div>${esc(x)}</div>`).join("")}
    ${risks.length ? `<div class="alert warn" style="margin-top:6px">${initialMeta.quote_preparation_policy ? "审核提醒：" : "风险："}${risks.map(esc).join(" · ")}</div>` : ""}
  </div>`;
}

function approvalAttachmentHtml(m) {
  const audit = m.attachment_audit || {};
  const details = Array.isArray(audit.details) ? audit.details : [];
  const errors = Array.isArray(audit.errors) ? audit.errors : [];
  const warnings = Array.isArray(audit.warnings) ? audit.warnings : [];
  if (!details.length && !audit.requested) return "";
  const rows = details.map((d) => {
    const meta = [d.product, d.doc_type, d.size_label].filter(Boolean).map(esc).join(" · ");
    const state = d.exists ? `<span class="attach-ok">✓ 文件存在</span>` : `<span class="attach-bad">✗ 文件缺失</span>`;
    const preview = d.exists ? `<a class="attach-preview" href="/api/email-outbox/${encodeURIComponent(m.id)}/attachments/${Number(d.index)}" target="_blank" rel="noopener">预览</a>` : "";
    return `<div class="attach-row"><div class="attach-icon">📎</div><div class="attach-main"><div class="attach-name">${esc(d.name || d.path || "附件")}</div><div class="attach-meta">${meta}${meta ? " · " : ""}${state}</div></div>${preview}</div>`;
  }).join("");
  const requested = audit.requested ? `<div class="attach-request">正文识别到附件需求：${[...(audit.products || []), ...(audit.doc_types || [])].map(esc).join(" · ") || "已声明附件"}</div>` : "";
  const errorHtml = errors.length ? `<div class="alert bad">附件文件不可用：${errors.map(esc).join("；")}</div>` : "";
  const warningHtml = warnings.length ? `<div class="alert warn">附件名称核对提示（不影响审批和发送）：${warnings.map(esc).join("；")}</div>` : "";
  const state = errors.length ? `<span class="pill bad">文件不可用</span>` :
    warnings.length ? `<span class="pill warn">仅供核对</span>` : `<span class="pill ok">已核对</span>`;
  return `<div class="ac-files"><div class="attach-head"><b>附件${details.length ? `（${details.length}）` : ""}</b>${state}</div>${requested}${rows || `<div class="attach-empty">未挂载文件</div>`}${errorHtml}${warningHtml}</div>`;
}

function whatsappApprovalSourceHtml(m) {
  const sourceKind = (m.ai_provider && String(m.ai_prompt_version || "").startsWith("initial-outreach"))
    ? "ai_initial_outreach"
    : (m.reply_assist_id ? "ai_reply" : (m.task_id ? "task" : "manual"));
  return approvalSourceHtml({...m, source_kind: sourceKind});
}

function replyContextPreviewHtml(m) {
  if (!m.reply_context_event_id) return "";
  const raw = String(m.reply_context_body || m.reply_context_summary || "").trim();
  const preview = raw ? (raw.length > 320 ? raw.slice(0, 320) + "…" : raw) : "（该回复没有文本正文）";
  const meta = [
    m.reply_context_channel ? (CH[m.reply_context_channel] || m.reply_context_channel) : "客户回复",
    m.reply_context_occurred_at_bj || "时间未标准化",
    m.reply_context_event_id,
  ].filter(Boolean).join(" · ");
  return `<div style="margin:9px 0;padding:10px;border:1px solid var(--line);border-radius:8px">
    <div class="faint">草稿依据的客户回复 · ${esc(meta)}</div>
    ${m.reply_context_subject ? `<div style="margin-top:4px"><b>${esc(m.reply_context_subject)}</b></div>` : ""}
    <div style="white-space:pre-wrap;margin-top:5px">${esc(preview)}</div>
    ${raw.length > 320 ? detailButton(raw, "草稿依据的客户回复 · 完整正文", [meta]) : ""}
  </div>`;
}

function unsafeLegacyQuotePreview(m) {
  const meta=m.ai_metadata && typeof m.ai_metadata==="object" ? m.ai_metadata : {};
  if (!meta.quote_preparation_policy) return false;
  if (meta.quote_preparation_policy === "lanjing-editable-quote-v3") return false;
  const authored=String(m.body_text || "").split("------------------ Original Message ------------------")[0];
  return /historical\s+(?:calculator\s+)?(?:price\s+)?references?\s+only|form\s+pending\s+verification|not\s+yet\s+confirmed\s+in\s+this\s+draft|USD\s*_{2,}\s*\/\s*(?:kg|mt|ton)/i.test(authored) ||
    !!meta.commercial_blocking ||
    (Array.isArray(meta.quote_missing_prices) && meta.quote_missing_prices.length>0);
}

// Logo data is fetched once from the shared CRM origin in the *parent* page,
// not from sandboxed srcdoc (whose opaque origin cannot use img-src 'self').
// Only the isolated preview receives this data URI. Saved HTML and SMTP
// payloads keep the unchanged, public company-logo HTTPS address.
let emailPreviewLogoPromise = null;
function emailPreviewLocalLogoData() {
  if (!emailPreviewLogoPromise) {
    emailPreviewLogoPromise = fetch("/signature-logo.png", {
      credentials:"same-origin", cache:"force-cache",
    }).then(async response => {
      if (!response.ok || !String(response.headers.get("content-type") || "").includes("image/png")) {
        throw new Error("CRM 官方 Logo 资源无法读取");
      }
      const logoBlob = await response.blob();
      if (!logoBlob.size || logoBlob.size > 150000) throw new Error("Logo 文件大小不符合预期");
      return await new Promise((resolve,reject) => {
        const reader = new FileReader();
        reader.onload = () => resolve(reader.result);
        reader.onerror = () => reject(new Error("Logo 图像编码失败"));
        reader.readAsDataURL(logoBlob);
      });
    }).catch(error => {
      emailPreviewLogoPromise = null;
      throw error;
    });
  }
  return emailPreviewLogoPromise;
}

function emailPreviewDocument(m, localLogoData = "") {
  const html = String(m.body_html || "").trim();
  const text = String(m.body_text || "");
  const body = unsafeLegacyQuotePreview(m)
    ? '<div style="border:1px solid #cc8e29;padding:18px;border-radius:8px;background:#fff7e8">' +
      '<strong>历史报价草稿已被阻止外发</strong><p>该版本包含内部历史参考价、未核实标记或价格空格，不能作为客户邮件。' +
      '原始内容在 CRM 历史记录中保留，待人工确认报价及 REACH 后重新分析生成对外版本。</p></div>'
    : ((html || `<pre class="plain">${esc(text)}</pre>`).replace(
        // Approved + sent HTML remains unchanged. Only the on-screen preview
        // gets the exact, locally fetched PNG as an inline, opaque-safe data
        // URI. Never change third-party image URLs or source email records.
        /(<img\b[^>]{0,1600}\bsrc\s*=\s*["'])https:\/\/lanjingchemical\.com\/template\/default\/images\/brand\/lanjing-email-signature\.png(?=["'])/gi,
        "$1" + (localLogoData || EMAIL_SIGNATURE_LOGO_URL)));
  return `<!doctype html>
<html>
<head>
<meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; img-src 'self' data: https://lanjingchemical.com https://www.lanjingchemical.com; style-src 'unsafe-inline'; font-src 'none'; form-action 'none'; base-uri 'none'">
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>
  html,body{margin:0;padding:0;background:#fff;color:#202124}
  body{padding:22px 24px;font:14px/1.62 Arial,"PingFang SC",sans-serif;overflow-wrap:anywhere}
  .plain{margin:0;white-space:pre-wrap;font:14px/1.62 Arial,"PingFang SC",sans-serif;color:#202124}
  blockquote{margin:16px 0 0 0!important;border-left:2px solid #d0d7de!important;padding-left:12px!important;color:#5f6368}
  a{color:#1967d2;text-decoration:underline}
  img{max-width:100%;height:auto}
  table{max-width:100%;border-collapse:collapse}
</style>
</head>
<body>${body}</body>
</html>`;
}

async function setEmailPreviewFrame(frame, message) {
  if (!frame) return;
  const token = (frame._emailPreviewToken || 0) + 1;
  frame._emailPreviewToken = token;
  let logo = "";
  if (String(message?.body_html || "").includes(EMAIL_SIGNATURE_LOGO_URL)) {
    try { logo = await emailPreviewLocalLogoData(); }
    catch (_) { /* External official logo fallback; status displays failure */ }
  }
  if (frame.isConnected && frame._emailPreviewToken === token) {
    frame.srcdoc = emailPreviewDocument(message, logo);
  }
}

// Keep the saved HTML byte-identical to the approved SMTP payload. Check only
// the company's own logo outside the isolated iframe; never rewrite the
// approved image src or silently embed different bytes.
const EMAIL_SIGNATURE_LOGO_URL = "https://lanjingchemical.com/template/default/images/brand/lanjing-email-signature.png";
function emailPreviewLogoStatus(savedHtml, statusNode) {
  if (!statusNode) return;
  if (!String(savedHtml || "").includes(EMAIL_SIGNATURE_LOGO_URL)) {
    // The preview is for reviewing the email, not inspecting its assets.
    statusNode.textContent = "";
    return;
  }
  statusNode.textContent = "";
  const img = new Image();
  img.onload = () => {
    if (!statusNode.isConnected) return;
    statusNode.textContent = img.naturalWidth > 0
      ? ""
      : "签名图片预览暂不可用，邮件正文未修改。";
  };
  img.onerror = () => {
    if (!statusNode.isConnected) return;
    statusNode.textContent = "签名图片预览暂不可用，邮件正文未修改。";
    const link = document.createElement("a");
    link.href = EMAIL_SIGNATURE_LOGO_URL;
    link.target = "_blank";
    link.rel = "noopener noreferrer";
    link.textContent = "查看官方 Logo 原图";
    statusNode.append(" ", link);
  };
  img.src = "/signature-logo.png";
}

function commercialRequirementReviewHtml(m) {
  const meta = m.ai_metadata && typeof m.ai_metadata === "object" ? m.ai_metadata : {};
  const request = meta.commercial_requirements && typeof meta.commercial_requirements === "object"
    ? meta.commercial_requirements : null;
  if (!request) return "";
  const variants = Array.isArray(request.variants) ? request.variants : [];
  const terms = Array.isArray(request.incoterms) ? request.incoterms : [];
  const missing = Array.isArray(meta.quote_missing_prices) ? meta.quote_missing_prices : [];
  const mismatch = Array.isArray(meta.quote_supplier_mismatches) ? meta.quote_supplier_mismatches : [];
  const gaps = Array.isArray(meta.commercial_coverage_errors) ? meta.commercial_coverage_errors : [];
  const details = [
    variants.length ? "询价形态：" + variants.map(x => [x.product,x.form].filter(Boolean).join(" ")).join("、") : "",
    terms.length ? "贸易条款：" + terms.join(" + ") + (request.destination ? " · " + request.destination : "") : "",
    request.reach_required ? "REACH：需核实 OR、注册号及拟供货链覆盖，不等于已获认证" : "",
    request.incumbent ? "客户现有稳定供应商，但愿评估有竞争力的替代方案" : "",
    missing.length ? "原始待核报价：" + missing.join("、") : "",
    mismatch.length ? "货源冲突：" + mismatch.length + " 个产品形态的 FOB/CIF 历史参考来自不同厂家，不能直接拼接" : "",
    gaps.length ? "正文需求未覆盖：" + gaps.join("；") : "",
  ].filter(Boolean);
  return '<div class="email-preview-section"><div class="email-preview-section-title">商业需求复核 · ' +
    esc(request.version || "source-verified") + '</div>' +
    '<div class="alert warn">此栏为内部复核信息，不会加入客户邮件。' +
    (missing.length || mismatch.length ? " 报价仍有待核实事项，不能视为正式完整报价。" : "") +
    '</div><div class="ac-source">' +
    details.map(x => '<div>' + esc(x) + '</div>').join("") +
    '</div></div>';
}

// Backend restarts can briefly make the authenticated CRM gateway return 502.
// Retry only this read-only detail request, never approval or sending.
async function loadEmailPreviewDraft(emailId) {
  const path = `/api/email-outbox/${encodeURIComponent(emailId)}`;
  const retryDelaysMs = [600, 1600, 3200, 5500, 8000];
  for (let attempt = 0; ; attempt++) {
    try {
      return await api(path, { cache: "no-store" });
    } catch (e) {
      const temporary = [502, 503, 504].includes(Number(e?.status)) || e instanceof TypeError;
      if (!temporary || attempt >= retryDelaysMs.length) throw e;
      toast("CRM 连接暂时中断，正在自动恢复邮件预览…");
      await new Promise((resolve) => setTimeout(resolve, retryDelaysMs[attempt]));
    }
  }
}

function needsFollowupThreadRepair(m) {
  const meta=m?.ai_metadata && typeof m.ai_metadata==="object" ? m.ai_metadata : {};
  return ["draft","awaiting_approval"].includes(m?.status)
    && meta.workflow==="lanjing-four-touch-policy-v1"
    && meta.is_followup===true && !!meta.original_sent_id
    && !meta.historical_referral_recipient_switch
    && !m?.in_reply_to && !m?.reply_to_inbound_id;
}

function needsSupplierSubjectReview(m) {
  const subject = String(m?.subject || "").trim();
  return ["draft", "awaiting_approval"].includes(m?.status)
    && !m?.in_reply_to && !m?.reply_to_inbound_id
    && /\b(?:sourcing|procurement|purchasing|purchase)\s+(?:enquir(?:y|ies)|inquir(?:y|ies)|request)\b/i.test(subject);
}

function emailQualityShadowHtml(report) {
  const score = Number(report?.score);
  const safeScore = Number.isFinite(score) ? String(score) : "—";
  const scores = Array.isArray(report?.score_breakdown) ? report.score_breakdown : [];
  const issues = Array.isArray(report?.issues) ? report.issues : [];
  const products = Array.isArray(report?.product_provenance) ? report.product_provenance : [];
  const safety = Array.isArray(report?.safety_details) && report.safety_details.length
    ? report.safety_details.map(x=>x.label || x.code)
    : (Array.isArray(report?.safety_blockers) ? report.safety_blockers : []);
  const tips = Array.isArray(report?.revision_tips) ? report.revision_tips : [];
  const voiceNotes = Array.isArray(report?.human_voice_quality?.notices)
    ? report.human_voice_quality.notices : [];
  const decision = report?.buyer_product_decision;
  const selected = (decision?.ranking || []).find(x => x.code === decision.primary_product);
  const override = decision?.provider_override || null;
  const providerSources = Array.isArray(decision?.provider_claimed_sources)
    ? decision.provider_claimed_sources : [];
  const safe = (value) => esc(String(value ?? ""));
  const evidence = Array.isArray(selected?.evidence) ? selected.evidence : [];
  const comparisons = Array.isArray(decision?.comparisons) ? decision.comparisons : [];
  const opportunities = Array.isArray(decision?.unconfirmed_opportunities)
    ? decision.unconfirmed_opportunities : [];
  const decisionHtml = decision
    ? '<div style="margin-top:12px"><b>AI 产品推荐依据（生成时快照）</b></div>'
      + '<div><b>邮件实际首推：</b>' + safe(decision.primary_product || "未明确单一型号")
      + (selected ? ' · 初步评分 ' + safe(selected.score) + '/100' : '') + '</div>'
      + (decision.pre_model_primary_product
          ? '<div class="faint">决策引擎初选：' + safe(decision.pre_model_primary_product) + '</div>'
          : '')
      + (override
          ? '<div class="faint">AI 调整理由：' + safe(override.why)
            + '。新增来源为 AI 所报告，尚未独立核验。</div>'
          : (decision.provider_draft_strategy
              ? '<div class="faint">AI 补充选品理由：'
                  + safe(decision.provider_draft_strategy)
                  + '。新增来源需独立核验。</div>'
              : ''))
      + '<div class="faint">为什么选择：' + safe(decision.selection_reason) + '</div>'
      + '<div class="faint">为什么现在：' + safe(decision.why_now) + '</div>'
      + '<div class="faint">正文与推荐：' + safe(
          report?.buyer_product_alignment === "named_in_draft" ? "正文提到推荐型号"
          : report?.buyer_product_alignment === "review_different_angle" ? "正文采用其他产品，请比较依据"
          : "正文可能采用类别而非具体型号，请人工复核") + '</div>'
      + (evidence.length ? '<div style="margin-top:6px"><b>证据及适用边界</b><ul>'
          + evidence.map(e => '<li>' + safe(e.kind) + ' · ' + safe(e.summary)
              + (e.event_date ? ' · ' + safe(e.event_date) : '')
              + (e.source_url ? ' · ' + safe(e.source_url) : '')
              + '<div class="faint">' + safe(e.claim_scope) + '</div></li>').join('')
          + '</ul></div>' : '<div class="faint">没有直接客户产品证据；仅能作条件式推荐。</div>')
      + (comparisons.length ? '<div><b>为什么不是其他产品？</b><ul>'
          + comparisons.map(x => '<li>' + safe(x.code) + ' · '
              + safe(x.why_not_first) + '</li>').join('') + '</ul></div>' : '')
      + (providerSources.length ? '<div><b>AI 新发现的来源（待独立核验）</b><ul>'
          + providerSources.map(x => '<li>' + safe(x.title || x.url)
              + (x.finding ? ' · ' + safe(x.finding) : '')
              + (x.url ? ' · ' + safe(x.url) : '')
              + '</li>').join('') + '</ul></div>' : '')
      + (opportunities.length ? '<div class="faint">相关但未授权供货：'
          + opportunities.map(x => safe(x.code)).join('、') + '；需先确认供应。</div>' : '')
      + '<div class="faint">证据排序仅为建议，不代表客户正在采购，也不影响人工审批及发送门禁。</div>'
    : '<div class="faint" style="margin-top:10px">历史草稿没有冻结的产品决策依据；不会追溯编造。</div>';
  return `
    <div class="faint">影子检查仅帮助人工审核，不能批准、排程、发送或绕过既有安全门禁。</div>
    <div><b>${esc(report?.quality_label || "待人工复核")}</b> · <b>${esc(safeScore)}/100</b>
      · 正文适用阶段 ${esc(report?.copy_scoring_stage || "—")}</div>
    <div class="faint">质量分是启发式建议，不是回复率预测，也不是发信许可。</div>
    ${voiceNotes.length ? `<div style="margin-top:10px"><b>商务英语自然度建议</b></div>
    <ul>${voiceNotes.map(x=>`<li>${esc(x.label || x.code || "")}</li>`).join("")}</ul>
    <div class="faint">这是根据当前开发阶段的软建议，不是关键词禁用或审批拦截。</div>` : ""}
    <div style="display:flex;flex-wrap:wrap;gap:6px;margin-top:8px">${scores.map(x =>
      `<span class="pill">${esc(x.label || x.key || "")} ${esc(x.score)}</span>`).join("")}</div>
    <div style="margin-top:10px"><b>问题与修改建议</b></div>
    ${issues.length
      ? `<ul>${issues.map(x=>`<li>${esc(x.label || x.code || "")}</li>`).join("")}</ul>`
      : '<div class="faint">暂无额外质量修改项；仍需正常人工审批。</div>'}
    ${tips.length ? `<div class="faint">${tips.map(x=>esc(x)).join("；")}</div>` : ""}
    ${safety.length ? `<div class="alert warn">影子安全风险：${safety.map(esc).join("；")}。请先核验事实，不要直接按评分发信。</div>` : ""}
    <div style="margin-top:10px"><b>产品代码来源</b></div>
    ${products.length ? `<ul>${products.map(x=>
      `<li><b>${esc(x.code)}</b> · ${esc(x.label)}</li>`).join("")}</ul>`
      : '<div class="faint">正文未识别到具体型号，不能据此断定客户不需要产品。</div>'}
    <div class="faint">官网来源 ${esc(report?.official_evidence_count ?? 0)} 项；仅显示证据分级，不代表已确认采购或技术适用。</div>
    ${decisionHtml}`;
}

function emailRewriteAuditHtml(mail) {
  let meta = mail?.ai_metadata;
  if (!meta && mail?.ai_metadata_json) {
    try { meta = JSON.parse(mail.ai_metadata_json); } catch (_) { meta=null; }
  }
  const source = meta?.review_rewrite?.source_email_id;
  if (!source || !/^EML-[0-9A-Za-z_-]+$/.test(source)) return "";
  const impact = meta?.review_rewrite_impact || {};
  const choice = meta?.buyer_product_decision || {};
  const previousRank = choice.pre_model_primary_product || "";
  const selected = choice.primary_product || impact.selected_product || "";
  const portfolio = Array.isArray(meta?.supplier_catalogue_examples)
    ? meta.supplier_catalogue_examples : [];
  const draftCodes = new Set(Array.isArray(impact.draft_product_codes)
    ? impact.draft_product_codes.map(x => String(x || "").toUpperCase()) : []);
  // A category-led portfolio email can offer several seller grades without
  // asserting one grade is the buyer's actual primary purchasing product.
  const introduced = portfolio.filter(x => x && (draftCodes.has(String(x.code || "").toUpperCase())
    || draftCodes.has(String(x.public_grade || "").toUpperCase())))
    .map(x => String(x.public_grade || x.code || ""));
  const introducedUnique = [...new Set(introduced)];
  const selectionText = introducedUnique.length > 1
    ? `本次介绍的供应型号：<b>${esc(introducedUnique.join("、"))}</b> · 不代表已确认客户使用`
    : `本次最终首推：<b>${esc(selected || "未确定具体型号")}</b>`;
  const explanation = String(meta?.buyer_product_provider_strategy || "").slice(0,700);
  return `<div class="email-preview-section">
    <div class="email-preview-section-title">本次 AI 重写结果 · ${esc(source)} → ${esc(mail.id || "新稿")}</div>
    <div>${selectionText}
      ${previousRank && introducedUnique.length <= 1 ? ` · 内部初选：${esc(previousRank)}` : ""}</div>
    ${impact.same_product_focus === true
        ? '<div class="faint">与旧稿推广的产品一致；重写不代表商业内容已经实质改善。</div>'
        : impact.same_product_focus === false
        ? '<div class="faint">产品方向已变化或仍需人工比对；不能仅以换牌号衡量质量。</div>'
        : '<div class="faint">本次已重新评估选品，但内容是否改善仍须与旧稿比较。</div>'}
    ${impact.description ? `<div class="faint">${esc(impact.description)}</div>` : ""}
    ${explanation ? `<details style="margin-top:7px"><summary>查看 AI 的选品比较理由</summary>
      <div class="faint" style="margin-top:5px">${esc(explanation)}</div>
      <div class="faint">AI 新引用的资料不等于已确认采购交易或当前需求。</div>
    </details>` : ""}
  </div>`;
}

function engagementBeijingTime(value) {
  if (!value) return "—";
  const parsed = new Date(String(value));
  if (Number.isNaN(parsed.getTime())) return "—";
  return new Intl.DateTimeFormat("zh-CN", {
    timeZone: "Asia/Shanghai", year: "numeric", month: "2-digit",
    day: "2-digit", hour: "2-digit", minute: "2-digit", second: "2-digit",
    hourCycle: "h23",
  }).format(parsed) + "（北京）";
}

function engagementRollupHtml(rollup) {
  const n = (key) => Number(rollup?.[key] || 0);
  return `<div>打开图片请求 <b>${n("open_requests")}</b> 次（非机器人分钟窗口 ${n("unique_open_windows")} 个）；` +
    `链接请求 <b>${n("click_requests")}</b> 次（未标记机器人 ${n("qualified_clicks")} 次、不同链接 ${n("unique_clicked_links")} 个）。</div>` +
    `<div class="faint">首次打开请求：${esc(engagementBeijingTime(rollup?.first_open_utc))} · ` +
    `最后打开请求：${esc(engagementBeijingTime(rollup?.last_open_utc))}</div>` +
    `<div class="faint">最后链接请求：${esc(engagementBeijingTime(rollup?.last_click_utc))}</div>`;
}

function engagementSignalsHtml(signals, maxItems = 12) {
  if (!Array.isArray(signals) || !signals.length)
    return '<div class="faint">尚无打开或点击请求记录。</div>';
  return `<details style="margin-top:7px"><summary>查看技术请求明细 · ${signals.length} 条${signals.length >= 100 ? "（最多显示100条）" : ""}</summary>` +
    signals.slice(0, maxItems).map((signal) => {
      const isClick = signal.kind === "click";
      const label = isClick ? "链接请求" : "图片请求";
      const bot = signal.bot_suspected ? " · 疑似预取/机器人" : " · 未标记机器人";
      const url = isClick && signal.destination_url
        ? `<div class="faint" style="overflow-wrap:anywhere">目标：${esc(signal.destination_url)}</div>` : "";
      return `<div style="padding:5px 0;border-bottom:1px solid var(--border,#e5e7eb)">` +
        `<div>${esc(label)} · ${esc(engagementBeijingTime(signal.observed_at_utc))}${esc(bot)}</div>${url}</div>`;
    }).join("") +
    (signals.length > maxItems ? `<div class="faint">仅显示最近 ${maxItems} 条；更多请求可从日志查询。</div>` : "") +
    '</details>';
}

async function prepareTrackingBeforeApproval(draft) {
  if (!["draft", "awaiting_approval"].includes(draft.status)
      || !draft.mailbox_account_id || !draft.contact_id
      || draft.review_held_at || draft.sent_at) return false;
  const live = await api("/api/employee-workspace/engagement/v1/status",
    {cache:"no-store"});
  if (!live.enabled || live.tracking_mode !== "live") return false;
  const customerSwitch = await api(
    `/api/employee-workspace/engagement/v1/customers/${encodeURIComponent(draft.customer_id)}/switch`,
    {cache:"no-store"});
  if (!customerSwitch.effective_enabled) return false;
  const tracking = await api(
    `/api/employee-workspace/engagement/v1/emails/${encodeURIComponent(draft.id)}`,
    {cache:"no-store"});
  if (tracking.tracking) {
    if (!tracking.tracking.enabled)
      throw new Error("旧追踪令牌已撤销，请新建待审批草稿，或关闭该客户追踪后批准");
    if (tracking.tracking.rendered_hash === draft.content_hash
        && tracking.tracking_integrity_ok === true) return false;
    // The draft may have been rebuilt after an old signature incident:
    // repair the unsent tracked HTML before this same human approval.
  }
  const prepared = await post(
    `/api/employee-workspace/engagement/v1/emails/${encodeURIComponent(draft.id)}/prepare`,
    {expected_content_hash:draft.content_hash});
  if (!prepared?.tracking_enabled || !prepared?.hash)
    throw new Error("追踪准备未返回最终邮件版本，已停止批准");
  return prepared;
}

// Exactly one human confirmation: prepare tracked HTML if needed, approve
// the FINAL hash, then let the owner-scoped server safely enqueue it at the
// already-visible Beijing time. No second schedule click or duplicate POST.
async function approveConfirmedPersonalVersion(draft, session, reason, options = {}) {
  const original = await loadEmailPreviewDraft(draft.id);
  if (original.content_hash !== draft.content_hash)
    throw new Error("邮件版本已变化，请刷新预览后重新批准");
  personalApprovalPayload(original, session, reason);
  const prepared = await prepareTrackingBeforeApproval(original);
  if (options.requireTracking && !prepared)
    throw new Error("追踪未成功准备，已停止重新审批；请刷新追踪状态后重试");
  let finalVersion = original;
  if (prepared) {
    finalVersion = await loadEmailPreviewDraft(draft.id);
    if (finalVersion.content_hash !== prepared.hash)
      throw new Error("追踪版本哈希不一致，请刷新预览后重试");
    // Tracking may change HTML URLs and insert a pixel, never authored
    // recipients, visible text, attachments, timing or reply threading.
    const invariantFields = [
      "customer_id","contact_id","sales_owner_user_id","mailbox_account_id",
      "to_addr","cc","bcc","subject","body_text","attachments_json",
      "send_at_beijing","in_reply_to","references_json","reply_to_inbound_id",
    ];
    for (const field of invariantFields) {
      if (JSON.stringify(original[field] ?? null) !== JSON.stringify(finalVersion[field] ?? null))
        throw new Error("准备追踪时邮件字段发生变化（" + field + "），已停止批准");
    }
  }
  const approved = await post(
    `/api/email-outbox/${encodeURIComponent(draft.id)}/approve-and-schedule`,
    personalApprovalPayload(finalVersion, session, reason));
  if (approved?.approved !== true || approved.email_sent !== false)
    throw new Error("未取得本人邮件批准回执，请刷新状态核实；不会自动重试");
  return {approved, trackingPrepared:Boolean(prepared),
          scheduled:approved.ok===true && approved.scheduled===true,
          scheduleState:approved.queue_state || "unknown"};
}

// A slow/abandoned 4193 approval request must not leave a single blue button
// disabled indefinitely. A timeout is NOT proof the server failed: reconcile
// read-only before the owner decides whether to act again. Never retry POST.
async function waitForApprovalReceipt(promise, timeoutMs = 30000) {
  let timeoutHandle;
  const deadline = new Promise((_, reject) => {
    timeoutHandle = setTimeout(() => {
      const error = new Error("审批响应超时；可能仍在后台处理，必须核对最新状态，不会自动再次提交");
      error.code = "approval_receipt_timeout";
      reject(error);
    }, timeoutMs);
  });
  try { return await Promise.race([promise, deadline]); }
  finally { clearTimeout(timeoutHandle); }
}

async function loadEmailPreviewEngagement(emailId, mail) {
  const holder = $("#emailPreviewEngagementState");
  const badge = $("#emailPreviewTrackingBadge");
  if (!holder || !badge) return;
  const setBadge = (label, tone) => {
    if (!badge.isConnected) return;
    badge.className = `pill ${tone}`;
    badge.textContent = label;
    badge.title = "此邮件的实际追踪配置（不代表收件人已阅读）";
  };
  holder.textContent = "正在读取追踪配置…";
  try {
    const state = await api("/api/employee-workspace/engagement/v1/status",
                            { cache: "no-store" });
    if (!holder.isConnected || !badge.isConnected) return;
    if (!state.schema_ready) {
      setBadge("○ 追踪未启用", "st");
      holder.textContent = "本系统未启用邮件互动追踪。普通邮件审批和发送不受影响。";
      return;
    }
    const detail = await api("/api/employee-workspace/engagement/v1/emails/" +
                             encodeURIComponent(emailId), { cache: "no-store" });
    if (!holder.isConnected || !badge.isConnected) return;
    if (detail.tracking) {
      if (detail.tracking.enabled && !detail.tracking_integrity_ok
          && ["draft", "awaiting_approval"].includes(mail.status)) {
        setBadge("⚠ 追踪版本需修复", "warn");
        holder.textContent = "旧追踪快照或像素与当前草稿不一致。点击“批准并定时发送”时，会先重新准备追踪，批准最终版本，再按设置时间入队。";
        return;
      }
      if (!detail.tracking.enabled || !state.enabled) {
        setBadge("○ 追踪已关闭", "st");
      } else if (state.tracking_mode !== "live") {
        setBadge("◇ 测试追踪", "warn");
      } else {
        setBadge("👁 追踪已开启", "ok");
      }
      const rollup = detail.rollup || {};
      const sent = ["sent", "sent_archive_failed"].includes(mail.status);
      const trackedMessage = sent ? "已发送邮件互动记录" :
        mail.status === "approved" && mail.approval_valid ?
          "本邮件的追踪版本已批准，尚未发送" : "草稿已准备追踪版本；请核对最终正文后人工审批";
      const multipleRecipients = Boolean(String(mail.cc || mail.bcc || "").trim());
      holder.innerHTML = `<div class="faint">${trackedMessage}` +
        `${detail.tracking.enabled && state.enabled ? "" : " · 后续追踪已关闭"}。</div>` +
        (multipleRecipients ? '<div class="faint">本邮件有抄送或密送：打开/链接请求仅归属这封邮件，无法识别具体哪位收件人；内部抄送也可能触发。</div>' : "") +
        engagementRollupHtml(rollup) + engagementSignalsHtml(detail.signals || []);
      return;
    }
    setBadge("○ 未开启追踪", "st");
    if (!state.enabled) {
      holder.textContent = "当前追踪功能未开启；此邮件没有追踪版本。";
      return;
    }
    if (mail?.customer_id) {
      const customerSwitch = await api(
        `/api/employee-workspace/engagement/v1/customers/${encodeURIComponent(mail.customer_id)}/switch`,
        {cache: "no-store"});
      if (!holder.isConnected || !badge.isConnected) return;
      if (!customerSwitch.effective_enabled) {
        holder.textContent = "该客户已单独关闭追踪，因此这封邮件没有追踪版本。";
        return;
      }
    }
    const approvedNotQueued = mail?.status === "approved" && mail.approval_valid === true
      && mail.mailbox_account_id && mail.contact_id && !mail.review_held_at
      && !mail.scheduled_at && !mail.sent_at && !mail.smtp_message_id
      && !mail.email_mcp_msgid && !mail.crm_event_id;
    if (approvedNotQueued) {
      const panel = holder.closest("details");
      if (panel) panel.open = true;
      holder.innerHTML = '<div class="faint">全局追踪已开启，但本邮件批准时没有生成追踪版本。' +
        '您可以用一次确认补开追踪：原批准会撤销、重新批准最终版本并按照原计划时间加入定时队列。</div>' +
        (mail.cc || mail.bcc ? '<div class="faint">此邮件有抄送：打开请求只能确认该邮件被访问，无法区分具体是谁打开。</div>' : '') +
        '<button type="button" class="mini" id="emailPreviewReapproveTracking">启用追踪并重新批准</button>';
      const button = $("#emailPreviewReapproveTracking");
      button?.addEventListener("click", async () => {
        if (!confirm("确认给已批准邮件 " + emailId + " 添加追踪并重新批准？\n" +
          "原批准将撤销，系统会在同一次操作中准备追踪并重新批准最终版本。" +
          "收件人、附件、可见正文、原计划时间不变；批准后自动排程，到点再发送。")) return;
        button.disabled = true;
        let revoked = false;
        try {
          const latest = await loadEmailPreviewDraft(emailId);
          if (latest.status !== "approved" || latest.approval_valid !== true
              || latest.content_hash !== mail.content_hash || latest.scheduled_at
              || latest.sent_at || latest.smtp_message_id || latest.email_mcp_msgid
              || latest.crm_event_id)
            throw new Error("邮件审批或发送状态已变化，请刷新后再操作");
          const session = await api("/api/session/me", {cache:"no-store"});
          personalApprovalPayload(latest, session, "本人启用追踪并重新批准");
          await post(`/api/email-outbox/${encodeURIComponent(emailId)}/revoke-approval`,
            {reason:"本人确认启用邮件级追踪并重新批准；保留原发送计划"});
          revoked = true;
          const unapproved = await loadEmailPreviewDraft(emailId);
          const result = await approveConfirmedPersonalVersion(
            unapproved, session, "本人一次确认补开追踪并重新批准最终版本",
            {requireTracking:true});
          if (!result.trackingPrepared)
            throw new Error("追踪准备结果不明确，请刷新核实最终邮件版本");
          toast(result.scheduled ?
            "已启用追踪、批准并进入定时发送队列" :
            "追踪已启用、邮件已批准，但排程未确认："+(result.approved.reason||
              result.scheduleState||"待核查"),result.scheduled?"ok":"bad");
          await refreshApprovalsAfterAction(emailId, {revealApprovedAction:true});
          await openEmailPreview(emailId);
        } catch (error) {
          const note = revoked ? "原批准已撤销；请核对最新批准和排程状态，禁止重复提交。" : "邮件没有变更。";
          toast("补开追踪失败：" + String(error.message || error) + "。" + note, "bad");
          if (holder.isConnected) holder.textContent = note + String(error.message || error);
          button.disabled = false;
        }
      });
      return;
    }
    if (!mail || !["draft","awaiting_approval"].includes(mail.status)) {
      holder.textContent = "此邮件没有追踪版本。已发送或入队邮件无法事后添加；未发送草稿可在批准时启用。";
      return;
    }
    holder.innerHTML = '<div class="faint">当前全局及客户开关允许时，可以准备追踪版本。' +
      '操作会改变最终 HTML，需重新人工审批；不会发信。</div>' +
      '<button type="button" class="mini" id="emailPreviewPrepareTracking">为此草稿准备追踪版本</button>';
    const button = $("#emailPreviewPrepareTracking");
    button?.addEventListener("click", async () => {
      if (!confirm("确认在本草稿添加打开/链接请求追踪？\n" +
        "本操作会更新待审批邮件正文，不会发送；请重新预览并人工批准。")) return;
      button.disabled = true;
      try {
        await post("/api/employee-workspace/engagement/v1/emails/" +
                   encodeURIComponent(emailId) + "/prepare", {});
        toast("追踪版本已准备，原邮件没有发送；请重新核对正文后批准", "ok");
        await refreshApprovalsAfterAction(emailId);
        await openEmailPreview(emailId);
      } catch (error) {
        if (holder.isConnected) holder.textContent =
          "未准备追踪版本：" + String(error.message || error) +
          "。普通邮件仍可按原流程审批。";
      }
    });
  } catch (error) {
    setBadge("? 追踪状态未核实", "warn");
    if (holder.isConnected) holder.textContent =
      "暂时无法查询互动追踪状态；普通邮件仍可正常使用。";
  }
}

async function openEmailPreview(emailId) {
  const m = await loadEmailPreviewDraft(emailId);
  const local = approvalItems.find((x) => x.id === emailId)
    || currentEmails.find((x) => x.id === emailId)
    || {};
  const files = parseList(m.attachments);
  const voiceNotes = Array.isArray(m.human_voice_advisories)
    ? m.human_voice_advisories : [];
  const approved = m.approval_valid === true;
  const queued = ["scheduled", "sending"].includes(m.status);
  const stateLabel = m.status === "scheduled" ? "已进入定时队列"
    : m.status === "sending" ? "发送处理中"
    : m.status === "approved" && approved ? "已批准待发送"
    : m.status === "awaiting_approval" ? "待批准"
    : m.status === "draft" ? "待完善"
    : m.status === "failed" ? "发送失败"
    : m.status === "delivery_unconfirmed" ? "投递未确认 · 不重发"
    : (m.status || "—");
  const attachmentHtml = files.length
    ? `<div class="email-preview-files">${files.map((f, i) => {
        const name = String(f || "").split(/[\\/]/).pop() || `附件 ${i + 1}`;
        return `<a class="attach-preview" target="_blank" rel="noopener" href="/api/email-outbox/${encodeURIComponent(emailId)}/attachments/${i}">📎 ${esc(name)}</a>`;
      }).join("")}</div>`
    : `<div class="faint">无附件</div>`;

  $("#modal").className = "modal email-preview-modal";
  $("#modal").innerHTML = `
    <div class="modal-card email-preview-card">
      <div class="email-preview-title-row">
        <h3>邮件发送预览</h3>
        <div class="email-preview-title-status">
          <span id="emailPreviewTrackingBadge" class="pill st" role="status" aria-live="polite">○ 正在核实追踪</span>
          <span class="pill ${queued || approved ? "ok" : "warn"}">${esc(stateLabel)}</span>
        </div>
      </div>
      <div class="email-preview-meta">
        <div><b>客户：</b>${esc(local.customer_name || m.customer_id || "—")}</div>
        <div><b>To：</b>${esc(m.to_addr || "—")}</div>
        ${m.cc ? `<div><b>CC：</b>${esc(m.cc)}</div>` : ""}
        <div><b>Subject：</b>${esc(m.subject || "（无主题）")}</div>
        ${m.send_at_beijing ? `<div><b>计划发送（北京）：</b>${esc(String(m.send_at_beijing).slice(0, 19))}</div>` : ""}
        <div><b>审批：</b>${approved ? "批准有效" : "未批准/批准已失效"}</div>
      </div>
      ${voiceNotes.length ? `<div class="faint" style="margin:8px 0">
        <b>商务英文用语建议（不影响审批）：</b>
        ${voiceNotes.slice(0,3).map(x=>esc(x.label)).join("；")}。
        可编辑或用 AI 重新撰写。
      </div>` : ""}
      ${emailRewriteAuditHtml(m)}
      ${needsSupplierSubjectReview(m) ? '<div class="alert warn">标题容易让客户理解为澜晶向其采购。建议在审批前编辑为供应商视角，例如「Antioxidant &amp; UV absorber supply for additive masterbatches」；仅在客户应用与澜晶产品匹配时使用具体类别。修改后需批准新的邮件版本。</div>' : ""}
      <div class="email-preview-section">
        <div class="email-preview-section-title">附件 · ${files.length}</div>
        ${attachmentHtml}
      </div>
      ${commercialRequirementReviewHtml(m)}
      <details class="email-preview-section">
        <summary><b>${["sent", "sent_archive_failed"].includes(m.status) ? "已发送邮件互动" : "邮件互动追踪"}</b></summary>
        <div class="faint" id="emailPreviewEngagementState" role="status" aria-live="polite"></div>
      </details>
      ${["draft","awaiting_approval"].includes(m.status) ? `
      <details class="email-preview-section" id="emailQualityShadowPanel">
        <summary><b>AI 文案质量建议（V2 · 只读）</b></summary>
        <div class="faint" style="margin:8px 0">按需查看草稿质量与证据来源，不修改内容、审批或发送状态。</div>
        <button class="mini" id="emailQualityShadowLoad" type="button">查看本草稿的质量报告</button>
        <div id="emailQualityShadowResult" role="status" aria-live="polite"></div>
      </details>` : ""}

      ${unsafeLegacyQuotePreview(m) ? '<div class="alert bad">本历史草稿正文含阻塞性内部信息：客户可见预览已停用；旧正文并未自动改写，且后端审批/发送已被阻止。请完成人工澄清并重新生成。</div>' : ""}
      <div class="email-preview-section">
        <div class="email-preview-section-title">正文预览</div>
        <div id="emailPreviewLogoStatus" class="faint" role="status"></div>
        <iframe id="emailPreviewFrame" class="email-preview-frame" sandbox title="邮件正文预览"></iframe>
      </div>
      <div class="modal-actions">
        ${["draft","awaiting_approval"].includes(m.status) ? '<button id="emailPreviewRewrite" class="mini">AI 重新撰写</button>' : ""}
        ${emailRewriteSource(local)||emailRewriteSource(m) ? `<button id="emailPreviewSource" class="mini">查看旧稿 ${esc(emailRewriteSource(local)||emailRewriteSource(m))}</button>` : ""}
        <button id="emailPreviewClose" class="primary">关闭预览</button>
      </div>
    </div>`;
  void setEmailPreviewFrame($("#emailPreviewFrame"),m);
  void loadEmailPreviewEngagement(emailId, m);
  emailPreviewLogoStatus(m.body_html, $("#emailPreviewLogoStatus"));
  $("#emailPreviewClose").addEventListener("click", closeModal);
  $("#emailPreviewRewrite")?.addEventListener("click", () => openAIRewriteModal(m));
  $("#emailPreviewSource")?.addEventListener("click", () =>
    openEmailPreview(emailRewriteSource(local)||emailRewriteSource(m)));
  const qualityButton = $("#emailQualityShadowLoad");
  if (qualityButton) qualityButton.addEventListener("click", async () => {
    const holder = $("#emailQualityShadowResult");
    if (!holder) return;
    qualityButton.disabled = true;
    holder.textContent = "正在只读检查草稿…";
    try {
      const report = await api(`/api/email-outbox/${encodeURIComponent(emailId)}/quality-preview`,
                               { cache: "no-store" });
      if (holder.isConnected) holder.innerHTML = emailQualityShadowHtml(report);
    } catch (err) {
      if (holder.isConnected) holder.textContent = "质量报告暂不可用；原邮件没有更改。";
      qualityButton.disabled = false;
    }
  });
  $("#modal").addEventListener("click", (e) => { if (e.target.id === "modal") closeModal(); });
}

function emailRewriteSource(mail) {
  if (!mail) return "";
  let meta=mail.ai_metadata;
  if (!meta && mail.ai_metadata_json) {
    try { meta=JSON.parse(mail.ai_metadata_json); } catch (_) { meta=null; }
  }
  const id=meta?.review_rewrite?.source_email_id;
  return typeof id==="string" && /^EML-[0-9A-Za-z_-]+$/.test(id) ? id : "";
}

async function openAIRewriteModal(draft) {
  if (!draft || !["draft","awaiting_approval"].includes(draft.status)) {
    toast("仅未批准、未排程的审核稿可以 AI 重新撰写", "bad");
    return;
  }
  let rewriteMeta=draft.ai_metadata;
  if (!rewriteMeta && draft.ai_metadata_json) {
    try { rewriteMeta=JSON.parse(draft.ai_metadata_json); } catch (_) { rewriteMeta=null; }
  }
  if (!String(rewriteMeta?.review_rewrite?.user_guidance || "").trim()) {
    // Approval cards and customer timelines may omit private metadata. Read
    // only the signed owner's own email detail instead of silently dropping
    // instructions from an earlier rewrite in the same review chain.
    try {
      const detail=await loadEmailPreviewDraft(draft.id);
      if (!detail || detail.id!==draft.id) throw new Error("draft ID mismatch");
      draft={...draft,...detail};
      rewriteMeta=detail.ai_metadata || rewriteMeta;
    } catch (_) {
      toast("无法读取原稿的写作要求。请刷新邮件详情后再重写，避免丢失已指定的重点。","bad");
      return;
    }
  }
  const previousGuidance=typeof rewriteMeta?.review_rewrite?.user_guidance==="string"
    ? rewriteMeta.review_rewrite.user_guidance.slice(0,2000) : "";
  const modal=$("#modal");
  modal.className="modal";
  modal.innerHTML=`
    <div class="modal-card" style="max-width:650px">
      <h3>AI 重新撰写待审核邮件</h3>
      <p><b>${esc(draft.id)}</b> · ${esc(draft.subject || "无标题")}</p>
      <div class="faint">收件人：${esc(draft.to_addr || "")}</div>
      <p>使用最新 CRM 客户背调、产品匹配和 AI Provider 规则生成新 EML 审核稿。
      旧稿完整留档，不继承批准、发送排程，也不会发送邮件。</p>
      <label for="emailRewriteGuidance">本次写作重点（可选）</label>
      <textarea id="emailRewriteGuidance" rows="4" maxlength="2000"
        placeholder="例如：优先 HALS，联系具名采购联系人，避免泛泛介绍，不编造客户采购需求。"></textarea>
      ${previousGuidance ? '<div class="faint">已带入上一版写作要求，可直接修改，无需重复粘贴。</div>' : ""}
      <div class="faint">具体客户事实、采购需求和在售型号仍需遵守原始证据；已添加的附件会保留，但请在新稿中重新核对。</div>
      <div class="modal-actions">
        <button id="emailRewriteBack">取消</button>
        <button class="primary" id="emailRewriteApply">AI 生成新的待审核版本</button>
      </div>
      <div id="emailRewriteResult" role="status" aria-live="polite"></div>
    </div>`;
  $("#emailRewriteBack").addEventListener("click", closeModal);
  if (previousGuidance && $("#emailRewriteGuidance")) {
    $("#emailRewriteGuidance").value=previousGuidance;
  }
  $("#emailRewriteApply").addEventListener("click", async () => {
    const btn=$("#emailRewriteApply");
    btn.disabled=true;
    btn.textContent="正在调用 AI Provider…";
    const guidance=$("#emailRewriteGuidance").value.trim();
    const requestId=(globalThis.crypto?.randomUUID?.() || (
      "rewrite-"+Date.now()+"-"+Math.random().toString(36).slice(2,14)
    )).replace(/[^a-zA-Z0-9_-]/g,"");
    try {
      const result=await post(
        `/api/email-outbox/${encodeURIComponent(draft.id)}/ai-rewrite`,{
          expected_content_hash:draft.content_hash,
          request_id:requestId,guidance,
        });
      closeModal();
      toast(result.already_exists
        ? `已有新审核稿 ${result.new_id}，无需重复生成`
        : `已生成 ${result.new_id}，旧稿已留档；未批准、未排程、未发送`,"ok");
      // Stay in the review queue when rewriting directly from its action bar.
      // Refresh the list (old EML archived, new EML pending), then preview.
      try {
        if (currentView === "approvals") {
          await refreshApprovalsAfterAction(result.new_id);
        } else {
          await selectCustomer(draft.customer_id,{keepScroll:true});
        }
        await openEmailPreview(result.new_id);
      } catch (refreshError) {
        toast("新审核稿 " + result.new_id + " 已创建；刷新列表后可查看。", "warn");
      }
    } catch(e) {
      const holder=$("#emailRewriteResult");
      // A gateway read timeout may occur AFTER the upstream model has
      // generated a review draft. Never suggest blindly issuing a second
      // write before the user checks the updated approval list.
      const message=Number(e?.status)===504
        ? "生成请求超时，结果尚不确定。请先刷新待审核列表，确认是否已有新 EML，再决定是否重试；不要直接重复点击。"
        : Number(e?.status)===502
        ? "CRM 连接暂时中断，新旧稿状态请以刷新后的待审核列表为准；确认没有新 EML 后可重试。"
        : Number(e?.status)===409
        ? "AI 重写未能创建新邮件。原稿保持待审核；系统拒绝原因："+(e.message || "稿件核验冲突")
        : "未替换旧稿："+(e.message || String(e));
      if(holder){
        holder.className="alert warn";
        holder.setAttribute("role","alert");
        holder.style.marginTop="12px";
        holder.textContent=message;
        holder.scrollIntoView({block:"nearest",behavior:"smooth"});
      }
      btn.disabled=false;
      btn.textContent="AI 生成新的待审核版本";
    }
  });
  modal.addEventListener("click",(e)=>{if(e.target===modal)closeModal();});
}

async function showEmployeeContentReview(emailId, approvedPreviewHash) {
  // Review contents without marking email_outbox approved or calling SMTP.
  const path = `/api/email-outbox/${encodeURIComponent(emailId)}/personal-trial-readiness?expected_content_hash=${encodeURIComponent(approvedPreviewHash || "")}`;
  const result = await api(path, { cache: "no-store" });
  const blockers = result.blockers || [];
  const content = await api(`/api/email-outbox/${encodeURIComponent(emailId)}/content-review?expected_content_hash=${encodeURIComponent(approvedPreviewHash || "")}`, { cache: "no-store" });
  const reviewed = content.content_review_valid === true;
  const contentReady = content.review_ready === true;
  $("#modal").className = "modal";
  $("#modal").innerHTML = `<div class="modal-card">
    <h3>本人邮件内容审核</h3>
    <div class="faint">${esc(result.mailbox_address)} · ${esc(result.email_id)} · 当前版本 ${esc(String(result.current_content_hash || "").slice(0,16))}</div>
    <div class="alert warn" style="margin-top:10px">此处只记录当前草稿内容审核，不会批准、排程或发信。正式批准与定时发送在本人的邮件审核卡片中分别完成。</div>
    <div class="faint" style="margin-top:8px">内容审核：${reviewed ? "已确认当前版本" : contentReady ? "可由本人确认" : "尚有问题"} · 账号批准权限：${content.release?.approval_available ? "已开放" : esc(content.release?.approval_block_reason || "未满足前置条件")} · 定时投递通道：${content.release?.schedule_available ? "已就绪" : esc(content.release?.schedule_block_reason || "尚未就绪")}</div>
    ${(content.blocking_reasons || []).map(x => `<div class="alert warn" style="margin-top:8px">${esc(x)}</div>`).join("")}
    ${blockers.filter(x => x.code==="release_not_commissioned").map(x => `<div class="faint" style="margin-top:6px">${esc(x.message)}</div>`).join("")}
    <div class="modal-actions">
      ${contentReady && !reviewed ? '<button id="irisConfirmContent" class="primary">确认此版本内容（不发送）</button>' : ""}
      ${reviewed ? '<button id="irisRevokeContent" class="ghost">撤销内容确认</button>' : ""}
      <button id="irisTrialClose" class="ghost">关闭</button>
    </div>
  </div>`;
  $("#irisTrialClose").addEventListener("click", closeModal);
  const decide = async(action) => {
    const button = $("#irisConfirmContent") || $("#irisRevokeContent");
    if (!button) return;
    if (action==="confirm" && !window.confirm("确认只审核当前邮件内容？不会批准或发送邮件。")) return;
    button.disabled = true;
    try {
      await api(`/api/email-outbox/${encodeURIComponent(emailId)}/content-review`, {
        method:"POST",headers:{"Content-Type":"application/json"},
        body:JSON.stringify({action,expected_content_hash:content.content_hash}),
      });
      await showEmployeeContentReview(emailId,content.content_hash);
      toast(action==="confirm"?"内容已确认，邮件仍待正式发送授权":"已撤销内容确认","ok");
    } catch(error) {toast(String(error.message||error),"bad");button.disabled=false;}
  };
  $("#irisConfirmContent")?.addEventListener("click",()=>decide("confirm"));
  $("#irisRevokeContent")?.addEventListener("click",()=>decide("revoke"));
}

async function showPersonalApprovalBlockers(m) {
  const endpoint = "/api/email-outbox/" + encodeURIComponent(m.id)
    + "/approval-preflight?expected_content_hash=" + encodeURIComponent(m.content_hash || "");
  const report = await api(endpoint, {cache: "no-store"});
  const reasons = Array.isArray(report.blocking_reasons)
    ? report.blocking_reasons : [];
  const messages = reasons.length ? reasons : [
    m.approval_block_reason || "当前邮件尚未满足本人审批条件，请刷新审核列表。",
  ];
  $("#modal").className = "modal";
  $("#modal").innerHTML = `<div class="modal-card">
    <h3>批准此版本 · 待完成的核验</h3>
    <div class="faint">${esc(m.id)} · 当前版本仅供审核，未批准、未排程、未发信</div>
    ${messages.slice(0,12).map(s => `<div class="faint" style="margin-top:9px">• ${esc(s)}</div>`).join("")}
    <div class="modal-actions"><button id="personalApprovalBlockClose" class="primary">关闭</button></div>
  </div>`;
  $("#personalApprovalBlockClose")?.addEventListener("click",closeModal);
}


function parallelInfoActionHtml(m) {
  if (m.manual_info_handoff?.mode === "pause"
      || !["draft","awaiting_approval","approved","scheduled",
            "sending","sent","sent_archive_failed"].includes(m.status)) return "";
  const active=m.manual_info_handoff?.mode==="parallel";
  const drafted=(m.manual_info_handoff?.targets||[]).filter(x=>x.new_email_id).length;
  return '<button class="mini" data-approval-parallel-info-research="' +
    esc(m.id) + '">' +
    (active ? "查看采购研究进度" + (drafted ? " · 新邮件 "+drafted+" 封" : "") :
      (m.review_held_at ? "研究新采购联系人 · 原邮件保持挂起" :
        "重新研究采购联系人 · 原线程不变")) +
    '</button>';
}

function parallelInfoStage(progress) {
  if (!progress || progress.mode!=="parallel") return "";
  const calls=Number(progress.request_research_calls||0);
  const worker=progress.research_worker||{};
  const labels={
    research:worker.display_status==="budget_wait" ? "今日采购研究额度耗尽 · 等待额度恢复" :
      worker.display_status==="provider_wait" ? "AI Provider 暂不可用 · 等待恢复" :
      worker.display_status==="owner_wait" ? "负责人研究权限待确认" :
      worker.display_status==="queued" ? "已排队 · 人工请求优先" :
      worker.status==="running" ? "Agent 正在背调" :
      ["retry","deferred"].includes(worker.status) ? "等待下次研究" :
      calls ? "已调用 AI 研究 · 等待合格联系人" : "已提交 · 等待 Agent 背调",
    verifying:"联系人核验中",
    ready:"已核验联系人 · 等待写信条件",
    generation_retry:"邮件生成失败 · 待重试",
    drafted_partial:"已生成部分新联系人邮件 · 继续背调",
    complete:"本轮研究结束",
    no_contact:"研究已结束 · 暂无合格新联系人",
    needs_human:"研究需要人工处理",
    closed:"研究已关闭",
    drafted:"新联系人待审批"
  };
  return labels[progress.state]||"等待研究状态更新";
}

function parallelInfoStatusHtml(m) {
  const progress=m.manual_info_handoff;
  if (!progress || progress.mode!=="parallel") return "";
  const drafted=(progress.targets||[]).filter(x=>x.new_email_id);
  const newMails=drafted.map(x=>x.new_email_id).join("、");
  const calls=Number(progress.request_research_calls||0);
  return '<div class="ac-meta" data-parallel-status="'+esc(m.id)+'" role="status" '+
    'style="margin:9px 0;padding:10px 12px;border:1px solid var(--border,#cbd5e1);border-radius:8px">'+
    '<b>采购联系人并行开发：'+esc(parallelInfoStage(progress))+'</b>'+
    '<div style="margin-top:4px">原邮件状态保持不变'+(m.review_held_at?"（保持挂起）":"")+' · 新联系人目标 '+
    Number(progress.max_contacts||3)+' 个 · 新待审邮件 '+drafted.length+' 封'+
    ' · 本次 AI 研究调用 '+calls+' 次</div>'+
    '<div style="margin-top:4px">启动 '+esc(String(progress.requested_at||"").slice(0,16))+
    ' · 截止 '+esc(progress.deadline_date||"—")+
    (progress.research_worker?.next_due_at?
      ' · 最早下次可执行：'+esc(progress.research_worker.next_due_at):'')+
    (newMails?' · 新邮件：'+esc(newMails):'')+
    ' · <b>点击下方「查看采购研究进度」可查看明细</b></div></div>';
}

async function latestParallelInfoMail(id) {
  const result=await api("/api/email-approvals?sent_history_limit=0",
                         {cache:"no-store"});
  parallelResearchItems=result.parallel_research||[];
  const latest=(result.items||[]).find(x=>x.id===id) ||
               parallelResearchItems.find(x=>x.id===id);
  if (!latest) throw new Error("没有找到本人有权查看的并行研究记录");
  const index=approvalItems.findIndex(x=>x.id===id);
  if(index>=0) approvalItems[index]=latest;
  return latest;
}

function qevOverviewHtml(qev) {
  if (!qev) return '<div class="empty">暂时没有可查看的 QEV 统计。</div>';
  return `<div class="faint" style="margin:7px 0;padding:7px;border:1px solid var(--border,#cbd5e1);border-radius:6px">
          <b>QuickEmailVerification · AI 写信前邮箱校验</b>：
          ${qev.key_configured ? '已连接密钥' :
            '<b>尚未配置 API Key，新 AI 邮件写作按安全规则暂停</b>'}
          · 今日调用（北京时间） ${Number(qev.api_calls_today||0)}/${Number(qev.daily_limit||100)}
          · MX 前置拦截 ${Number(qev.mx_rejected_before_api_today||0)}
          <div>今日 QEV 返回：
          有效 ${Number(qev.today_results?.valid||0)}
          · 无效 ${Number(qev.today_results?.invalid||0)}
          · Unknown ${Number(qev.today_results?.unknown||0)}
          · API 技术失败 ${Number(qev.today_results?.technical_failure||0)}
          · 执行中 ${Number(qev.today_results?.in_flight||0)}
          ${qev.today_results?.legacy_unresolved? ' · 历史结果不可还原 '+Number(qev.today_results.legacy_unresolved):''}
          </div>
          <div>今日有效邮箱风险分布：安全发送 ${Number(qev.today_results?.safe||0)}
          · 有效但有风险 ${Number(qev.today_results?.valid_risk||0)}（结合联系人证据评估，不等于无效）</div>
          <div>全库当前缓存（非今日调用次数）：待验证 ${Number(qev.counts?.queued||0)}
          · API 技术失败（待重试或复核） ${Number(qev.counts?.retry||0)}
          · 无 MX ${Number(qev.counts?.mx_blocked||0)}
          · DNS 待复查 ${Number(qev.counts?.mx_retry||0)}</div>
          <div>核验结果与真实退信（历史累计，仅发送前已有证据的邮件）：
          有效 ${Number(qev.delivery_comparison?.valid_sent||0)} 封 / 退信 ${Number(qev.delivery_comparison?.valid_bounced||0)}
          · 无效 ${Number(qev.delivery_comparison?.invalid_sent||0)} 封 / 退信 ${Number(qev.delivery_comparison?.invalid_bounced||0)}
          · Unknown ${Number(qev.delivery_comparison?.unknown_sent||0)} 封 / 退信 ${Number(qev.delivery_comparison?.unknown_bounced||0)}
          · 证据不可还原 ${Number(qev.delivery_comparison?.unresolved_at_send||0)}（未退信不等于送达）</div>
          <div>有效邮箱实际投递异常细分：收件人不存在 ${Number(qev.delivery_comparison?.valid_recipient_not_found||0)}
          · 邮箱满 ${Number(qev.delivery_comparison?.valid_mailbox_full||0)}
          · 服务器拒绝 ${Number(qev.delivery_comparison?.valid_server_rejection||0)}
          · 其他临时失败 ${Number(qev.delivery_comparison?.valid_temporary_server_failure||0)}
          · 未分类 ${Number(qev.delivery_comparison?.valid_unclassified_failure||0)}</div>
          <div>已取得核验结论的邮箱复用结果；技术异常按重试策略处理，新地址独立核验。</div>
        </div>`;
}

async function openQevOverview() {
  const modal=$("#modal");
  modal.className="modal";
  modal.innerHTML=`<div class="modal-card" role="dialog" aria-modal="true" aria-label="QEV 邮箱核验">
    <h3>QEV 邮箱核验</h3>
    <div id="qevOverviewContent" class="empty">正在读取核验统计…</div>
    <div class="modal-actions">
      <button type="button" class="mini" id="qevOverviewRefresh">刷新统计</button>
      <button type="button" class="primary" id="qevOverviewClose">关闭</button>
    </div></div>`;
  const card=modal.firstElementChild;
  $("#qevOverviewClose")?.addEventListener("click",closeModal);
  $("#qevOverviewRefresh")?.addEventListener("click",openQevOverview);
  try {
    const result=await api("/api/email-approvals?sent_history_limit=0",{cache:"no-store"});
    if(modal.firstElementChild!==card || modal.classList.contains("hidden"))return;
    const qev=result.email_verification||null;
    const content=card.querySelector("#qevOverviewContent");
    content.className="";
    content.innerHTML=qevOverviewHtml(qev);
    const entry=$("#openQevOverview");
    if(entry)entry.textContent="QEV 邮箱核验"+(qev?(qev.key_configured?" · "+Number(qev.api_calls_today||0)+"/"+Number(qev.daily_limit||100):" · 未配置"):"");
  } catch(e) {
    if(modal.firstElementChild!==card || modal.classList.contains("hidden"))return;
    card.querySelector("#qevOverviewContent").textContent="核验统计读取失败："+String(e.message||e);
  }
}

async function openParallelResearchList() {
  // Load the same signed projection as the approval page. Do not start research.
  const modal=$("#modal");
  modal.className="modal";
  modal.innerHTML=`<div class="modal-card" role="dialog" aria-modal="true" aria-label="采购联系人独立研究">
    <h3>采购联系人独立研究</h3><div class="empty">正在读取研究记录…</div>
    <div class="modal-actions"><button type="button" id="parallelResearchListClose">关闭</button></div></div>`;
  const loading=modal.firstElementChild;
  $("#parallelResearchListClose")?.addEventListener("click",closeModal);
  try {
    const result=await api("/api/email-approvals?sent_history_limit=0",{cache:"no-store"});
    if(modal.firstElementChild!==loading || modal.classList.contains("hidden"))return;
    parallelResearchItems=result.parallel_research||[];
    const entry=$("#openParallelResearch");
    if(entry)entry.textContent=`采购联系人独立研究 · ${parallelResearchItems.length} 项`;
    renderParallelResearchList();
  } catch(e) {
    if(modal.firstElementChild!==loading || modal.classList.contains("hidden"))return;
    loading.querySelector(".empty").textContent="研究记录读取失败："+String(e.message||e);
  }
}

function renderParallelResearchList() {
  const modal=$("#modal");
  modal.className="modal";
  modal.innerHTML=`<div class="modal-card" role="dialog" aria-modal="true" aria-label="采购联系人独立研究">
    <h3>采购联系人独立研究 · ${parallelResearchItems.length} 项</h3>
    <div class="faint">原邮件即使已经挂起或发送，研究记录仍保留；新收件人应独立验证并生成待审核新线程。原线程状态不变。</div>
      ${parallelResearchItems.length ? parallelResearchItems.map(m=>{
        const p=m.manual_info_handoff||{};
        const n=(p.targets||[]).filter(x=>x.new_email_id).length;
        const next=p.research_worker?.next_due_at;
        return `<div class="contact" style="margin:8px 0;padding:10px">
          <b>${esc(m.customer_name||m.customer_id)}</b>
          <span class="pill st">${esc(parallelInfoStage(p))}</span>
          <div class="faint">${esc(m.id)} · 原线程状态 ${esc(m.status||"—")}
            · 新邮件 ${n}/${Number(p.max_contacts||3)}
            · 本次 AI 研究调用 ${Number(p.request_research_calls||0)} 次
            ${next?" · 最早下次可执行："+esc(next):""}</div>
          <button class="mini" data-parallel-summary-view="${esc(m.id)}">查看研究详情</button>
          <button class="mini" data-parallel-summary-customer="${esc(m.customer_id)}">打开客户</button>
        </div>`;
      }).join("") : '<div class="faint">目前没有本人发起的并行采购联系人研究。</div>'}
    <div class="modal-actions">
      <button type="button" class="mini" id="parallelResearchListRefresh">刷新研究记录</button>
      <button type="button" class="primary" id="parallelResearchListClose">关闭</button>
    </div></div>`;
  $("#parallelResearchListClose")?.addEventListener("click",closeModal);
  $("#parallelResearchListRefresh")?.addEventListener("click",openParallelResearchList);
  $$("[data-parallel-summary-view]",modal).forEach(b=>b.addEventListener("click",async()=>{
    b.disabled=true;
    const card=modal.firstElementChild;
    try {
      const fresh=await latestParallelInfoMail(b.dataset.parallelSummaryView);
      if(modal.firstElementChild===card && !modal.classList.contains("hidden"))showParallelInfoProgress(fresh,{fromList:true});
    } catch(e){toast("研究状态读取失败："+String(e.message||e),"bad");}
    finally{b.disabled=false;}
  }));
  $$("[data-parallel-summary-customer]",modal).forEach(b=>b.addEventListener("click",()=>{
    closeModal();
    openCustomerFromAnywhere(b.dataset.parallelSummaryCustomer);
  }));
}

function showParallelInfoProgress(m, {fromList=false}={}) {
  const p=m?.manual_info_handoff;
  if(!p || p.mode!=="parallel") throw new Error("尚无已保存的并行研究请求");
  const worker=p.research_worker||{};
  const targets=p.targets||[];
  const completed=targets.filter(x=>x.new_email_id);
  const recentCalls=Number(p.request_research_calls||0);
  const workerLabel=({
    budget_wait:"今日额度耗尽",provider_wait:"AI Provider 等待恢复",owner_wait:"负责人研究权限待确认",queued:"已排队，等待优先调度",
    deferred:"等待下次研究时间",running:"研究 Worker 处理中",
    retry:"等待下一次背调",done_no_buyer:"本轮无合格采购联系人",
    identity_hold:"企业身份待核验",completed:"已完成一轮背调",
  })[worker.display_status||worker.status]||"等待执行状态";
  const modal=$("#modal");
  modal.className="modal";
  modal.innerHTML=`<div class="modal-card" role="dialog" aria-modal="true">
    <h3>并行采购联系人开发 · ${esc(m.customer_name||m.customer_id)}</h3>
    <div class="faint">${esc(m.id)} · 原 ${esc(m.to_addr||"info")} 邮件继续正常审核、定时和跟进，不因研究而暂停</div>
    <div class="alert"><b>${esc(parallelInfoStage(p))}</b>
      <div class="faint" style="margin-top:6px">请求创建：${esc(p.requested_at||"—")} · 截止：${esc(p.deadline_date||"—")}</div>
      <div class="faint">新收件人目标：${Number(p.max_contacts||3)} · 已生成待审首封：${completed.length}
        · 本次 AI 研究调用：${recentCalls} 次 · 已完成调用：${Number(p.request_research_completed||0)} 次</div>
      <div class="faint">Worker：${esc(workerLabel)}
        ${worker.next_due_at ? " · 最早下次可执行："+esc(worker.next_due_at) : ""}
        ${p.last_research_call_at ? " · 最近研究："+esc(p.last_research_call_at):""}</div>
      ${worker.budget_limit!==undefined ? `<div class="faint">今日采购研究额度：${Number(worker.budget_used||0)}/${Number(worker.budget_limit)}（北京时间）</div>`:""}
      ${worker.last_error ? `<div class="faint">研究记录：${esc(({daily_budget_exhausted:"今日额度耗尽",manual_budget_reserved:"预留人工研究额度",interrupted_requeued:"中断任务已恢复排队",interrupted_provider_outcome_wait:"中断前调用结果待确认，保留审计后延迟重试",provider_quota_wait:"Provider 额度等待"})[worker.last_error]||worker.last_error)}</div>`:""}
      ${p.last_reason ? `<div class="faint">最新处理说明：${esc(p.last_reason)}</div>`:""}
    </div>
    <h4>新采购联系人与独立首封</h4>
    ${targets.length ? targets.map(t=>`<div class="contact" style="margin:7px 0;padding:9px">
      <b>${esc(t.contact_name||t.contact_id)}</b>
      <div class="faint">${esc(t.contact_role||"职位待核实")} · ${esc(t.contact_email||"未确认邮箱")}</div>
      <div class="faint">处理状态：${esc(t.state)}
        ${t.reason?" · "+esc(t.reason):""}</div>
      ${t.new_email_id ? `<button class="mini" data-parallel-new-email="${esc(t.new_email_id)}">查看新待审邮件 ${esc(t.new_email_id)}</button>`:""}
    </div>`).join("") : '<div class="faint">尚无核实合格的新采购联系人。搜索结果不等于已经核验，也不会为了凑满数量生成邮件。</div>'}
    <div class="modal-actions">
      ${fromList?'<button type="button" class="mini" id="parallelInfoBack">返回研究列表</button>':""}
      <button type="button" class="mini" id="parallelInfoRefresh">刷新研究进度</button>
      <button type="button" class="primary" id="parallelInfoClose">关闭</button>
    </div>
  </div>`;
  $("#parallelInfoClose")?.addEventListener("click",closeModal);
  $("#parallelInfoBack")?.addEventListener("click",openParallelResearchList);
  $("#parallelInfoRefresh")?.addEventListener("click",async()=>{
    const b=$("#parallelInfoRefresh");b.disabled=true;
    try{
      const fresh=await latestParallelInfoMail(m.id);
      showParallelInfoProgress(fresh,{fromList});
      // Visible list and popup intentionally use the same signed server
      // projection. No mutation or Provider use is triggered by refresh.
      await refreshApprovalsAfterAction(m.id);
    }catch(e){toast("研究进度刷新失败："+String(e.message||e),"bad");b.disabled=false;}
  });
  $$("[data-parallel-new-email]",modal).forEach(b=>b.addEventListener("click",async()=>{
    const id=b.dataset.parallelNewEmail;
    closeModal();
    try{await openEmailPreview(id);}
    catch(e){toast("打开新邮件失败："+String(e.message||e),"bad");}
  }));
}

function approvalCardHtml(m) {
  // Global CRM rule; applies to task-less first-touch and bounce recovery too.
  const personal = Boolean(m.mailbox_account_id);
  const retiredUnbound = m.legacy_unbound_cutover_blocked === true;
  const handoffState = String(m.personal_handoff_state || "");
  const handoffPending = personal && handoffState === "needs_reconcile";
  const handoffLocked = personal && ["prepared","in_flight","needs_reconcile","accepted","delivery_unknown","cancel_requested"].includes(handoffState);
  // 4193 has already persisted an intent; this disables *new* scheduling,
  // not owner-confirmed continuation or signed receipt reconciliation.
  const handoffCanContinue = personal && ["prepared","needs_reconcile"].includes(handoffState);
  const handoffReadOnlyCheck = personal && ["in_flight","needs_reconcile"].includes(handoffState);
  const aq04Pilot = m.development_local_hours_required === true;
  const localLocationMissing = aq04Pilot && !String(m.customer_country || "").trim();
  const body = String(m.body_text || "");
  const attachmentErrors = Array.isArray((m.attachment_audit || {}).errors) ? m.attachment_audit.errors : [];
  const attachmentBlocked = attachmentErrors.length > 0;
  const threadNeedsRepair = needsFollowupThreadRepair(m);
  const buyerVoiceSubject = !threadNeedsRepair && needsSupplierSubjectReview(m);
  const manualMx = m.manual_recipient_draft === true;
  const mxProof = m.recipient_verification || null;
  // Owner-only engagement tracking self-test: its recipient/country context is
  // intentionally synthetic. Hide informational prospect warnings, never a
  // concrete mailbox block, and keep the formal approval preflight unchanged.
  const engagementOwnerTest = m.customer_id === "CUS-0281" &&
    String(m.to_addr || "").trim().toLowerCase() === "liyuekunqd@gmail.com" &&
    String(m.subject || "").startsWith("[SELF TEST] Lanjing CRM engagement tracking - ");
  const approved = m.approval_valid === true && m.status === "approved"
    && !retiredUnbound;
  const queued = ["scheduled","sending"].includes(m.status);
  const failed = m.status === "failed";
  const ambiguousFailure = failed && !!m.smtp_message_id &&
    /read operation timed out|connection unexpectedly closed|smtp.*timed out|connection reset|server disconnected/i.test(String(m.error || ""));
  const safeFailedRetry = failed && m.retry_state === "verify_then_retry" &&
    !m.smtp_message_id && !m.email_mcp_msgid && !m.sent_at && !m.crm_event_id;
  const plannedExpired = !!m.planned_time_expired;
  const canRefreshLocalTime = !handoffLocked &&
    ["draft","awaiting_approval","approved"].includes(m.status) &&
    ((aq04Pilot && (localLocationMissing || !m.send_at_beijing || plannedExpired)) ||
     (personal && plannedExpired));
  const contextStale = m.ai_analysis_status === "stale";
  const legacyRestorable = personal && m.legacy_approval_restorable === true;
  const unresolvedAttention = m.needs_attention_display === undefined
    ? m.needs_attention : m.needs_attention_display;
  const needsAttention = unresolvedAttention && !legacyRestorable && !handoffPending;
  const attention = !!(
    retiredUnbound || failed || contextStale || needsAttention || m.customer_excluded || m.customer_merged_into ||
    m.contact_do_not_send || attachmentBlocked || parseList(m.ai_risk_flags).length || parseList(m.followup_risk_flags).length
  );
  const stateClass = failed ? "attention" : (queued || approved ? "approved" : "awaiting");
  const statePill = ambiguousFailure ? `<span class="pill warn">SMTP 超时 · 投递待核实</span>` :
    retiredUnbound ? `<span class="pill warn">待批准</span>` :
    failed ? `<span class="pill warn">发送失败</span>` :
    m.status === "delivery_unconfirmed" ? `<span class="pill warn">投递未确认 · 不重发</span>` :
    m.status === "scheduled" ? (m.delivery_status === "smtp_presend_retry_pending" ? `<span class="pill warn">连接暂断 · 安全重试排队中</span>` : `<span class="pill ok">已进入定时队列</span>`) :
    m.status === "sending" ? `<span class="pill ok">发送处理中</span>` :
    approved ? `<span class="pill ok">批准有效</span>` :
    m.content_review_valid ? `<span class="pill st">内容已确认 · 尚未授权发送</span>` :
    `<span class="pill warn">${m.status === "draft" || attachmentBlocked ? "待完善" : "待批准"}</span>`;
  const bodyBlock = body
    ? `<div class="ac-body">${esc(body)}</div>${isLongText(body) ? detailButton(body, "待审批邮件 · 完整正文", [
        m.customer_name ? "客户：" + m.customer_name : "",
        m.to_addr ? "To：" + m.to_addr : "",
        m.subject ? "主题：" + m.subject : "",
      ]) : ""}`
    : (m.body_html ? `<div class="ac-body faint">HTML 草稿（无纯文本正文）</div>` : `<div class="alert bad">正文为空</div>`);
  const hash = m.content_hash ? String(m.content_hash) : "";
  const sentReview = m.ai_metadata?.delivery_sent_reconciliation || {};
  const sentReviewHtml = m.status !== "delivery_unconfirmed" ? "" :
    sentReview.conclusion === "replacement_sent_confirmed"
      ? '<div class="alert">Sent 发件箱确认：已通过独立邮件 <b>' + esc(sentReview.replacement_id || "") + '</b> 重新联系；旧邮件 SMTP 投递结果仍不确定。</div>'
      : sentReview.conclusion === "no_successful_sent_evidence"
        ? '<div class="alert warn">Sent 发件箱没有本邮件的成功发送证据；仍需人工核查，不得重发旧编号。未找到记录不等于证明未投递。</div>'
        : "";
  // Terminal outcomes are audit records, not actionable approval drafts.
  // Keep one plain-language status line, and collapse engineering evidence.
  // Do not repeat stale schedule warnings, MX prompts, hashes and 4193
  // readiness banners on a message that can no longer be scheduled.
  if (m.status === "delivery_unconfirmed" ||
      (m.status === "failed" && m.delivery_status === "blocked_before_smtp")) {
    const wasPresend = m.delivery_status === "blocked_before_smtp";
    const archiveOnly = m.delivery_status === "smtp_accepted_archive_unverified";
    const concise = wasPresend
      ? "发送前拦截 · SMTP 未调用；本编号不会自动重发。"
      : archiveOnly
        ? "SMTP 已接受 · Sent 归档尚待确认；不会再次发送。"
        : "投递结果尚未确认 · 已停止重发，不计入已发送。";
    const label = wasPresend ? "发送前拦截" :
      archiveOnly ? "归档待核实" : "投递待核实";
    return `<div class="approval-card attention" data-approval-card="${esc(m.id)}">
      <div class="ac-top"><div>
        <div class="ac-title">${esc(m.subject || "（无主题）")}
          <span class="pill warn">${label}</span></div>
        <div class="ac-meta"><span class="ac-customer"
          data-approval-open="${esc(m.customer_id)}">${esc(m.customer_name || m.customer_id)}</span>
          · ${esc(m.id)}</div>
      </div><div class="ac-meta">${esc(String(m.updated_at || "").slice(0,16))}</div></div>
      <div class="ac-meta">To：<b>${esc(m.to_addr || "—")}</b>
        · 计划 ${esc(String(m.send_at_beijing || "—").slice(0,16))}
        · ${esc(m.personal_release?.mailbox_address || "本人邮箱")}</div>
      <div class="ac-meta">${concise}</div>
      <details class="approval-history"><summary>查看失败原因与邮件记录</summary>
        ${m.error ? `<div class="faint">诊断：${esc(m.error)}</div>` : ""}
        ${m.email_mcp_msgid ? `<div class="faint">队列 Message-ID：<code>${esc(m.email_mcp_msgid)}</code></div>` : ""}
        <div class="faint">审批摘要：<code>${esc(String(m.content_hash || "").slice(0,20))}…</code></div>
        ${bodyBlock}
        ${approvalAttachmentHtml(m)}
      </details>
      <div class="ac-actions">
        <button class="mini" data-approval-open="${esc(m.customer_id)}">打开客户</button>
        <button class="mini" data-approval-preview="${esc(m.id)}">预览邮件</button>
        ${archiveOnly ? "" : `<button class="mini" data-approval-replacement="${esc(m.id)}">手动配置重新联系</button>`}
      </div>
    </div>`;
  }
  return `<div class="approval-card ${stateClass}${attention ? " attention" : ""}" data-approval-card="${esc(m.id)}">
    <div class="ac-top">
      <div>
        <div class="ac-title">${esc(m.subject || "（无主题草稿）")}
          ${statePill}
          ${needsAttention ? `<span class="pill warn">需人工处理</span>` : ""}
          ${contextStale ? `<span class="pill bad">回复上下文已过期</span>` : ""}
        </div>
        <div class="ac-meta"><span class="ac-customer" data-approval-open="${esc(m.customer_id)}">${esc(m.customer_name || m.customer_id)}</span>
          ${m.customer_country ? ` · ${esc(m.customer_country)}` : ""}
          ${m.customer_priority ? ` · 优先级 ${esc(m.customer_priority)}` : ""}
          · ${esc(m.id)}
        </div>
      </div>
      <div class="ac-meta">更新 ${esc(String(m.updated_at || m.created_at || "").slice(0,16) || "—")}</div>
    </div>
    <div class="ac-meta">To：<b>${esc(m.to_addr || "未填写")}</b>${m.cc ? ` · CC：${esc(m.cc)}` : ""}
      ${m.contact_name || m.contact_email ? ` · 联系人：${esc(m.contact_name || "")} ${esc(m.contact_email || "")}` : ""}
    </div>
    ${parallelInfoStatusHtml(m)}
    ${m.send_at_beijing ? `<div class="ac-meta">计划发送（北京）：<span class="ac-send-time">${esc(String(m.send_at_beijing).slice(0,16))}</span>${plannedExpired ? ` <span class="pill warn">时间已过</span>` : ""}</div>` : ""}
    ${m.manual_send_time_override ? '<div class="ac-meta"><span class="pill ok">本人确认北京时间 · 已跳过客户时区／当地工作时间校验</span> · 仍须人工审批及确认定时发送</div>' : ""}
    ${m.ai_metadata?.is_followup ? `<div class="ac-meta">历史客户跟进（不是首封）${Number.isInteger(m.ai_metadata.recipient_touch_number) && m.ai_metadata.recipient_touch_number>0 ? ` · 本邮箱此前已成功发出 ${m.ai_metadata.recipient_touch_number-1} 封 · 本次拟第 ${m.ai_metadata.recipient_touch_number} 封` : ""} · 必须人工批准</div>` : ""}
    ${threadNeedsRepair ? '<div class="alert warn">这是一封发件人及收件人未变的历史跟进，但草稿缺少原邮件线程引用。这不是新客户首封，4192→4193 不应重开线程。当前版本禁止批准，请由 CRM 自动恢复正确的 Message-ID、Re: 标题和可见原文引用后重新起草。</div>' : ""}
    ${buyerVoiceSubject ? '<div class="alert warn">新联系人开发标题疑似采购方询盘。澜晶是供应商，请修改为明确的 additive supply / product supply 表达再批准。</div>' : ""}
    ${aq04Pilot ? `<div class="ac-meta">客户开发 · 当地工作时间：${m.ai_metadata?.planned_client_local ? "客户当地 " + esc(m.ai_metadata.planned_client_local) + "（" + esc(m.ai_metadata.local_timezone || "") + "）" : "须按客户工作时间定时"} · 不允许立即发送${m.ai_metadata?.requires_human_reapproval_due_to_time_change && m.status === "awaiting_approval" ? " · 已因新增发送时间撤销旧批准，请重新批准本版本" : ""}</div>` : ""}
    ${m.verified_web_form_reply === true ? '<div class="ac-meta">官网询盘回复 · 已核对原表单事件和人工收件人 · 按北京时间定时 · 不属于冷开发首封</div>' : ""}
    ${m.verified_web_form_reply === true && plannedExpired && ["draft","awaiting_approval"].includes(m.status) ? '<div class="alert warn">这封官网询盘回复的计划时间已经过去，请先在「编辑」中修改为未来的北京时间，再批准当前版本。</div>' : ""}
    ${aq04Pilot && (localLocationMissing || !m.send_at_beijing || plannedExpired) && ["draft","awaiting_approval","approved"].includes(m.status) ? `<div class="alert warn">${localLocationMissing ? "客户国家／时区尚未设置：请先确认客户所在地，再自动更新至当地工作时间。" : "当地工作时间计划已过：点击「更新至最近工作时间」，然后批准新版并定时发送。"}该客户开发邮件禁止立即发送。</div>` : (!aq04Pilot && plannedExpired && (approved || safeFailedRetry) ? `<div class="alert warn">原计划发送时间已过：请重新选择未来时间；修改后必须重新批准，个人邮箱不会提供立即发送入口。</div>` : "")}
    ${personal ? `<div class="ac-meta">发件邮箱：${esc(m.personal_release?.mailbox_address || "本人专属邮箱")} · ${legacyRestorable ? "旧版签名已匹配，可直接批准" : m.personal_release?.schedule_available ? "4193 定时通道已就绪" : "审核需进一步核验"}</div>` : ""}
    ${retiredUnbound ? '<div class="ac-meta">审批时会先安全校验并绑定本人邮箱；旧批准不沿用。批准本身不会发送或定时。</div>' : ""}
    ${personal && m.ai_metadata?.step6_migrated_legacy ? '<div class="ac-meta">旧 4192 排程已迁入审核；原时间保留，批准最终版本后自动提交4193定时队列</div>' : ""}
    ${personal && m.outbound_parent_verified ? '<div class="ac-meta">原开发信的真实发件 Message-ID 和回复引用已匹配；此第 7 天跟进可沿原线程审核</div>' : ""}
    ${personal && (m.in_reply_to || parseList(m.references_json).length) && !m.reply_to_inbound_id && !m.outbound_parent_verified ? '<div class="alert bad">当前回复缺少可验证的原始来信或已发件记录，不得批准或发送；请在 CRM 中核对真实历史线程。</div>' : ""}
    ${personal && !legacyRestorable && m.personal_release?.signature_configured === false ? `<button class="mini" data-approval-open-personal-signature="${esc(m.id)}">设置本人邮箱签名</button>` : ""}
    ${handoffState && !handoffPending ? `<div class="ac-meta">个人定时状态：<b>${esc(({prepared:"等待本人确认入队",in_flight:"正在核对远端队列",accepted:"已进入个人定时队列",delivery_unknown:"投递结果待核实",cancel_requested:"取消请求待核实",cancelled:"已取消，原编号封存"})[handoffState] || handoffState)}</b></div>` : ""}
    ${ambiguousFailure ? '<div class="alert warn">SMTP 连接中断发生在发送阶段，不能证明邮件没有送达。此处禁止直接重发，请先核查邮件服务与 Sent 文件夹。</div>' : ""}
    ${queued || failed ? `<div class="ac-meta">队列状态：<b>${esc(m.remote_delivery_unconfirmed ? "4193 投递未确认 / CRM 未同步" : m.status || "—")}</b>${m.email_mcp_msgid ? ` · Job/Msg ID：<code>${esc(m.email_mcp_msgid)}</code>` : ""}${m.scheduled_at ? ` · 入队：${esc(String(m.scheduled_at).slice(0,19))}` : ""}</div>` : ""}
    ${m.delivery_status === "smtp_presend_retry_pending" && m.status === "scheduled" ? `<div class="alert warn">SMTP 连接/登录暂不可用，原审批版本已进入持久化重试队列，未发送；仅发送前失败可自动重试，投递结果不确定时会锁定，不会重复发送。</div>` : ""}
    ${m.crm_event_id ? `<div class="ac-meta">CRM 发送事件：<code>${esc(m.crm_event_id)}</code>${m.sent_at ? ` · ${esc(String(m.sent_at).slice(0,19))}` : ""}</div>` : ""}
    ${m.status === "delivery_unconfirmed" ? `<div class="alert warn">已核查 SMTP 持久任务及 Sent 文件夹，仍无法确认客户是否收到。此记录保留错误证据，不计入已发送，也不会自动重发。</div>` : ""}
    ${m.remote_delivery_unconfirmed === true ? '<div class="alert bad"><b>4193 物理队列：投递结果未确认</b>。这封邮件已到期且只能执行一次；CRM 仍显示 scheduled 是因业务回执未更新。严禁取消后重发；请核对 Sent 和收件箱，不计入已发送。</div>' : ""}
    ${sentReviewHtml}
    ${m.status === "delivery_unconfirmed" && m.ai_metadata?.replacement_review_draft_id ? '<div class="alert">已另建谨慎衔接邮件 <b>' + esc(m.ai_metadata.replacement_review_draft_id) + '</b>（见上方「待审核」）。这是独立的新版本，必须重新人工审批；旧版仍锁定、不重发。</div>' : ""}
    ${m.ai_metadata?.workflow === "manual_followup_after_ambiguous_smtp_delivery" ? '<div class="alert warn">前一封邮件 ' + esc(m.ai_metadata.prior_email_id || "") + ' 的 SMTP 投递结果不确定。本稿采用简短衔接措辞，避免重复完全相同的内容；本稿尚未发送，必须审核批准后才能按计划发送。</div>' : ""}
    ${m.error ? `<div class="alert ${m.status === "delivery_unconfirmed" || m.delivery_status === "smtp_presend_retry_pending" ? "warn" : "bad"}">${m.delivery_status === "smtp_presend_retry_pending" ? "网络恢复进度" : "原始错误"}：${esc(m.error)}</div>` : ""}
    <div class="ac-meta">content_hash：<code>${esc(hash ? hash.slice(0,20) + "…" : "未生成")}</code>
      ${approved && m.approved_by ? ` · 批准人 ${esc(m.approved_by)}` : ""}
      ${approved && m.approved_at ? ` · ${esc(String(m.approved_at).slice(0,16))}` : ""}
    </div>
    ${contextStale ? `<div class="alert bad">客户在该草稿之后已有更新回复；此回复草稿已失效，不能继续批准或发送。请处理最新客户回复。</div>` : ""}
    ${m.country_policy_warning && !engagementOwnerTest ? `<div class="alert warn">国家销售偏好提醒：${esc(m.customer_country || "该国家")} · 仅供参考，不影响正常审批。退订、退信、真正禁联及独立贸易合规限制仍然有效。</div>` : ""}
    ${m.customer_excluded && !m.country_policy_warning && !m.owner_manual_intake_release ? `<div class="alert bad">客户已排除：审批/发送前必须处理。</div>` : ""}
    ${m.customer_merged_into ? `<div class="alert bad">客户已合并到 ${esc(m.customer_merged_into)}。</div>` : ""}
    ${m.contact_do_not_send ? `<div class="alert bad">当前联系人已标记禁止发送。</div>` : ""}
    ${m.contact_verify_result && m.contact_verify_result !== "通过" && !(engagementOwnerTest && m.contact_verify_result === "待核验") ? `<div class="alert warn">联系人邮箱核验：${esc(m.contact_verify_result)}</div>` : ""}
    ${manualMx && !(engagementOwnerTest && !mxProof?.status) ? `<div class="alert ${mxProof?.status === "blocked" ? "bad" : "warn"}">人工收件邮箱技术核验：
      ${mxProof?.status === "blocked" ? "检测到邮箱无效或已禁止联系；请修改收件人再核验" : mxProof?.status === "warning" ? "DNS/MX 暂时无法确认，请稍后重试" : mxProof?.status === "ok" ? "邮箱格式及 MX 正常（不保证具体邮箱存在）" : "尚未核验；审批时也会自动查询"}
      ${mxProof?.checked_at ? " · " + esc(mxProof.checked_at) + " 北京时间" : ""}
      ${mxProof?.results?.length ? '<div class="faint">' + mxProof.results.map(x => esc((x.email || "收件人") + "：" + (x.status === "ok" ? "MX 正常" : x.status === "blocked" ? "阻止" : x.status === "internal" ? "公司内部邮箱" : "待复核") + " · " + (x.reason || ""))).join("；") + '</div>' : ""}
    </div>` : ""}
    ${approvalSourceHtml(m)}
    ${replyContextPreviewHtml(m)}
    ${bodyBlock}
    ${approvalAttachmentHtml(m)}
    <div class="ac-actions">
      <button class="mini" data-approval-open="${esc(m.customer_id)}">打开客户</button>
      <button class="mini" data-approval-preview="${esc(m.id)}">预览邮件</button>
      ${parallelInfoActionHtml(m)}
      ${["draft","awaiting_approval"].includes(m.status) && !m.review_held_at ? `<button class="mini" data-approval-hold="${esc(m.id)}">挂起</button>` : ""}
      ${["draft","awaiting_approval"].includes(m.status) && !approved &&
          !m.approved_at && !m.scheduled_at && !m.sent_at &&
          !m.smtp_message_id && !m.email_mcp_msgid &&
          /^(?:info|enquiry|inquiry|contact)@/i.test(String(m.to_addr || "")) ?
        `<button class="mini" data-approval-pause-info-research="${esc(m.id)}">暂停通用邮箱跟进 · 背调采购联系人</button>` : ""}
      ${failed && /read operation timed out|connection unexpectedly closed|smtp.*timed out/i.test(String(m.error || "")) && m.smtp_message_id ? `<button class="mini primary" data-approval-park-uncertain="${esc(m.id)}">关闭失败待办（保留记录）</button>` : ""}
      ${failed && /^SMTP pre-send connection\/login failed:/.test(String(m.error || "")) ? `<button class="mini primary" data-approval-recover-presend="${esc(m.id)}">发送前故障 · 新建审核稿</button>` : ""}
      ${["draft","awaiting_approval","approved"].includes(m.status) && !handoffLocked ? `<button class="mini" data-approval-edit="${esc(m.id)}">编辑</button>` : ""}
      ${["draft","awaiting_approval"].includes(m.status) && !m.review_held_at && !handoffLocked && !m.approved_at && !m.approved_content_hash && !m.scheduled_at && !m.sent_at && !m.email_mcp_msgid && !m.smtp_message_id ? `<button class="mini" data-approval-ai-rewrite="${esc(m.id)}">AI 重新撰写</button>` : ""}
      ${manualMx && ["draft","awaiting_approval","approved"].includes(m.status) ? `<button class="mini" data-approval-verify-recipients="${esc(m.id)}">验证邮箱格式 / MX</button>` : ""}
      ${(retiredUnbound || m.status === "awaiting_approval" || m.status === "draft") && (personal || retiredUnbound) ? `<button class="mini primary" data-approval-approve="${esc(m.id)}"${attachmentBlocked ? ' disabled title="附件检查未通过"' : ""}>${retiredUnbound && m.status === "approved" ? "绑定本人邮箱并批准排程" : "批准并定时发送"}</button>` : ""}
      ${!personal && !retiredUnbound && ["awaiting_approval","draft"].includes(m.status) ? '<div class="ac-meta">旧发件邮箱尚未完成 4193 本人身份绑定，不能使用退役通道批准排程</div>' : ""}
      ${personal && !m.approval_available && ["draft","awaiting_approval"].includes(m.status) ? `<button class="mini" data-approval-preflight="${esc(m.id)}">查看原因</button>` : ""}
      ${canRefreshLocalTime ? `<button class="mini" data-approval-refresh-local="${esc(m.id)}">${localLocationMissing ? "确认国家／时区并更新时间" : "更新至最近工作时间"}</button>` : ""}
      ${!m.manual_send_time_override && m.send_at_beijing && !plannedExpired && ["draft","awaiting_approval","approved"].includes(m.status) && !handoffLocked ? `<button class="mini" data-approval-confirm-manual-time="${esc(m.id)}">确认按此北京时间发送</button>` : ""}
      ${approved && m.send_at_beijing && !plannedExpired && (!personal || m.schedule_available || handoffCanContinue) ? `<button class="mini primary" data-approval-schedule="${esc(m.id)}">${handoffState === "needs_reconcile" ? "核对排程回执" : handoffState === "prepared" ? "完成未提交的定时交接" : "补齐旧版未入队排程"}</button>` : ""}
      ${approved && handoffReadOnlyCheck && (handoffState === "in_flight" || plannedExpired) ? `<button class="mini" data-approval-reconcile-handoff="${esc(m.id)}">仅核对4193排程回执</button>` : ""}
      ${approved && m.send_at_beijing && !plannedExpired && personal && !m.schedule_available && !handoffState ? `<button class="mini" disabled title="${esc(m.schedule_block_reason || "当前员工邮箱定时服务尚未就绪")}">本人定时发送暂不可用</button>` : ""}
      ${(approved || safeFailedRetry) && m.send_at_beijing && plannedExpired && !handoffLocked ? `<button class="mini" data-approval-reschedule="${esc(m.id)}">重新设定时间</button>` : ""}
      ${safeFailedRetry && m.send_at_beijing && !plannedExpired && !personal ? `<button class="mini primary" data-approval-schedule="${esc(m.id)}">安全核验并重新定时</button><button class="mini" data-approval-reschedule="${esc(m.id)}">重新设定时间</button>` : ""}
      ${safeFailedRetry && !m.send_at_beijing ? `<button class="mini primary" data-approval-reschedule="${esc(m.id)}">设定发送时间</button>` : ""}
      ${m.status === "scheduled" && !m.remote_delivery_unconfirmed && (!personal || m.cancel_available) ? `<button class="mini danger" data-approval-cancel="${esc(m.id)}">取消定时</button>` : ""}
      ${m.status === "scheduled" && personal && !m.cancel_available ? '<button class="mini" disabled title="个人定时取消回执暂不可用；请勿使用旧邮箱通道取消">个人定时取消暂不可用</button>' : ""}
      ${approved && (!personal || !handoffState) ? `<button class="mini" data-approval-revoke="${esc(m.id)}">撤销批准</button>` : ""}
      ${["draft","awaiting_approval","approved"].includes(m.status) && !handoffLocked ? `<button class="mini danger" data-approval-delete="${esc(m.id)}">删除</button>` : ""}
      ${approved && !personal && !plannedExpired && !aq04Pilot ? `<button class="mini primary" data-approval-send="${esc(m.id)}"${immediateSendOps.get(m.id)?.busy ? ' disabled title="发送请求正在核对；不能重复提交"' : ""}>立即发送</button>` : ""}
      ${(approved || safeFailedRetry) && !personal && m.send_at_beijing && plannedExpired && !aq04Pilot ? `<button class="mini primary" data-approval-send-expired="${esc(m.id)}"${immediateSendOps.get(m.id)?.busy ? ' disabled title="发送请求正在核对；不能重复提交"' : ""}>立即发送</button>` : ""}
    </div>
  </div>`;
}

function heldEmailExplanation(m) {
  const handoff = m.manual_info_handoff;
  if (handoff) {
    const labels = {
      research:"采购联系人研究中",
      verifying:"联系人证据核验中",
      ready:"已核实新联系人，准备独立首封",
      generation_retry:"新首封生成未完成，受控重试中",
      drafted:"已生成新联系人独立首封，等待人工审批",
      no_contact:"研究期结束，未核实可用新采购联系人",
      needs_human:"需要负责人复核联系人或客户状态",
      closed:"该研究请求已结束",
    };
    const status=labels[handoff.state]||"处理中";
    return {
      reason:"负责人主动暂停当前通用邮箱跟进；"+status,
      next:handoff.new_email_id
        ? "已生成 "+handoff.new_email_id+"；请到待审批队列审核新联系人的独立邮件"
        : handoff.state==="no_contact"
          ? "没有合格采购联系人；保留旧邮件挂起，由负责人决定是否继续研究或恢复原渠道"
          : "采购研究及当前任职、真实邮箱核验；截止 "+(handoff.deadline_date||"待确认"),
      resume:"不会自动恢复旧 info 线程，也不会自动批准或发送新首封",
      canResume:false,
    };
  }
  const audit = String(m.hold_audit_reason || "").trim();
  if (audit === "Original recipient priority: replacement verification in progress") return {
    reason: "原始资料联系人优先：旧稿已保护",
    next: "优先核验原始名片或资料联系人，核验通过后生成新待审邮件",
    resume: "新稿成功后撤销旧稿；未成功则保留旧稿供复核，不会自动发送",
    canResume: false,
  };
  const review = m.generic_mailbox_review || {};
  const why = String(review.reason || "");
  const company = String(m.customer_name || "");
  const sales = why === "sales_referral_prohibited";
  const identity = /企业.*(?:身份|误判)|身份.*(?:待核|误判)|主体.*核实/.test(audit)
    || /^(?:AO[-_ ]?\d+|UV[-_ ]?\d+|HALS[-_ ]?\d+)$/i.test(company);
  const referral = /历史客户.*(?:采购|转介)|原采购联系路线/.test(audit);
  const repeat = /跟进商务质量|重复.*(?:采购|转介)/.test(audit);
  const manual = /^(?:本人|人工)挂起/.test(audit) && !why;
  if (identity) return {
    reason: audit || "企业身份或业务类型尚未核实",
    next: "先核实真实公司身份和官网业务，再决定是否继续开发以及核验哪个联系人",
    resume: "主体身份和联系人均核验后生成新待审稿；原错误稿不自动恢复",
    canResume: false,
  };
  if (referral) return {
    reason: audit || "已有采购转介记录，旧公共邮箱不宜再联系",
    next: "核验已有采购转介的联系人和发送历史，不得重复向通用邮箱索要转介",
    resume: "核实有效采购联系人后生成新待审稿",
    canResume: false,
  };
  if (sales) return {
    reason: "销售、出口或营销邮箱禁止作为新开发采购转介" + (audit && !audit.includes("低优先级") ? "；" + audit : ""),
    next: "由 CRM 继续核验具名采购、相关技术或真正适合的公司联系渠道；已有发送线程按原线程跟进",
    resume: "只有合格的新收件人通过独立核验并生成新待审稿，旧稿才可撤销；不会直接恢复销售邮箱",
    canResume: false,
  };
  if (repeat) return {
    reason: audit || "跟进内容重复，需检查真实沟通历史",
    next: "检查已有发信和回复，改用实际产品应用或询价需求推进",
    resume: "历史内容及自然商务策略复核完成后，生成新的人工待审版本",
    canResume: false,
  };
  if (manual) return {
    reason: audit,
    next: "由负责人核实当前联系限制、草稿内容与发送计划",
    resume: "仅负责人确认后才可手动恢复；恢复仍需重新人工审批，绝不直接发送",
    canResume: true,
  };
  if (why === "bounded_contact_research" && audit.includes("低优先级通用邮箱稿进入限时联系人复查")) return {
    reason: "enquiry/info 通用邮箱正在等待采购联系人研究；并非退信或禁联",
    next: "建议优先核验具名采购联系人；负责人也可明确选择继续审核原通用邮箱草稿",
    resume: "人工确认后恢复待审核，仍须单独批准及排程，不会自动发送",
    canResume: true,
  };
  return {
    reason: audit || (why ? "正在复核：" + why : "原稿已挂起，待进一步核验"),
    next: "查看客户档案、联系人来源和已有邮件，补齐真实核验信息",
    resume: "解除原始挂起原因并经过独立检查后，才能形成可审核的邮件",
    canResume: false,
  };
}

function heldApprovalCardHtml(m) {
  const guidance = heldEmailExplanation(m);
  return `<div class="held-approval-row" data-approval-card="${esc(m.id)}">
    <div class="held-approval-info">
      <b>${esc(m.subject || "（无主题草稿）")}</b> <span class="pill warn">已挂起</span>
      <div class="ac-meta">${esc(m.customer_name || m.customer_id)}${m.customer_country ? " · " + esc(m.customer_country) : ""} · To：${esc(m.to_addr || "未填写")}</div>
      <div class="ac-meta">${esc(m.id)} · 挂起于 ${esc(String(m.review_held_at || "").slice(0, 16))} · 原文与审计保留 · 不计入待审批</div>
      <div class="ac-meta"><b>挂起原因：</b>${esc(guidance.reason)}</div>
      <div class="ac-meta"><b>下一步：</b>${esc(guidance.next)}</div>
      <div class="ac-meta"><b>恢复条件：</b>${esc(guidance.resume)}</div>
    </div>
    <div class="held-approval-actions">
      <button class="mini" data-approval-open="${esc(m.customer_id)}">打开客户</button>
      <button class="mini" data-approval-preview="${esc(m.id)}">查看原邮件</button>
      ${guidance.canResume ? `<button class="mini" data-approval-resume="${esc(m.id)}">人工恢复待审核</button>` : ""}
    </div>
  </div>`;
}

let heldEmailsPage = 1;
let heldEmailsFilter = "";
// Independent destination; never count held mail as approval work. It reuses
// the signed owner-scoped API rather than querying another worker's mailbox.
async function renderHeldEmails(options = {}) {
  const body = $("#heldEmailsBody");
  if (!body) return;
  body.innerHTML = '<div class="empty">加载挂起邮件…</div>';
  try {
    const data = await guard(() => api("/api/email-approvals?sent_history_limit=0"));
    approvalItems = data.items || [];
    const held = approvalItems
      .filter(x => ["draft", "awaiting_approval"].includes(x.status) && !!x.review_held_at)
      .sort((a,b) => String(b.review_held_at || "").localeCompare(String(a.review_held_at || "")) || String(b.id).localeCompare(String(a.id)));
    const focusId = String(options.focusId || "");
    if (focusId) {
      heldEmailsFilter = "";
      const index = held.findIndex(x => x.id === focusId);
      heldEmailsPage = index >= 0 ? Math.floor(index / 10) + 1 : 1;
    }
    body.innerHTML = `
      <div class="approval-head">
        <div><h2>已挂起邮件 · ${held.length}</h2>
          <div class="faint">与正常待审批分开管理；只读查看原稿、挂起原因、下一步及恢复条件。不会自动批准、排程或发送。</div>
          <button type="button" class="mini" id="heldGoApprovals">返回待审批</button>
        </div>
      </div>
      <div class="filters" style="margin:12px 0">
        <input type="search" id="heldEmailSearch" autocomplete="off"
          placeholder="搜索客户 / EML 编号 / 收件邮箱 / 主题" aria-label="筛选挂起邮件">
      </div>
      <div id="heldEmailList"></div>
      <div id="heldEmailPager" class="row" style="margin:12px 0;align-items:center;flex-wrap:wrap"></div>`;
    body.querySelector("#heldGoApprovals")?.addEventListener("click", () => setView("approvals"));
    const input = body.querySelector("#heldEmailSearch");
    input.value = heldEmailsFilter;
    const draw = () => {
      const query = heldEmailsFilter.trim().toLocaleLowerCase();
      const filtered = held.filter(m => !query || [m.id,m.customer_id,m.customer_name,m.subject,m.to_addr]
        .some(value => String(value || "").toLocaleLowerCase().includes(query)));
      const totalPages = Math.max(1, Math.ceil(filtered.length / 10));
      heldEmailsPage = Math.max(1, Math.min(heldEmailsPage,totalPages));
      const page = filtered.slice((heldEmailsPage - 1) * 10, heldEmailsPage * 10);
      const list = body.querySelector("#heldEmailList");
      list.innerHTML = page.map(heldApprovalCardHtml).join("") ||
        '<div class="approval-empty">没有符合条件的挂起邮件。</div>';
      const pager = body.querySelector("#heldEmailPager");
      pager.innerHTML = `<button class="mini" type="button" id="heldPrev" ${heldEmailsPage<=1?"disabled":""}>上一页</button>
        <span class="faint">${filtered.length} 封 · 第 ${heldEmailsPage}/${totalPages} 页</span>
        <button class="mini" type="button" id="heldNext" ${heldEmailsPage>=totalPages?"disabled":""}>下一页</button>
        <label class="faint">跳转 <input id="heldPageJump" type="number" min="1" max="${totalPages}" value="${heldEmailsPage}"
          style="width:68px" aria-label="挂起列表指定页码"></label>
        <button class="mini" type="button" id="heldJump">跳转</button>`;
      pager.querySelector("#heldPrev")?.addEventListener("click", () => {heldEmailsPage--;draw();});
      pager.querySelector("#heldNext")?.addEventListener("click", () => {heldEmailsPage++;draw();});
      pager.querySelector("#heldJump")?.addEventListener("click", () => {
        heldEmailsPage = Math.max(1,Math.min(totalPages,Number(pager.querySelector("#heldPageJump")?.value || 1)));
        draw();
      });
      list.querySelectorAll("[data-approval-open]").forEach(button => button.addEventListener(
        "click", () => openCustomerFromAnywhere(button.dataset.approvalOpen)));
      list.querySelectorAll("[data-approval-preview]").forEach(button => button.addEventListener(
        "click", async () => {
          try { await openEmailPreview(button.dataset.approvalPreview); }
          catch (err) { toast("邮件预览失败：" + (err.message || err), "bad"); }
        }));
      list.querySelectorAll("[data-approval-resume]").forEach(button => button.addEventListener(
        "click", async () => {
          const id = button.dataset.approvalResume;
          if (!confirm("确认已核对收件人和挂起原因，明确恢复原稿到待审核？优先使用具名采购联系人。本操作不会批准、排程或发送。")) return;
          button.disabled = true;
          try {
            await post(`/api/email-outbox/${encodeURIComponent(id)}/resume-review`,{});
            toast("已恢复到待审批，仍需重新审核", "ok");
            await renderHeldEmails();
          } catch (err) {
            toast("恢复失败：" + (err.message || err), "bad");
            button.disabled = false;
          }
        }));
    };
    input.addEventListener("input", () => {
      heldEmailsFilter = input.value;
      heldEmailsPage = 1;
      draw();
    });
    draw();
    if (focusId) {
      const card = body.querySelector(`[data-approval-card="${CSS.escape(focusId)}"]`);
      if (card) { card.style.outline = "2px solid currentColor"; card.scrollIntoView({block:"center"}); }
      else toast("当前挂起列表未找到该邮件，或不属于本员工", "bad");
    }
  } catch (err) {
    body.innerHTML = '<div class="alert bad">挂起邮件读取失败：' + esc(err.message || err) + '</div>';
  }
}

function scheduledApprovalCardHtml(m) {
  const sendAt = esc(String(m.send_at_beijing || "—").slice(0, 16));
  const updatedAt = esc(String(m.updated_at || m.created_at || "").slice(0, 16) || "—");
  const queueState = m.status === "sending" ? "发送处理中" :
    m.delivery_status === "smtp_presend_retry_pending" ? "SMTP 连接中断 · 安全重试中" : "已进入定时队列";
  const deferred = m.delivery_status === "smtp_presend_retry_pending";
  const retryAt = String(m.error || "").match(/20\d{2}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}/)?.[0] || "";
  return `<details class="approval-card scheduled-compact approved" data-approval-card="${esc(m.id)}">
    <summary class="scheduled-card-summary">
      <div class="scheduled-card-main">
        <div class="scheduled-card-title">${esc(m.subject || "（无主题草稿）")}</div>
        <div class="scheduled-card-customer">
          <span class="ac-customer" data-approval-open="${esc(m.customer_id)}">${esc(m.customer_name || m.customer_id)}</span>
          ${m.customer_country ? ` · ${esc(m.customer_country)}` : ""}
          · ${esc(m.id)}
        </div>
      </div>
      <div class="scheduled-card-side">
        <span class="ac-send-time">${deferred ? esc(retryAt || "等待恢复") : sendAt}</span>
        <span class="pill ${deferred || m.status === "sending" ? "warn" : "ok"}">${queueState}</span>
        <span class="scheduled-card-expand">详情</span>
      </div>
    </summary>
    <div class="scheduled-card-details">
      <div class="ac-meta">To：<b>${esc(m.to_addr || "未填写")}</b>${m.cc ? ` · CC：${esc(m.cc)}` : ""}</div>
      ${m.contact_name || m.contact_email ? `<div class="ac-meta">联系人：${esc(m.contact_name || "")} ${esc(m.contact_email || "")}</div>` : ""}
      <div class="ac-meta">${deferred ? "原计划发送" : "计划发送"}（北京）：<span class="ac-send-time">${sendAt}</span> · 更新 ${updatedAt}</div>
      ${deferred ? `<div class="alert warn">连接/登录阶段中断，邮件尚未发送。原审批邮件保持在持久化安全重试队列，${retryAt ? "下一次尝试约 " + esc(retryAt) + "（北京时间）" : "等待邮件服务恢复"}。如果不能证明故障发生在投递前，则不会自动重发。</div>` : ""}
      <div class="ac-meta">队列状态：<b>${esc(m.remote_delivery_unconfirmed ? "4193 投递未确认 / CRM 未同步" : m.status || "—")}</b>${m.email_mcp_msgid ? ` · Job/Msg ID：<code>${esc(m.email_mcp_msgid)}</code>` : ""}${m.scheduled_at ? ` · 入队：${esc(String(m.scheduled_at).slice(0, 19))}` : ""}</div>
      ${m.error && !deferred ? `<div class="alert bad">错误：${esc(m.error)}</div>` : ""}
      <div class="ac-actions">
        <button class="mini" data-approval-open="${esc(m.customer_id)}">打开客户</button>
        <button class="mini" data-approval-preview="${esc(m.id)}">预览邮件</button>
        ${m.status === "scheduled" ? `<button class="mini danger" data-approval-cancel="${esc(m.id)}">取消定时</button>` : ""}
      </div>
    </div>
  </details>`;
}

let sentHistoryOnlyOpened = false;
function sentHistoryHtml(m, index = 0) {
  const sentAt = String(m.sent_at || m.updated_at || "").slice(0, 19) || "—";
  const isBounced = m.delivery_status === "bounced";
  const openRequests = isBounced ? 0 : Math.max(0, Number(m.open_requests || 0));
  const clickRequests = isBounced ? 0 : Math.max(0, Number(m.click_requests || 0));
  const hasTracking = m.tracking_enabled !== null && m.tracking_enabled !== undefined;
  const tracking = isBounced
    ? ""
    : openRequests
    ? `<span class="pill ok sent-history-open-pill" title="记录到 ${openRequests} 次追踪图片请求，可能包含邮箱代理或自动预加载，不能证明客户本人阅读">👁 打开请求 ${openRequests}</span>`
    : hasTracking && Number(m.tracking_enabled) === 1
      ? '<span class="pill warn" title="追踪已开启，但尚未收到图片打开请求；不能据此判断未阅读">👁 追踪中</span>'
      : '<span class="pill" title="这封邮件未启用当前追踪，无法判断是否被阅读">未追踪</span>';
  const clicks = clickRequests
    ? `<span class="pill ok" title="链接请求也可能是邮件安全扫描，不代表真实兴趣">↗ 链接请求 ${clickRequests}</span>` : "";
  const lastOpen = openRequests && m.last_open_utc
    ? `<span class="sent-history-meta">最近打开请求：${esc(engagementBeijingTime(m.last_open_utc))}</span>` : "";
  const delivery = m.delivery_status === "bounced"
    ? '<span class="pill bad">已退信</span>'
    : ["temporary_delivery_failure","partial_temporary_delivery_failure","temporary_delivery_pending"].includes(m.delivery_status)
      ? '<span class="pill warn">'+(m.delivery_status==='temporary_delivery_pending'?'投递延迟':'临时投递失败')+'</span>'
    : m.delivery_status === "partial_smtp_refusal"
      ? '<span class="pill bad">SMTP部分拒绝</span>' 
    : m.delivery_status === "partial_bounce"
      ? '<span class="pill warn">部分退信</span>'
      : '<span class="pill ok">已发送</span>';
  const archive = m.status === "sent_archive_failed" || m.archive_status === "failed"
    ? '<span class="pill warn">归档异常</span>' : "";
  return `<div class="sent-history-row" data-sent-opened="${openRequests ? "1" : "0"}"
    data-sent-index="${index}" data-open-last="${esc(m.last_open_utc || "")}" 
    ${sentHistoryOnlyOpened && !openRequests ? "hidden" : ""}>
    <div class="sent-history-main">
      <div class="sent-history-title">${esc(m.subject || "（无主题）")} ${delivery} ${tracking} ${clicks} ${archive}<button class="mini" data-approval-preview="${esc(m.id)}">预览邮件</button></div>
      <div class="sent-history-meta">
        <button class="history-customer" data-approval-open="${esc(m.customer_id)}">${esc(m.customer_name || m.customer_id)}</button>
        ${m.customer_country ? ` · ${esc(m.customer_country)}` : ""}
        · To：${esc(m.to_addr || "—")}
        ${m.cc ? ` · CC：${esc(m.cc)}` : ""}
      </div>
      <div class="sent-history-meta">
        ${m.contact_name || m.contact_email ? `联系人：${esc(m.contact_name || "")} ${esc(m.contact_email || "")} · ` : ""}
        SMTP：${esc(m.smtp_status || "—")}
        ${m.last_bounce_reason ? ` · 退信：${esc(m.last_bounce_reason)}` : ""}
        · ${esc(m.id)}
      </div>
      ${lastOpen}
      ${parallelInfoActionHtml(m)}
    </div>
    <div class="sent-history-time">${esc(sentAt)}</div>
  </div>`;
}

function whatsappApprovalCardHtml(m) {
  const approved = m.approval_valid === true && m.status === "approved";
  const queued = ["scheduled", "sending"].includes(m.status);
  const contextStale = m.reply_assist_status === "stale";
  const attention = m.status === "failed" || m.status === "awaiting_confirmation" || contextStale || !!m.needs_attention;
  const statePill =
    m.status === "scheduled" ? '<span class="pill ok">插件定时队列</span>' :
    m.status === "sending" ? '<span class="pill ok">插件执行中</span>' :
    m.status === "awaiting_confirmation" ? '<span class="pill warn">发送结果待确认</span>' :
    m.status === "failed" ? '<span class="pill bad">执行失败</span>' :
    approved ? '<span class="pill ok">批准有效</span>' :
    '<span class="pill warn">待批准</span>';
  const message = String(m.message || "");
  const messageBlock = isLongText(message)
    ? `<div class="ac-body"><div class="msg-preview">${esc(previewOf(message))}</div>${detailButton(message, "WhatsApp 待发送正文", [
        m.customer_name ? "客户：" + m.customer_name : "",
        m.recipient_name ? "显示名称：" + m.recipient_name : "",
        m.phone_e164 ? "号码：+" + m.phone_e164 : "",
      ])}</div>`
    : `<div class="ac-body">${esc(message)}</div>`;
  return `<div class="approval-card wa-approval-card ${attention ? "attention" : (queued || approved ? "approved" : "awaiting")}" data-wa-card="${esc(m.id)}">
    <div class="ac-top">
      <div>
        <div class="ac-title"><span class="pill wa-channel">WhatsApp</span> ${esc(m.recipient_name || "未填写显示名称")} ${statePill}${contextStale ? ' <span class="pill bad">回复上下文已过期</span>' : ""}</div>
        <div class="ac-meta"><span class="ac-customer" data-wa-open="${esc(m.customer_id)}">${esc(m.customer_name || m.customer_id)}</span>
          ${m.customer_country ? ` · ${esc(m.customer_country)}` : ""} · ${esc(m.id)}</div>
      </div>
      <div class="ac-meta">更新 ${esc(String(m.updated_at || m.created_at || "").slice(0,19) || "—")}</div>
    </div>
    <div class="ac-meta">显示名称：<b>${esc(m.recipient_name || "—")}</b> · 号码：<b>+${esc(m.phone_e164 || "")}</b></div>
    <div class="ac-meta">计划发送（北京）：<b>${esc(m.send_at_beijing || "—")}</b> · 执行方式：${m.mode === "auto_send" ? "自动发送" : "到点预填，人工发送"}</div>
    ${m.task_action ? `<div class="ac-meta">关联待办：${esc(m.task_action)}${m.task_id ? ` · ${esc(m.task_id)}` : ""}</div>` : ""}
    ${queued || m.status === "failed" || m.status === "awaiting_confirmation" ? `<div class="ac-meta">Bridge：${esc(m.bridge_task_id || "—")} · 插件状态：<b>${esc(m.extension_status || m.status || "—")}</b></div>` : ""}
    ${m.sent_event_id ? `<div class="ac-meta">CRM 发送事件：<code>${esc(m.sent_event_id)}</code>${m.executed_at ? ` · ${esc(String(m.executed_at).slice(0,19))}` : ""}</div>` : ""}
    ${contextStale ? `<div class="alert bad">客户在该 WhatsApp 草稿之后已有更新回复；旧回复建议已失效。若任务已进入插件队列，请以取消/同步结果为准。</div>` : ""}
    ${m.error ? `<div class="alert bad">插件/排程错误：${esc(m.error)}</div>` : ""}
    ${["failed","missed"].includes(m.status) && m.retry_reason ? `<div class="alert ${m.retry_state === "retryable" ? "warn" : "bad"}">失败处置：${esc(m.retry_reason)}</div>` : ""}
    ${whatsappApprovalSourceHtml(m)}
    ${replyContextPreviewHtml(m)}
    ${messageBlock}
    <div class="ac-meta">content_hash：<code>${esc(String(m.content_hash || "").slice(0,20))}…</code>
      ${m.approved_by ? ` · 批准人 ${esc(m.approved_by)}` : ""}
      ${m.approved_at ? ` · ${esc(String(m.approved_at).slice(0,16))}` : ""}</div>
    <div class="ac-actions">
      <button class="mini" data-wa-open="${esc(m.customer_id)}">打开客户</button>
      ${["draft","awaiting_approval","approved"].includes(m.status) ? `<button class="mini" data-wa-edit="${esc(m.id)}">编辑</button>` : ""}
      ${["draft","awaiting_approval"].includes(m.status) ? `<button class="mini primary" data-wa-approve="${esc(m.id)}">批准此版本</button>` : ""}
      ${approved ? `<button class="mini primary" data-wa-schedule="${esc(m.id)}">${m.bridge_request_hash ? "确认安全重排" : "调用插件定时发送"}</button>` : ""}
      ${["failed","missed"].includes(m.status) && !m.sent_event_id && m.bridge_task_id && ["failed","missed"].includes(m.extension_status) ? `<button class="mini primary" data-wa-reschedule="${esc(m.id)}">设置重发时间并重新审批</button>` : ""}
      ${m.status === "scheduled" ? `<button class="mini" data-wa-cancel="${esc(m.id)}">取消排程</button>` : ""}
      ${["scheduled","sending","awaiting_confirmation","failed"].includes(m.status) ? `<button class="mini" data-wa-sync="${esc(m.id)}">同步插件状态</button>` : ""}
      ${["awaiting_confirmation","failed","missed"].includes(m.status) && !m.sent_event_id ? `<button class="mini primary" data-wa-verify-real="${esc(m.id)}">核验真实状态</button>${m.p1_attention_task_id ? `<button class="mini primary" data-wa-p1resolve="${esc(m.p1_attention_task_id)}">P1 确认发送结果</button>` : `<button class="mini" data-wa-manual-sent="${esc(m.id)}">人工确认已发送</button><button class="mini" data-wa-manual-unsent="${esc(m.id)}">确认未发送并关闭</button>`}` : ""}
    </div>
  </div>`;
}

async function openWhatsAppDraftForm(draft) {
  $("#modal").className = "modal";
  $("#modal").innerHTML = `
    <div class="modal-card detail-card">
      <h3>编辑 WhatsApp 待发送消息 · ${esc(draft.customer_name || draft.customer_id)}</h3>
      <div class="alert ${draft.approval_valid ? "bad" : "warn"}">${draft.approval_valid
        ? "当前版本已批准。修改显示名称、号码、正文、时间或执行方式后，批准会自动失效。"
        : "保存只更新 CRM 待发记录，不会批准，也不会调用浏览器插件。"}</div>
      <div class="grid2">
        <label>收件人显示名称<input id="wae_name" value="${esc(draft.recipient_name || "")}" placeholder="必须与 WhatsApp 顶部显示名称一致"></label>
        <label>国际号码<input id="wae_phone" value="${esc(draft.phone_e164 || "")}" placeholder="如 5545999591628"></label>
        <label>发送时间（北京时间）<input id="wae_time" type="datetime-local" value="${draftTimeInput(draft.send_at_beijing)}"></label>
        <label>执行方式<select id="wae_mode">
          <option value="auto_send"${draft.mode === "auto_send" ? " selected" : ""}>自动发送</option>
          <option value="confirm_before_send"${draft.mode === "confirm_before_send" ? " selected" : ""}>到点预填，人工发送</option>
        </select></label>
      </div>
      <label class="full">消息<textarea id="wae_message" rows="10">${esc(draft.message || "")}</textarea></label>
      <div class="hint">批准后仍需第二次点击「调用插件定时发送」，审批本身不会创建浏览器任务。</div>
      <div class="modal-actions"><button id="wae_cancel" class="ghost">取消</button><button id="wae_save" class="primary">保存</button></div>
    </div>`;
  $("#wae_cancel").addEventListener("click", closeModal);
  $("#wae_save").addEventListener("click", async () => {
    const btn = $("#wae_save"); btn.disabled = true;
    try {
      await patch(`/api/whatsapp-outbox/${draft.id}`, {
        recipient_name: $("#wae_name").value.trim(),
        phone_e164: $("#wae_phone").value.trim(),
        message: $("#wae_message").value,
        send_at_beijing: toTS($("#wae_time").value).slice(0,16),
        mode: $("#wae_mode").value,
      });
      closeModal(); toast("WhatsApp 待发消息已更新，请重新审核", "ok");
      await refreshApprovalsAfterAction();
    } catch (e) {
      toast("保存失败：" + e.message, "bad"); btn.disabled = false;
    }
  });
}

function focusApprovalTarget() {
  if (!approvalFocus) return;
  const attr = approvalFocus.channel === "whatsapp" ? "data-wa-card" : "data-approval-card";
  const target = $(`[${attr}="${CSS.escape(String(approvalFocus.id || ''))}"]`, $("#approvalsBody"));
  if (!target) {
    const held = approvalFocus.channel === "email" &&
      approvalItems.some(m => m.id === approvalFocus.id && m.review_held_at);
    if (held) {
      const emailId = approvalFocus.id;
      approvalFocus = null;
      setView("held", { renderHeld: false });
      void renderHeldEmails({ focusId: emailId });
      return;
    }
    toast(`未在当前发送队列中找到 ${approvalFocus.id || '目标记录'}；请先同步状态`, "bad");
    approvalFocus = null;
    return;
  }
  const auditParent = target.closest("#approvalAuditPanel");
  if (auditParent) auditParent.hidden = false;
  const terminalParent = target.closest("details.approval-terminal-history");
  if (terminalParent) terminalParent.open = true;
  const uncertainParent = target.closest("details.approval-uncertain-history");
  if (uncertainParent) uncertainParent.open = true;
  const banner = document.createElement("div");
  banner.className = "alert warn";
  banner.textContent = approvalFocus.note || (approvalFocus.sourceTaskId
    ? `P1 安全重排检查：${approvalFocus.id}。请重新核对卡片中的发送状态、批准版本和重试原因；只有页面显示安全重试按钮时才可继续。进入此页面本身不会执行发送。`
    : `已定位到 AI 分析生成的回复草稿 ${approvalFocus.id}。请核对原线程、收件人、主题和正文后再批准；进入此页面本身不会发送邮件。`);
  target.prepend(banner);
  target.style.outline = "2px solid currentColor";
  target.scrollIntoView({ behavior: "smooth", block: "center" });
  approvalFocus = null;
}

// Business lifecycle of delivery-unknown outbox records is independent of the
// queue widget. Hiding an audit-only record NEVER marks it sent or retryable.
// Real uncertain deliveries stay visible via one compact exception summary.
function classifyDeliveryReviewItems(items) {
  const uncertain = (items || []).filter(x => x.status === "delivery_unconfirmed");
  const auditOnly = uncertain.filter(x => {
    const testCustomer = String(x.customer_name || "").trim().toLowerCase() === "test";
    const syntheticTest = testCustomer && (
      /^CRM 4193 End-to-End Test\b/i.test(String(x.subject || "")) ||
      /^test$/i.test(String(x.subject || "").trim()));
    const superseded = x.ai_metadata?.delivery_sent_reconciliation?.conclusion ===
      "replacement_sent_confirmed";
    return syntheticTest || superseded;
  });
  return { auditOnly, actionable: uncertain.filter(x => !auditOnly.includes(x)) };
}

// Approval moves an email to a later queue section. On phones, preserving
// the previous scrollTop leaves the scheduling control far off-screen.
// Reveal the next human action without enqueueing or sending anything.
function revealApprovedEmailNextAction(body, emailId) {
  const card = body?.querySelector(`[data-approval-card="${CSS.escape(String(emailId || ""))}"]`);
  if (!card) return false;
  const selectors = ["[data-approval-schedule]", "[data-approval-refresh-local]",
    "[data-approval-reschedule]", "[data-approval-reconcile-handoff]"];
  const action = selectors.map(selector => card.querySelector(selector))
    .find(button => button && !button.disabled);
  card.classList.add("approval-next-step-highlight");
  if (action) {
    action.classList.add("approval-next-step-action");
    action.focus({ preventScroll: true });
  }
  (action || card).scrollIntoView({ behavior: "smooth", block: "center", inline: "nearest" });
  return !!action;
}

let approvalsRenderBusy = false;
let approvalsRenderQueued = false;
let approvalsNextActionToReveal = null;
async function renderApprovals(options = {}) {
  const body = $("#approvalsBody");
  if (!body) return;
  if (approvalsRenderBusy) { approvalsRenderQueued = true; return; }
  approvalsRenderBusy = true;
  const preservePosition = options.preservePosition !== false;
  const scrollPane = body.closest(".wide-pane");
  const oldScrollTop = scrollPane ? scrollPane.scrollTop : 0;
  const anchorId = options.anchorId || null;
  const anchorSelector = anchorId ? `[data-approval-card="${CSS.escape(anchorId)}"], [data-wa-card="${CSS.escape(anchorId)}"]` : null;
  const oldAnchor = anchorSelector ? body.querySelector(anchorSelector) : null;
  const oldAnchorTop = oldAnchor && scrollPane ? oldAnchor.getBoundingClientRect().top - scrollPane.getBoundingClientRect().top : null;
  const openHistory = !!body.querySelector("details.sent-history-section[open]");
  const openAuditPanel = !!body.querySelector("#approvalAuditPanel:not([hidden])");
  const hadContent = !!body.querySelector(".approval-head");
  // Do not blank a populated approval page while refreshing. That flash made
  // every approve/schedule action feel like a full page reload.
  if (!hadContent) body.innerHTML = `<div class="empty">加载待审批消息…</div>`;
  try {
  const [r, wr, recovery] = await Promise.all([
    guard(() => api("/api/email-approvals?sent_history_limit=100",{cache:"no-store"})),
    guard(() => api("/api/whatsapp-approvals")),
    api("/api/email-bounce-contact-recovery").catch(() => ({items: [], counts: {}})),
  ]);
  approvalItems = r.items || [];
  parallelResearchItems = r.parallel_research || [];
  waApprovalItems = wr.items || [];
  const terminalFailureHistory = r.terminal_failure_history || { total: 0, items: [] };
  const sentHistory = r.sent_history || [];
  const recentlyOpened = sentHistory.filter((m) => m.delivery_status !== "bounced" && Number(m.open_requests || 0) > 0).length;
  const ec = r.counts || {};
  const qev = r.email_verification || null;
  const wc = wr.counts || {};
  const c = {
    awaiting_approval: Number(ec.awaiting_approval || 0) + Number(wc.awaiting_approval || 0),
    draft: Number(ec.draft || 0) + Number(wc.draft || 0),
    approved: Number(ec.approved || 0) + Number(wc.approved || 0),
    scheduled: Number(ec.scheduled || 0) + Number(wc.scheduled || 0),
    attention: Number(ec.attention || 0) + Number(wc.attention || 0),
    sent: Number(ec.sent || 0) + Number(wc.sent || 0),
  };
  const awaiting = approvalItems.filter((x) => ["draft","awaiting_approval"].includes(x.status) && !x.review_held_at);
  // Post-cutover unbound drafts remain ordinary human approvals: on click
  // their owner is re-frozen first, then the newly hashed version is approved.
  const cutoverReapproval = approvalItems.filter((x) => x.legacy_unbound_cutover_blocked === true && x.status === "approved" && !x.review_held_at);
  const pendingNormal = [...awaiting, ...cutoverReapproval];
  const held = approvalItems.filter((x) => ["draft","awaiting_approval"].includes(x.status) && !!x.review_held_at);
  const approved = approvalItems.filter((x) => x.status === "approved" && x.approval_valid === true
    && !x.legacy_unbound_cutover_blocked);
  const scheduled = approvalItems.filter((x) => x.status === "scheduled");
  const sending = approvalItems.filter((x) => x.status === "sending");
  const failed = approvalItems.filter((x) => !x.review_held_at && x.status !== "delivery_unconfirmed"
    && !x.legacy_unbound_cutover_blocked
    && !["scheduled","sending"].includes(x.status)
    && !(x.status === "approved" && x.personal_handoff_state === "needs_reconcile")
    && (x.status === "failed" || (x.needs_attention_display === undefined
      ? x.needs_attention : x.needs_attention_display)));
  const deliveryLifecycle = classifyDeliveryReviewItems(approvalItems);
  const auditOnlyUncertain = deliveryLifecycle.auditOnly;
  const actionableUncertain = deliveryLifecycle.actionable;
  c.attention = Math.max(0, c.attention - auditOnlyUncertain.length);
  const waAwaiting = waApprovalItems.filter((x) => ["draft","awaiting_approval"].includes(x.status));
  // This page is the source of truth for items the signed operator can review.
  // Refresh the navbar immediately after loading both channel lists rather
  // than waiting for the next pulse or showing another employee's drafts.
  updateApprovalIndicator(pendingNormal.length + waAwaiting.length);
  body.innerHTML = `
    <div class="approval-head">
      <div>
        <h2>待审批消息</h2>
        <div class="faint">集中审核 Email 与 WhatsApp 待发内容。个人 4193 邮箱采用一次批准并定时排程；排程不等于已发送。</div>
        <button class="mini ghost" type="button" id="openQevOverview">QEV 邮箱核验${qev ? (qev.key_configured ? " · "+Number(qev.api_calls_today||0)+"/"+Number(qev.daily_limit||100) : " · 未配置") : ""}</button>
        <button class="mini ghost" type="button" id="openApprovalAudit">查看投递异常与历史记录</button>
        <button class="mini ghost" type="button" id="openParallelResearch">采购联系人独立研究 · ${parallelResearchItems.length} 项</button>
        <button class="mini ghost" type="button" id="openHeldEmails">查看已挂起邮件 · ${held.length}</button>
        <button class="mini ghost" type="button" id="jumpToOpenedSentHistory">👁 查看最近打开请求 · ${recentlyOpened}</button>
      </div>
      <div class="approval-kpis">
        <div class="approval-kpi"><span class="v">${pendingNormal.length + Number(wc.awaiting_approval || 0)}</span><span class="l">待批准</span></div>
        <div class="approval-kpi"><span class="v">${c.draft || 0}</span><span class="l">待完善</span></div>
        <div class="approval-kpi"><span class="v">${Number(ec.held || 0)}</span><span class="l">已挂起邮件</span></div>
        <div class="approval-kpi"><span class="v">${c.approved || 0}</span><span class="l">已批准待发送</span></div>
        <div class="approval-kpi"><span class="v">${c.scheduled || 0}</span><span class="l">定时队列</span></div>
        <div class="approval-kpi"><span class="v">${c.attention || 0}</span><span class="l">需人工处理</span></div>
        <div class="approval-kpi"><span class="v">${c.sent || 0}</span><span class="l">已发送</span></div>
        <div class="approval-kpi today-email-sent"><span class="v">${Number(ec.sent_today || 0)}</span><span class="l">今日邮件发送</span></div>
      </div>
    </div>
    ${actionableUncertain.length ? `<div class="alert warn" role="status">
      <b>实际客户投递尚未确认 · ${actionableUncertain.length} 封</b>
      <span>（${esc(actionableUncertain.slice(0,3).map(x=>x.customer_name || x.customer_id).join("、"))}${actionableUncertain.length > 3 ? " 等" : ""}）</span>
      <button class="mini" type="button" id="reviewUncertainDelivery">核查投递详情</button>
      <span class="faint">未确认前不计已发送、不自动重发、不启动后续跟进。</span>
    </div>` : ""}
    <div class="alert warn">Email 审批绑定 To / CC / Subject / 正文 / 附件 / 时间；WhatsApp 审批绑定显示名称 / 国际号码 / 正文 / 北京时间 / 执行方式。任何发送关键内容变化都会使批准失效；批准本身不会发送或排程。</div>
    <details class="approval-history">
      <summary>退信联系人补救 · 待处理 ${Number(recovery.active_count ?? (recovery.items || []).length)} 项</summary>
      <div class="faint">CRM 自动决策：有已核验的合格替代邮箱就独立生成待审批草稿；已通过其他联系人开发的直接结束旧补救；2 轮研究后仍无法安全联系的明确原因并结案。发件信誉、邮件路由及收件箱容量问题不视为客户无效。所有结案记录移到下方历史，不占待处理。</div>
      ${(recovery.active_items ?? recovery.items ?? []).some(x => x.state === "provider_paused") ?
        '<div class="alert warn">AI Provider 额度不足，联系人研究已暂停。恢复额度后可继续，已消耗的研究次数不会重置。 <button class="mini" type="button" id="resumeBounceRecovery">恢复 AI 研究</button></div>' : ""}
      ${(recovery.active_items ?? recovery.items ?? []).slice(0,20).map((x) => `<div class="card">
        <b>${esc(x.customer_name || x.customer_id)}</b> · ${esc(x.old_email)}
        <span class="pill ${["awaiting_approval","completed_sent"].includes(x.state) ? "ok" : "warn"}">${esc({
          queued:"待研究",researching:"AI 研究中",retry_due:"等待下一轮",
          awaiting_approval:"找到新邮箱 · 待审批",
          exhausted:x.search_not_solution
            ? "退信不是地址无效 · 需投递诊断"
            : "两次搜索已结束 · 需新证据",
          delivery_diagnosis_required:"投递问题 · 不应搜索新联系人",
          contact_review_required:"官网已核验联系人 · 待角色复核",
          historical_contact_review:"历史联系人 · 待复核来源与任职",
          official_candidate_verification:"官网候选 · 待邮箱核验",
          awaiting_new_evidence:"等待新官网证据 · 自动复评",
          recovery_blocked:"客户已有新联系/回复或被禁联",
          draft_preparation_queued:"新待审稿准备任务已排队",
          draft_preparing:"新待审稿生成中",
          draft_preparation_failed:"草稿生成未完成 · 需核实",
          approved_waiting_send:"新邮件已批准/投递中",
          completed_sent:"新邮件已发送 · 进入正常跟进",
          replacement_cancelled:"新邮件已取消/撤销",
          draft_delivery_attention:"新邮件状态异常 · 需核查",
          routing_review:"找到邮箱 · 路由问题待核实",
          blocked:"停止开发",provider_paused:"AI Provider 已暂停",
        }[x.state] || x.state)}</span>
        <div class="faint">尝试次数：${Number(x.attempts || 0)}/${Number(x.max_attempts || 2)}
          ${x.next_attempt_at ? " · 下一次：" + esc(x.next_attempt_at) : ""}
          ${x.replacement_draft_id ? " · 新邮件：" + esc(x.replacement_draft_id) : ""}
          ${x.last_error && !["completed_sent","approved_waiting_send"].includes(x.state)
            ? " · " + esc(x.last_error) : ""}
          ${x.bounce_cause ? " · 原因：" + esc({
            sender_reputation:"发件域名信誉/黑名单",recipient_mailbox_full:"收件邮箱容量已满",
            routing_issue:"邮件路由异常",invalid_mailbox:"邮箱地址无效",
            other_permanent:"其他永久退信"
          }[x.bounce_cause] || x.bounce_cause) : ""}
          ${x.search_not_solution ? " · 不应通过更换收件人解决" : ""}
          ${Number(x.other_verified_contact_count || 0)
            ? " · 另有已核验联系人 " + Number(x.other_verified_contact_count) + " 个（并非已确认采购联系人）" : ""}
          ${Number(x.other_unverified_official_contact_count || 0)
            ? " · 另有官网待核验联系人 " + Number(x.other_unverified_official_contact_count) + " 个" : ""}
          </div>
          ${x.recovery_plan?.next_action ? '<div class="faint" style="margin-top:6px">下一步：' + esc(x.recovery_plan.next_action) + '</div>' : ""}
          ${(x.recovery_plan?.candidates || []).map((candidate) =>
            '<div class="faint" style="margin-top:5px">' +
            esc(candidate.email) + ' · ' + esc(candidate.role || "角色待确认") +
            ' · 已核验于 ' + esc(candidate.verified_at) +
            ' <button type="button" class="mini" data-bounce-prepare="' + esc(x.id) +
            '" data-bounce-contact="' + esc(candidate.id) +
            '" data-bounce-email="' + esc(candidate.email) +
            '">确认联系人后准备新待审稿</button></div>'
          ).join("")}
          <div style="margin-top:7px"><button type="button" class="mini" data-bounce-review-customer="${esc(x.customer_id)}">查看客户及联系人</button></div>
      </div>`).join("") || '<div class="approval-empty">当前没有未解决的退信补救事项；后续待审批草稿在下方邮件区域处理。</div>'}
    </details>
    <details class="approval-history">
      <summary>退信补救已结束 / 已转入其他流程 · ${Number(recovery.closed_count || 0)} 项（保留原因及审计）</summary>
      ${(recovery.history_items || []).slice(0,50).map(x => `<div class="card">
        <b>${esc(x.customer_name || x.customer_id)}</b> · ${esc(x.old_email)}
        <span class="pill">${esc({
          closed_delivery_issue:"投递故障 · 联系人补救结案",
          closed_already_contacted:"已由其他联系渠道推进",
          closed_no_channel:"无可靠渠道 · 已结束",
          closed_unverified_contact:"缺少可核验联系方式 · 已结束",
          closed_unrelated_contact:"联系人业务不相关 · 已结束",
          closed_customer_inactive:"客户已停止/合并",
          completed_sent:"替代邮件已发",
          awaiting_approval:"已进入普通邮件审批",
          approved_waiting_send:"已转入发送队列",
          replacement_cancelled:"新邮件取消/撤销",
          draft_preparation_failed:"新草稿生成失败 · 保留证据",
          draft_delivery_attention:"邮件状态未确认 · 禁止重发"
        }[x.state] || x.state)}</span>
        <div class="faint">原因：${esc(x.recovery_plan?.next_action || x.last_error || "已完成处理")}
          ${x.recovery_plan?.customer_stopped ? " · 客户已按『联系人无效』停止开发" : ""}
          ${x.replacement_draft_id ? " · 邮件 " + esc(x.replacement_draft_id) : ""}
        </div>
        <button type="button" class="mini" data-bounce-review-customer="${esc(x.customer_id)}">查看客户和历史</button>
      </div>`).join("") || '<div class="approval-empty">暂无已结案记录。</div>'}
    </details>
    <div class="approval-channel-label email-channel-label">Email 邮件</div>
    <section class="approval-section"><h3>待审核 · ${pendingNormal.length}</h3>
      ${pendingNormal.length ? pendingNormal.map(approvalCardHtml).join("") : `<div class="approval-empty">当前没有待审核邮件。</div>`}
    </section>
    <section class="approval-section"><h3>已批准，等待第二次发送确认 · ${approved.length}</h3>
      ${approved.length ? approved.map(approvalCardHtml).join("") : `<div class="approval-empty">当前没有已批准待发送邮件。</div>`}
    </section>
    <section class="approval-section"><h3>定时发送队列 · ${scheduled.length}</h3>
      ${scheduled.length ? scheduled.map(scheduledApprovalCardHtml).join("") : `<div class="approval-empty">当前没有定时队列邮件。</div>`}
    </section>
    ${sending.length ? `<section class="approval-section"><h3>发送处理中 / 待确认 · ${sending.length}</h3>
      <div class="faint">正在核对邮件服务的实际发送结果；确认发送后自动移入发送历史，不会重复发信。</div>
      ${sending.map(scheduledApprovalCardHtml).join("")}
    </section>` : ""}
    <section class="approval-section"><h3>发送失败 / 需人工处理 · ${failed.length}</h3>
      ${failed.length ? failed.map(approvalCardHtml).join("") : `<div class="approval-empty">当前没有需要人工处理的邮件。</div>`}
    </section>
    <section class="approval-section" id="approvalAuditPanel" hidden>
      <h3>投递核查与历史审计 <button class="mini ghost" type="button" id="closeApprovalAudit">返回待办</button></h3>
      <div class="faint">工作台只展示需要行动的异常摘要；已终结测试、历史记录不再长期占位。历史结果保持可查，不删除、不更改投递事实。</div>
      ${actionableUncertain.length ? `<details class="approval-history approval-uncertain-history" open>
        <summary>真实客户 · 投递仍待核实 ${actionableUncertain.length}</summary>
        <div class="faint">未找到成功发件证据不代表没有投递；应在原发件箱或收件方核查，旧编号禁止自动重发。</div>
        ${actionableUncertain.map(approvalCardHtml).join("")}
      </details>` : ""}
      ${Number(terminalFailureHistory.total || 0) ? `<details class="approval-history approval-terminal-history">
      <summary>已终结测试失败历史 · ${Number(terminalFailureHistory.total || 0)}（默认收起，不占待处理）</summary>
      <div class="faint">仅收纳已核实为 4193 端到端测试、SMTP 未调用且原编号停止重试的失败记录；不删除审计。真实客户发送失败及投递结果不明仍需核查。</div>
      ${(terminalFailureHistory.items || []).map(m => `
        <div class="card" data-approval-card="${esc(m.id)}">
          <b>${esc(m.subject || "发送前拦截测试")}</b>
          <span class="pill">测试已终结</span>
          <div class="faint">${esc(m.id)} · ${esc(m.customer_name || m.customer_id || "")}
            · ${esc(String(m.updated_at || "").slice(0,16))}</div>
          <div class="faint">To：${esc(m.to_addr || "—")} · SMTP 未调用，不会自动重发</div>
          <details class="approval-history"><summary>查看失败原因</summary>
            <div class="faint">${esc(m.error || "发送前检查未通过")}</div>
          </details>
          <button class="mini" data-approval-open="${esc(m.customer_id)}">查看客户邮件记录</button>
        </div>`).join("")}
      ${Number(terminalFailureHistory.total || 0) > (terminalFailureHistory.items || []).length
        ? `<div class="faint">最近展示 ${(terminalFailureHistory.items || []).length} 条，其余可在对应客户历史中查看，审计记录没有删除。</div>` : ""}
    </details>` : ""}
      ${auditOnlyUncertain.length ? `<details class="approval-history approval-uncertain-archived">
        <summary>已退出活动队列的投递测试／已独立联系 · ${auditOnlyUncertain.length}</summary>
        <div class="faint">保留原邮件的真实状态：投递仍未确认，不能据此认定投递成功，也不会重新发送原编号。</div>
        ${auditOnlyUncertain.map(approvalCardHtml).join("")}
      </details>` : ""}
    </section>
    <details class="approval-history sent-history-section">
      <summary>
        <span>邮件已发送历史 · ${ec.sent || 0}</span>
        <span class="faint">最近 ${sentHistory.length} 封 · 👁 ${recentlyOpened} 封有打开请求</span>
      </summary>
      <div class="sent-history-toolbar">
        <label><input type="checkbox" id="sentHistoryOnlyOpened" ${sentHistoryOnlyOpened ? "checked" : ""}> 只看有打开请求（最近请求优先）</label>
        <span class="faint">👁 表示追踪图片被请求，不等于客户本人已读；未追踪的旧邮件无法判断。</span>
      </div>
      <div class="sent-history-filter-empty" id="sentHistoryFilteredEmpty"
        ${sentHistoryOnlyOpened && !recentlyOpened ? "" : "hidden"}>最近 ${sentHistory.length} 封中暂无打开请求记录。</div>
      <div class="sent-history-list">
        ${sentHistory.length ? sentHistory.map(sentHistoryHtml).join("") : `<div class="approval-empty">暂无已发送历史。</div>`}
      </div>
    </details>
    <div class="approval-channel-label wa-channel-label">WhatsApp 定时消息</div>
    <section class="approval-section wa-approval-section">
      <h3>待审核 · ${waAwaiting.length}</h3>
      ${waAwaiting.map(whatsappApprovalCardHtml).join("") || `<div class="approval-empty">当前没有待审核 WhatsApp 消息。</div>`}
    </section>
    <section class="approval-section wa-approval-section">
      <h3>已批准，等待调用插件 · ${waApprovalItems.filter((x) => x.status === "approved" && x.approval_valid).length}</h3>
      ${waApprovalItems.filter((x) => x.status === "approved" && x.approval_valid).map(whatsappApprovalCardHtml).join("") || `<div class="approval-empty">当前没有已批准待排程 WhatsApp 消息。</div>`}
    </section>
    <section class="approval-section wa-approval-section">
      <h3>插件定时队列 / 执行中 · ${waApprovalItems.filter((x) => ["scheduled","sending"].includes(x.status)).length}</h3>
      ${waApprovalItems.filter((x) => ["scheduled","sending"].includes(x.status)).map(whatsappApprovalCardHtml).join("") || `<div class="approval-empty">当前没有 WhatsApp 定时队列。</div>`}
    </section>
    <section class="approval-section wa-approval-section">
      <h3>失败 / 待人工处理 · ${waApprovalItems.filter((x) => ["failed","awaiting_confirmation"].includes(x.status) || x.needs_attention).length}</h3>
      ${waApprovalItems.filter((x) => ["failed","awaiting_confirmation"].includes(x.status) || x.needs_attention).map(whatsappApprovalCardHtml).join("") || `<div class="approval-empty">当前没有需要人工处理的 WhatsApp 消息。</div>`}
    </section>`;
  const history = body.querySelector("details.sent-history-section");
  body.querySelector("#openQevOverview")?.addEventListener("click", openQevOverview);
  body.querySelector("#openParallelResearch")?.addEventListener("click", () => openParallelResearchList());
  body.querySelector("#openHeldEmails")?.addEventListener("click", () => setView("held"));
  const showOpenedSentOnly = (checked) => {
    sentHistoryOnlyOpened = checked;
    const checkbox = body.querySelector("#sentHistoryOnlyOpened");
    if (checkbox) checkbox.checked = checked;
    const list = body.querySelector(".sent-history-list");
    const rows = [...body.querySelectorAll(".sent-history-row")];
    rows.forEach((row) => {
      row.hidden = sentHistoryOnlyOpened && row.dataset.sentOpened !== "1";
    });
    // The default list follows send time; the opened-only view follows the
    // latest tracking request, so a recently revisited older email rises first.
    if (list) {
      rows.sort((a, b) => checked
        ? (Date.parse(b.dataset.openLast || "") || 0) - (Date.parse(a.dataset.openLast || "") || 0)
        : Number(a.dataset.sentIndex) - Number(b.dataset.sentIndex));
      list.append(...rows);
    }
    const empty = body.querySelector("#sentHistoryFilteredEmpty");
    if (empty) empty.hidden = !sentHistoryOnlyOpened || recentlyOpened > 0;
  };
  if (sentHistoryOnlyOpened) showOpenedSentOnly(true);
  body.querySelector("#sentHistoryOnlyOpened")?.addEventListener("change", (event) => {
    showOpenedSentOnly(event.currentTarget.checked);
  });
  body.querySelector("#jumpToOpenedSentHistory")?.addEventListener("click", () => {
    if (!history) return;
    history.open = true;
    showOpenedSentOnly(true);
    history.scrollIntoView({behavior:"smooth",block:"start"});
  });
  body.querySelector("#resumeBounceRecovery")?.addEventListener("click", async (e) => {
    if (!confirm("确认已经恢复 AI Provider 额度？本操作只恢复待处理的联系人研究，不会批准或发送邮件。")) return;
    e.currentTarget.disabled = true;
    try {
      await guard(() => post("/api/email-bounce-contact-recovery/resume", {}), "研究任务已恢复；旧尝试次数保留");
      await renderApprovals({ preservePosition: true });
    } catch (error) {
      e.currentTarget.disabled = false;
    }
  });
  $$("[data-bounce-review-customer]", body).forEach((button) => {
    button.addEventListener("click", async () => {
      const customerId = button.dataset.bounceReviewCustomer;
      if (!customerId) return;
      setView("customers");
      await selectCustomer(customerId);
    });
  });
  $$("[data-bounce-prepare]", body).forEach((button) => {
    button.addEventListener("click", async () => {
      const recoveryId = button.dataset.bouncePrepare;
      const contactId = button.dataset.bounceContact;
      const email = button.dataset.bounceEmail;
      if (!recoveryId || !contactId) return;
      if (!confirm("请确认已核对官网收件人、业务角色和历史联系限制：" + email
        + "。本操作只准备新的待审批稿，不会批准、排程或发送。是否继续？")) return;
      button.disabled = true;
      try {
        await guard(() => post("/api/email-bounce-contact-recovery/"
          + encodeURIComponent(recoveryId) + "/prepare", { contact_id: contactId }),
          "已提交后台草稿准备；新收件人邮件仍须独立审批");
        await renderApprovals({ preservePosition: true });
      } catch (error) {
        button.disabled = false;
      }
    });
  });
  if (history && openHistory) history.open = true;
  const auditPanel = body.querySelector("#approvalAuditPanel");
  const showAudit = (revealUncertain = false) => {
    if (!auditPanel) return;
    auditPanel.hidden = false;
    if (revealUncertain) auditPanel.querySelector("details.approval-uncertain-history")?.setAttribute("open", "");
    auditPanel.scrollIntoView({ behavior: "smooth", block: "start" });
  };
  body.querySelector("#openApprovalAudit")?.addEventListener("click", () => showAudit(false));
  body.querySelector("#reviewUncertainDelivery")?.addEventListener("click", () => showAudit(true));
  body.querySelector("#closeApprovalAudit")?.addEventListener("click", () => { if (auditPanel) auditPanel.hidden = true; });
  if (auditPanel && openAuditPanel) auditPanel.hidden = false;
  bindWhatsAppApprovalActions();
  bindApprovalActions();
  const hadApprovalFocus = !!approvalFocus;
  if (approvalFocus && approvalFocus.channel === "email" && !routeRestoring) updateRoute("approvals", { email: approvalFocus.id });
  focusApprovalTarget();
  const revealNextAction = !hadApprovalFocus && !approvalsRenderQueued
    ? approvalsNextActionToReveal : null;
  if (revealNextAction) {
    approvalsNextActionToReveal = null;
    // Give mobile Safari two paint frames to settle the moved card's layout.
    requestAnimationFrame(() => requestAnimationFrame(() => {
      if (body.isConnected) revealApprovedEmailNextAction(body, revealNextAction);
    }));
  }
  if (preservePosition && !hadApprovalFocus && !approvalsNextActionToReveal && !revealNextAction && scrollPane) requestAnimationFrame(() => {
    const newAnchor = anchorSelector ? body.querySelector(anchorSelector) : null;
    if (newAnchor && oldAnchorTop !== null) {
      const newTop = newAnchor.getBoundingClientRect().top - scrollPane.getBoundingClientRect().top;
      scrollPane.scrollTop += newTop - oldAnchorTop;
    } else {
      scrollPane.scrollTop = Math.min(oldScrollTop, Math.max(0, scrollPane.scrollHeight - scrollPane.clientHeight));
    }
  });
  } finally {
    approvalsRenderBusy = false;
    if (approvalsRenderQueued) {
      approvalsRenderQueued = false;
      queueMicrotask(() => renderApprovals({ preservePosition: true }));
    }
  }
}

async function refreshApprovalsAfterAction(anchorId = null, options = {}) {
  if (options.revealApprovedAction && anchorId) approvalsNextActionToReveal = anchorId;
  await Promise.all([renderApprovals({ preservePosition: true, anchorId }), loadStats()]);
}

async function cancelEmailScheduleToReview(emailId, reason) {
  try {
    // The CRM writer confirms the broker cancellation, permanently seals
    // the old external_id, and creates the new unapproved draft in one local
    // transaction. Do not issue a second restore POST after success.
    const restored = await post(`/api/email-outbox/${encodeURIComponent(emailId)}/cancel-schedule`, {
      reason,
    });
    if (restored?.invalidated_followup?.closed && !restored.new_id) {
      toast("原定时已确认取消；客户已有回复，原条件跟进已关闭，不再生成新审核稿", "ok");
      return restored;
    }
    if (!restored?.new_id || restored.sent || restored.status !== "awaiting_approval") {
      throw new Error("未取得明确的新待审稿；请核对原定时状态，禁止重复提交发送");
    }
    toast("已取消定时；原邮件内容已返回待审核，需要重新批准", "ok");
    return restored;
  } catch (e) {
    toast("取消/恢复未取得完整确认：" + e.message +
      "。请刷新并核对原定时任务；未确认前禁止再次发送。", "bad");
    return null;
  }
}

// The visible editor owns only the new reply. Quoted old history is rebuilt by
// the server from the authenticated original Message-ID, not user-entered text.
function editableReplyBodyForEditor(value) {
  const body = String(value || "");
  const match = body.match(/^\s*-{2,}\s*(?:Original Message|Replied Message)\s*-{2,}\s*$/im);
  return (match ? body.slice(0,match.index) : body).trimEnd();
}

function authoredBodyChangeForDraft(draft, edited) {
  const next = edited || null;
  if (!(draft?.reply_to_inbound_id || draft?.in_reply_to))
    return {body_text:next};
  // Full thread history is intentionally absent from the form. Do not send
  // a truncated body when the user only changes CC, attachments or time.
  const original = editableReplyBodyForEditor(draft.body_text || "");
  return String(next || "").trimEnd() === original ? {} : {body_text:next};
}

async function openApprovalDraftForm(draft) {
  // Approval list items are cached and may be out of date. Always reopen the
  // stored, identity-scoped draft before editing and pin this exact hash.
  const [latest, det, timeline] = await Promise.all([
    loadEmailPreviewDraft(draft.id),
    api(`/api/customers/${draft.customer_id}`),
    api(`/api/customers/${draft.customer_id}/timeline`),
  ]);
  if (latest.id !== draft.id || latest.customer_id !== draft.customer_id ||
      !["draft","awaiting_approval","approved"].includes(latest.status) ||
      !latest.content_hash) {
    throw new Error("邮件版本或状态已变化，请刷新审批列表后重新编辑");
  }
  draft = {...draft, ...latest};
  const contacts = det.contacts || [];
  const tasks = timeline.tasks || [];
  const contactOpts = [`<option value="">（不指定）</option>`]
    .concat(contacts.map((x) => `<option value="${esc(x.id)}"${x.id === draft.contact_id ? " selected" : ""}>${esc(x.name || x.email || x.id)}${x.email ? " · " + esc(x.email) : ""}${x.is_do_not_send ? " ⛔禁发" : ""}</option>`)).join("");
  const taskOpts = [`<option value="">（不关联待办）</option>`]
    .concat(tasks.map((x) => `<option value="${esc(x.id)}"${x.id === draft.task_id ? " selected" : ""}>${esc(x.action || x.id)} · ${esc(x.status || "")}</option>`))
    .concat(draft.task_id && !tasks.some(x => x.id === draft.task_id)
      ? [`<option value="${esc(draft.task_id)}" selected>原关联待办 ${esc(draft.task_id)}（保留，不修改）</option>`]
      : []).join("");
  // Employee detail intentionally hides private server attachment paths.
  // Frozen "existing:index" tokens let the backend keep the same bytes
  // without exposing those paths. Legacy Alex keeps its original file list.
  const personalDraft = draft.scope === "signed_employee_own_mailbox";
  const files = personalDraft
    ? (Array.isArray(draft.attachment_items)
        ? draft.attachment_items.map(x => ({path:x.ref, name:x.name}))
        : (() => { throw new Error("本人邮件附件列表未准备好，请重新加载"); })())
    : parseList(draft.attachments).map((path) =>
        draft.attachment_audit?.details?.find((detail) => detail.path === path) || path);
  $("#modal").className = "modal";
  $("#modal").innerHTML = `
    <div class="modal-card detail-card">
      <h3>集中审批 · 编辑邮件 · ${esc(draft.customer_name || draft.customer_id)}</h3>
      <div class="alert ${draft.approval_valid ? "bad" : "warn"}">${draft.approval_valid
        ? "当前版本已批准。修改发送关键内容会重新计算 content_hash，并使当前批准自动失效。"
        : "保存只更新 CRM 草稿，不会批准或发送。保存后请重新核对再点击「批准此版本」。"}</div>
      <div class="grid2">
        <label>关联联系人<select id="ae_contact">${contactOpts}</select></label>
        <label>关联待办<select id="ae_task">${taskOpts}</select></label>
        <label>To<input id="ae_to" value="${esc(draft.to_addr || "")}"></label>
        <label>CC${ccEditorMarkup("ae_cc_editor")}</label>
      </div>
      <label class="full">主题<input id="ae_subject" value="${esc(draft.subject || "")}"></label>
      <label class="full">本次回复正文<textarea id="ae_body" rows="12">${esc(draft.reply_to_inbound_id || draft.in_reply_to ? editableReplyBodyForEditor(draft.body_text || "") : draft.body_text || "")}</textarea></label>
      ${draft.in_reply_to || draft.reply_to_inbound_id ? `<div class="hint">已关联真实邮件线程。这里仅修改本次回复；原邮件可见引用、In-Reply-To 和 References 将由系统自动保留，保存后可在完整预览中核对。</div>` : ""}
      <label>计划发送时间（北京，可留空）<input id="ae_send_at" type="datetime-local" value="${draftTimeInput(draft.send_at_beijing)}"></label>
      <label class="full"><input id="ae_manual_time" type="checkbox"${draft.manual_send_time_override ? " checked" : ""}> 此时间由我决定，忽略客户国家、时区及当地工作时段限制（仍需重新批准并定时）</label>
      ${personalDraft ? `<div><button id="ae_next_work_time" type="button" class="mini" hidden>设为最近工作时间</button>
        <div class="hint" id="ae_next_work_time_hint" hidden></div></div>` : ""}
      <div class="mail-attachment-label">邮件附件</div>
      ${emailAttachmentPickerMarkup("ae_files")}
      <div class="hint">当前 content_hash：<code>${esc(String(draft.content_hash || "").slice(0,20))}…</code></div>
      <div class="modal-actions"><button id="ae_cancel" class="ghost">取消</button><button id="ae_save" class="primary">保存草稿</button></div>
    </div>`;
  $("#ae_cancel").addEventListener("click", closeModal);
  const approvalCcEditor = bindCcEditor("ae_cc_editor", draft.cc || "");
  const approvalFiles = bindEmailAttachmentPicker("ae_files", files, "ae_save");
  if (personalDraft) {
    const sendAt = $("#ae_send_at");
    const manualTime = $("#ae_manual_time");
    const chooseNext = $("#ae_next_work_time");
    const nextHint = $("#ae_next_work_time_hint");
    const refreshNextVisibility = () => {
      const planned = sendAt.value;
      chooseNext.hidden = !!planned && planned > beijingDateTimeInput(new Date(Date.now() + 2 * 60000));
    };
    sendAt.addEventListener("input", () => {
      manualTime.checked = !!sendAt.value;
      refreshNextVisibility();
    });
    refreshNextVisibility();
    chooseNext.addEventListener("click", async () => {
      chooseNext.disabled = true;
      try {
        const plan = await api(`/api/email-outbox/${encodeURIComponent(draft.id)}/next-local-send-time`,
          { cache: "no-store" });
        if (!plan?.send_at_beijing) throw new Error("未获得可核验的客户工作时间");
        sendAt.value = draftTimeInput(plan.send_at_beijing);
        manualTime.checked = false;
        nextHint.textContent = `客户当地：${plan.send_local}（${plan.tz}）；请保存草稿后重新审批。`;
        nextHint.hidden = false;
        refreshNextVisibility();
      } catch (e) {
        toast("计算客户最近工作时间失败：" + (e.message || e), "bad");
      } finally { chooseNext.disabled = false; }
    });
  }
  $("#ae_contact").addEventListener("change", (e) => {
    const next = contacts.find((x) => x.id === e.target.value);
    if (next && next.email) $("#ae_to").value = next.email;
  });
  $("#ae_save").addEventListener("click", async () => {
    if (approvalFiles.isBusy()) return;
    const btn = $("#ae_save"); btn.disabled = true;
    try {
      await patch(`/api/email-outbox/${draft.id}`, {
        expected_content_hash: draft.content_hash,
        contact_id: $("#ae_contact").value || null,
        task_id: $("#ae_task").value || null,
        to_addr: $("#ae_to").value.trim() || null,
        cc: approvalCcEditor.value(),
        subject: $("#ae_subject").value.trim() || null,
        ...authoredBodyChangeForDraft(draft, $("#ae_body").value),
        attachments: approvalFiles.values(),
        send_at_beijing: toTS($("#ae_send_at").value),
        manual_send_time_override: $("#ae_manual_time").checked,
        reason: "待审批邮件集中页编辑草稿",
      });
    } catch (e) {
      toast("保存失败：" + e.message, "bad");
      btn.disabled = false;
      return;
    }
    closeModal();
    toast("草稿已保存；正在打开新版本预览，请重新核对后再审批", "ok");
    try {
      await refreshApprovalsAfterAction(draft.id);
      await openEmailPreview(draft.id);
    } catch (e) {
      toast("草稿已保存，但新版本预览未能自动打开：" + e.message +
            "。请在待审核列表手动打开预览，勿直接使用旧版本审批。", "bad");
    }
  });
}

function bindWhatsAppApprovalActions() {
  $$("#approvalsBody [data-wa-open]").forEach((b) => b.addEventListener("click", () => {
    openCustomerFromAnywhere(b.dataset.waOpen);
  }));
  $$("#approvalsBody [data-wa-edit]").forEach((b) => b.addEventListener("click", () => {
    const m = waApprovalItems.find((x) => x.id === b.dataset.waEdit);
    if (m) openWhatsAppDraftForm(m);
  }));
  $$("#approvalsBody [data-wa-approve]").forEach((b) => b.addEventListener("click", async () => {
    const m = waApprovalItems.find((x) => x.id === b.dataset.waApprove);
    if (!m || !m.content_hash) return;
    if (!confirm(`确认批准当前 WhatsApp 版本？\n\n客户：${m.customer_name || m.customer_id}\n显示名称：${m.recipient_name}\n号码：+${m.phone_e164}\n北京时间：${m.send_at_beijing}\n\n批准只锁定当前版本，不会创建插件定时任务。`)) return;
    await guard(() => post(`/api/whatsapp-outbox/${m.id}/approve`, {
      expected_content_hash: m.content_hash,
      approved_by: "user",
    }), "WhatsApp 当前版本已批准");
    await refreshApprovalsAfterAction(m.id);
  }));
  $$("#approvalsBody [data-wa-schedule]").forEach((b) => b.addEventListener("click", async () => {
    const m = waApprovalItems.find((x) => x.id === b.dataset.waSchedule);
    if (!m || !m.content_hash) return;
    if (!confirm(`确认调用本地 WhatsApp Message Scheduler 创建真实定时任务？\n\n客户：${m.customer_name || m.customer_id}\n显示名称：${m.recipient_name}\n号码：+${m.phone_e164}\n北京时间：${m.send_at_beijing}\n执行：${m.mode === "auto_send" ? "自动发送" : "到点预填"}\n\n浏览器、WhatsApp Web 和本地 Bridge 必须保持可用。`)) return;
    try {
      await guard(() => post(`/api/whatsapp-outbox/${m.id}/schedule`, {
        expected_content_hash: m.content_hash,
      }), "WhatsApp 插件定时任务已创建");
    } catch (e) {}
    await refreshApprovalsAfterAction(m.id);
  }));
  $$("#approvalsBody [data-wa-reschedule]").forEach((b) => b.addEventListener("click", () => {
    const m = waApprovalItems.find((x) => x.id === b.dataset.waReschedule);
    if (!m || !m.content_hash) return;
    openBeijingTimePicker({
      title: "重新设定 WhatsApp 发送时间",
      subtitle: `${m.customer_name || m.customer_id} · +${m.phone_e164 || ""}`,
      confirmText: "设为新时间",
      onConfirm: async (normalized) => {
        if (!confirm(`确认准备重发？\n\n客户：${m.customer_name || m.customer_id}\n号码：+${m.phone_e164}\n新北京时间：${normalized}\n\n发送时间属于审批内容。保存后会回到待审核，需重新点击“批准此版本”，再点击“确认安全重排”。`)) return;
        try {
          await guard(() => post(`/api/whatsapp-outbox/${m.id}/prepare-retry`, {
            send_at_beijing: normalized,
          }), "已设置重发时间，请重新审批当前版本");
        } catch (e) {}
        await refreshApprovalsAfterAction(m.id);
      },
    });
  }));
  $$("#approvalsBody [data-wa-cancel]").forEach((b) => b.addEventListener("click", async () => {
    const m = waApprovalItems.find((x) => x.id === b.dataset.waCancel);
    if (!m) return;
    if (!confirm(`确认取消 WhatsApp 定时任务？\n\n客户：${m.customer_name || m.customer_id}\n时间：${m.send_at_beijing || ""}\n\n只有 Scheduler/扩展确认后才算真正取消。`)) return;
    try {
      const r = await guard(() => post(`/api/whatsapp-outbox/${m.id}/cancel-schedule`, {
        reason: "CRM 网页人工取消 WhatsApp 定时任务",
      }));
      const state = (r.scheduler || {}).state || (r.item || {}).status || "unknown";
      toast(state === "cancelled" ? "WhatsApp 定时任务已确认取消" : "已提交取消请求，等待扩展确认", state === "cancelled" ? "ok" : "bad");
    } catch (e) {}
    await refreshApprovalsAfterAction();
  }));
  $$("#approvalsBody [data-wa-sync]").forEach((b) => b.addEventListener("click", async () => {
    try {
      await guard(() => post(`/api/whatsapp-outbox/${b.dataset.waSync}/sync-result`, {}), "已同步 WhatsApp 插件状态");
    } catch (e) {}
    await refreshApprovalsAfterAction();
  }));
  $$("#approvalsBody [data-wa-verify-real]").forEach((b) => b.addEventListener("click", async () => {
    const id = b.dataset.waVerifyReal;
    const m = waApprovalItems.find((x) => x.id === id);
    if (!m) return;
    b.disabled = true;
    try {
      const started = await guard(
        () => post(`/api/attention-center/whatsapp/${encodeURIComponent(id)}/web-probe`, {}),
        "已启动 WhatsApp Web 只读核验"
      );
      if (!started?.job_id) return;
      let finalProbe = null;
      for (let i = 0; i < 80; i++) {
        await new Promise((resolve) => setTimeout(resolve, 1000));
        const current = await guard(() => api(
          `/api/attention-center/whatsapp/${encodeURIComponent(id)}/web-probe/${encodeURIComponent(started.job_id)}`
        ));
        if (!current) break;
        const probe = current.probe || {};
        if (probe.job_state !== "pending") { finalProbe = probe; break; }
      }
      if (!finalProbe) {
        toast("只读核验仍未完成；当前不会重发，请稍后重试", "bad");
      } else if (finalProbe.auto_applied || finalProbe.auto_resolution?.resolved) {
        toast("WhatsApp Web 已确认真实发送，CRM 已自动更新为已发送", "ok");
      } else if (finalProbe.conclusion === "confirmed_sent") {
        toast("已找到发送证据，但自动收口未完成；可使用“人工确认已发送”兜底", "bad");
      } else if (finalProbe.conclusion === "confirmed_not_sent") {
        toast("当前完整核验证据支持未发送；可确认“未发送并关闭”", "ok");
      } else {
        toast("当前证据仍不足，保持发送结果待确认；可继续人工核对", "bad");
      }
    } finally {
      b.disabled = false;
      await refreshApprovalsAfterAction(id);
    }
  }));
  $$("#approvalsBody [data-wa-p1resolve]").forEach((b) => b.addEventListener("click", async () => {
    await openP1Verification(b.dataset.waP1resolve);
  }));
  $$("#approvalsBody [data-wa-manual-sent]").forEach((b) => b.addEventListener("click", () => {
    const id = b.dataset.waManualSent;
    const m = waApprovalItems.find((x) => x.id === id);
    if (!m) return;
    const fallback = String(m.executed_at || m.send_at_beijing || "").slice(0, 16).replace("T", " ");
    openBeijingTimePicker({
      title: "确认 WhatsApp 实际发送时间",
      subtitle: `${m.customer_name || m.customer_id} · +${m.phone_e164 || ""}`,
      current: fallback || beijingDateTimeInput(new Date()),
      confirmText: "继续确认",
      quickPresets: false,
      onConfirm: async (normalized) => {
        const note = prompt("可选：填写人工确认依据/备注", "已在 WhatsApp Web 中看到该消息真实发出") || "";
        if (!confirm(
          `确认把 ${id} 记录为“已发送”？\n\n这不会再次发送消息，只会更新 CRM、生成/补全时间线事件并关闭异常。\nBridge/Extension 原状态仍保留用于审计。`
        )) return;
        await guard(() => post(`/api/whatsapp-outbox/${encodeURIComponent(id)}/manual-resolution`, {
          outcome: "sent",
          sent_at_beijing: normalized,
          note,
        }), "已人工确认发送，CRM 状态已收口");
        await refreshApprovalsAfterAction();
      },
    });
  }));
  $$("#approvalsBody [data-wa-manual-unsent]").forEach((b) => b.addEventListener("click", async () => {
    const id = b.dataset.waManualUnsent;
    const m = waApprovalItems.find((x) => x.id === id);
    if (!m) return;
    if (!confirm(
      `确认 ${id} 实际没有发送，并关闭本次发送记录？\n\n当前 outbox 会标记为 cancelled，审批会撤销。以后若仍要发送，必须重新生成/审批，系统不会自动重发。`
    )) return;
    const note = prompt("可选：填写人工确认依据/备注", "已人工核对 WhatsApp Web，确认本次未发送") || "";
    await guard(() => post(`/api/whatsapp-outbox/${encodeURIComponent(id)}/manual-resolution`, {
      outcome: "not_sent",
      note,
    }), "已确认未发送，本次发送记录已安全关闭");
    await refreshApprovalsAfterAction();
  }));
}

function openActionConfirm({
  title = "确认操作",
  details = [],
  message = "",
  hint = "",
  confirmText = "确认",
  cancelText = "取消",
} = {}) {
  return new Promise((resolve) => {
    const modal = $("#modal");
    const rows = (details || [])
      .filter((row) => Array.isArray(row) && row[1] != null && String(row[1]).trim() !== "")
      .map(([label, value]) => `<div class="action-confirm-row"><span>${esc(label)}</span><b>${esc(value)}</b></div>`)
      .join("");
    let settled = false;
    const onBackdrop = (event) => {
      if (event.target === modal) finish(false);
    };
    const finish = (accepted) => {
      if (settled) return;
      settled = true;
      window.removeEventListener("keydown", onKeyDown);
      modal.removeEventListener("click", onBackdrop);
      closeModal();
      resolve(Boolean(accepted));
    };
    const onKeyDown = (event) => {
      if (event.key === "Escape") finish(false);
    };
    modal.className = "modal action-confirm-modal";
    modal.innerHTML = `
      <div class="modal-card action-confirm-card" role="dialog" aria-modal="true" aria-labelledby="actionConfirmTitle">
        <div class="action-confirm-head">
          <div class="action-confirm-kicker">请确认</div>
          <h3 id="actionConfirmTitle">${esc(title)}</h3>
        </div>
        ${rows ? `<div class="action-confirm-details">${rows}</div>` : ""}
        ${message ? `<div class="action-confirm-message">${esc(message)}</div>` : ""}
        ${hint ? `<div class="action-confirm-hint">${esc(hint)}</div>` : ""}
        <div class="modal-actions action-confirm-actions">
          <button id="actionConfirmCancel" class="ghost" type="button">${esc(cancelText)}</button>
          <button id="actionConfirmAccept" class="primary" type="button">${esc(confirmText)}</button>
        </div>
      </div>`;
    $("#actionConfirmCancel").addEventListener("click", () => finish(false));
    $("#actionConfirmAccept").addEventListener("click", () => finish(true));
    modal.addEventListener("click", onBackdrop);
    window.addEventListener("keydown", onKeyDown);
    setTimeout(() => $("#actionConfirmAccept")?.focus(), 0);
  });
}

function immediateSendMessage(op) {
  switch (op.state) {
    case "sent": return "SMTP 已确认发送成功，已转入邮件发送历史。";
    case "sent_archive_failed": return "SMTP 已发送，但 Sent 归档失败；禁止重复发送。";
    case "failed": return "邮件服务报告失败。请核实 SMTP 和发件箱，禁止直接重发。";
    case "delivery_unconfirmed": return "实际投递结果不确定；已经停止自动重发。";
    case "cancelled": return "邮件服务任务已取消，不能用旧编号重复发送。";
    case "scheduled": return "邮件已被持久化队列接收，尚未确认发出。";
    case "sending": return "CRM 已开始处理，正在核对邮件服务的最终结果。";
    case "rejected": return "发送前校验未通过；请查看错误后刷新草稿。";
    default:
      return op.uncertain
        ? "请求或网络响应异常，是否发出尚未确定；系统只读核对中，不会重复发送。"
        : "正在提交发送请求；尚未确认实际发出。不要再次点击。";
  }
}

function renderImmediateSendNotice() {
  let panel = document.getElementById("immediateSendNotice");
  if (!panel && immediateSendOps.size) {
    panel = document.createElement("section");
    panel.id = "immediateSendNotice";
    panel.className = "immediate-send-notice";
    panel.setAttribute("role", "status");
    panel.setAttribute("aria-live", "polite");
    document.body.appendChild(panel);
  }
  if (!panel) return;
  if (!immediateSendOps.size) { panel.remove(); return; }
  panel.innerHTML = '<strong>邮件发送状态 · 安全核对</strong>' +
    Array.from(immediateSendOps.values()).map((op) => {
      const cls = op.state === "sent" ? "success" :
        ["failed", "delivery_unconfirmed", "sent_archive_failed", "rejected"].includes(op.state) ? "warning" : "pending";
      return '<div class="immediate-send-row ' + cls + '">' +
        '<b>' + esc(op.name) + ' · ' + esc(op.id) + '</b>' +
        '<div>' + esc(immediateSendMessage(op)) + '</div>' +
        (op.error ? '<small>' + esc(op.error) + '</small>' : '') +
        '<div class="immediate-send-actions">' +
        '<button type="button" class="mini" data-immediate-check="' + esc(op.id) + '">核对最新结果</button>' +
        (op.done ? '<button type="button" class="mini" data-immediate-close="' + esc(op.id) + '">关闭提示</button>' : '') +
        '</div></div>';
    }).join("");
  panel.querySelectorAll("[data-immediate-check]").forEach((b) =>
    b.addEventListener("click", () => {
      const op = immediateSendOps.get(b.dataset.immediateCheck);
      if (op) void pollImmediateSend(op);
    })
  );
  panel.querySelectorAll("[data-immediate-close]").forEach((b) =>
    b.addEventListener("click", () => {
      const op = immediateSendOps.get(b.dataset.immediateClose);
      if (op?.done) {
        clearTimeout(op.timer);
        immediateSendOps.delete(op.id);
        renderImmediateSendNotice();
      }
    })
  );
}

async function pollImmediateSend(op) {
  if (op.polling || op.done) return;
  op.polling = true;
  try {
    // Read-only CRM GET: the UI never retries POST /send-now after ambiguity.
    const current = await api("/api/email-outbox/" + encodeURIComponent(op.id));
    const status = String(current.status || "");
    if (["sent", "sent_archive_failed", "failed", "delivery_unconfirmed", "cancelled"].includes(status)) {
      op.state = status;
      op.done = true;
      op.busy = false;
      op.error = status === "failed" || status === "delivery_unconfirmed" ? String(current.error || "") : "";
      void refreshApprovalsAfterAction().catch(() => {});
    } else if (status === "sending" || status === "scheduled") {
      op.state = status;
      op.uncertain = false;
    } else if (op.rejected && ["approved", "draft", "awaiting_approval"].includes(status)) {
      op.state = "rejected";
      op.busy = false;
      op.done = true;
      void refreshApprovalsAfterAction().catch(() => {});
    }
  } catch (error) {
    op.uncertain = true;
    op.error = "暂时无法读取 CRM 状态；不会重试发送请求。";
  } finally {
    op.polling = false;
    renderImmediateSendNotice();
    if (!op.done) {
      clearTimeout(op.timer);
      op.timer = setTimeout(() => void pollImmediateSend(op), 3000);
    }
  }
}

async function submitImmediateSend(m, button, expired) {
  if (!m?.content_hash || immediateSendOps.get(m.id)?.busy) return;
  const planned = expired ? "原计划时间已过，本次立即发送。" :
    m.send_at_beijing ? "本次忽略原计划时间，改为现在发送。" : "";
  if (!confirm("确认现在真实发送？\n\n客户：" + (m.customer_name || m.customer_id) +
    "\nTo: " + (m.to_addr || "") + "\nSubject: " + (m.subject || "") +
    "\n" + planned +
    "\n\n请求只会提交一次，网络超时将自动核对状态，不会重新发送。")) return;
  const op = {
    id: m.id, name: m.customer_name || m.customer_id,
    state: "submitting", busy: true, done: false,
    polling: false, rejected: false, uncertain: false, error: "", timer: null,
  };
  immediateSendOps.set(m.id, op);
  button.disabled = true;
  button.textContent = "核对发送中…";
  // Disable the other variant of the same message as well.
  document.querySelectorAll("[data-approval-send], [data-approval-send-expired]").forEach((b) => {
    if (b.dataset.approvalSend === m.id || b.dataset.approvalSendExpired === m.id) b.disabled = true;
  });
  renderImmediateSendNotice();
  op.timer = setTimeout(() => void pollImmediateSend(op), 800);
  const endpoint = expired ? "send-now-expired" : "send-now";
  try {
    const result = await post("/api/email-outbox/" + encodeURIComponent(m.id) + "/" + endpoint, {
      expected_content_hash: m.content_hash,
      reason: expired ? "待审批页：原计划时间已过，用户明确选择立即发送" : "待审批邮件集中页确认立即发送",
    });
    const reported = String(result.mcp_result?.status || result.item?.status || "");
    if (!op.done && ["sent", "sent_archive_failed", "failed", "cancelled", "delivery_unconfirmed"].includes(reported)) {
      op.state = reported;
      op.done = true;
      op.busy = false;
      op.error = reported === "failed" ? String(result.mcp_result?.error || "") : "";
    } else if (!op.done && (reported === "scheduled" || reported === "pending" || reported === "sending")) {
      op.state = reported === "pending" ? "scheduled" : reported;
    }
  } catch (error) {
    // 502/503 or a dropped connection may happen AFTER Email MCP accepted a
    // durable job. Never claim "not sent" or issue a second dispatch.
    op.error = String(error?.message || error);
    if ([400, 403, 409, 422].includes(error?.status) && !/已经|已被|任务|旧排程|已存在|冲突/.test(op.error)) {
      op.rejected = true;
    }
    op.uncertain = true;
  } finally {
    renderImmediateSendNotice();
    if (!op.done) void pollImmediateSend(op);
    else void refreshApprovalsAfterAction().catch(() => {});
  }
}

function bindApprovalActions() {
  // Account-bound real inbound replies may use immediate delivery only after
  // the backend confirms the dedicated one-time signed transport is released.
  // Development/cold outreach never gets this action.
  approvalItems.filter((m) => m.mailbox_account_id && (m.send_available ||
      (m.personal_immediate_state &&
       !["sent","sent_archive_failed","failed","cancelled"].includes(m.status))))
    .forEach((m) => {
      const card=$$("#approvalsBody [data-approval-card]").find(
        (el) => el.dataset.approvalCard===m.id);
      const actions=card?.querySelector(".ac-actions");
      if (!actions || actions.querySelector("[data-personal-immediate-action]")) return;
      const control=document.createElement("button");
      control.type="button";
      control.className="mini primary";
      control.dataset.personalImmediateAction=m.id;
      if (m.personal_immediate_state) {
        control.textContent="仅核对立即发送回执";
        control.title="不会再次向 SMTP 提交发送";
        control.addEventListener("click",async()=>{
          control.disabled=true;
          try {
            const result=await post("/api/email-outbox/"+encodeURIComponent(m.id)+
              "/reconcile-personal-immediate",{});
            toast(result?.email_sent ? "已核实 SMTP 投递回执" :
              "尚未取得最终发送回执；没有重新发送",result?.email_sent ? "ok":"warn");
          } catch (e) {toast("回执核对异常："+String(e.message||e),"bad");}
          await refreshApprovalsAfterAction(m.id);
          control.disabled=false;
        });
      } else {
        control.textContent="立即发送（真实来信回复）";
        control.addEventListener("click",async()=>{
          if (!m.send_available || !m.content_hash) return;
          const confirmed=await openActionConfirm({
            title:"确认使用本人邮箱立即回复客户？",
            details:[["客户",m.customer_name||m.customer_id],
              ["发件邮箱",m.personal_release?.mailbox_address||"本人邮箱"],
              ["收件人",m.to_addr||""],["抄送",m.cc||"无"],
              ["主题",m.subject||""]],
            message:"只有本人已批准、没有原定时计划的真实客户来信回复可以立即发送。确认后可能立即发出，无法撤回。",
            hint:"若网络超时，系统只核对持久回执，不再次发送。正文、附件、联系人、原邮件引用均会复核。",
            confirmText:"确认立即发送",
          });
          if (!confirmed) return;
          control.disabled=true;
          try {
            const result=await post("/api/email-outbox/"+encodeURIComponent(m.id)+
              "/send-personal-immediate?expected_content_hash="+
              encodeURIComponent(m.content_hash),{});
            if (result?.email_sent && result.status==="sent") {
              toast("已确认 SMTP 接受本邮件","ok");
            } else if (result?.email_sent && result.status==="sent_archive_failed") {
              toast("SMTP 已接受但邮件归档失败，不能重发","bad");
            } else {
              toast("未确认已发送；仅可核对回执，不能再次提交","warn");
            }
          } catch (e) {
            toast("发送结果可能不确定，不得重复点击："+String(e.message||e),"bad");
          }
          await refreshApprovalsAfterAction(m.id);
          control.disabled=false;
        });
      }
      actions.appendChild(control);
    });
  $$("#approvalsBody [data-approval-parallel-info-research]").forEach((b) => b.addEventListener("click", async () => {
    const id=b.dataset.approvalParallelInfoResearch;
    b.disabled=true;
    let m;
    try {m=await latestParallelInfoMail(id);}
    catch(e){
      toast("读取采购研究状态失败："+String(e.message||e),"bad");
      b.disabled=false;
      return;
    }
    if (m.manual_info_handoff?.mode==="parallel") {
      showParallelInfoProgress(m);
      b.disabled=false;
      return;
    }
    const confirmed=await openActionConfirm({
      title:m.review_held_at?"保持原邮件挂起，并独立研究新采购联系人？":
            "保持原邮件状态不变，独立研究新采购联系人？",
      details:[["客户",m.customer_name||m.customer_id],
        ["原收件人",m.to_addr||""],["原线程",id],
        ["研究目标","最多 3 个独立核验的新联系人"]],
      message:(m.review_held_at?
        "原邮件已经挂起，将继续保持挂起；不自动恢复。":
        "原邮件、审批及原有发送线程保持现状。")+
        "找到不同的合格采购或供应商引入联系人后，分别生成独立首封待审邮件。",
      hint:"任何个人邮箱或通用邮箱均可发起研究。新联系人独立核验、去重，遵守 AI 与待审额度；不会自动批准或发送。",
      confirmText:"启动并行开发",
    });
    if (!confirmed) {
      b.disabled=false;
      return;
    }
    try {
      const result=await post("/api/email-outbox/"+
        encodeURIComponent(id)+"/parallel-info-research?max_contacts=3",{});
      if(result?.ok!==true || result?.mode!=="parallel" ||
         result?.research_requested!==true){
        throw new Error("尚未取得已保存的并行研究请求回执");
      }
      const latest=await latestParallelInfoMail(id);
      if(latest.manual_info_handoff?.mode!=="parallel"){
        throw new Error("请求已保存但审批列表暂未同步，请刷新页面查看研究状态");
      }
      toast(result.changed ?
        "采购研究请求已保存；等待 Agent 背调，原邮件挂起／发送状态保持不变" :
        "该客户已存在并行研究记录，没有重复创建","ok");
      await refreshApprovalsAfterAction(id);
      showParallelInfoProgress(latest);
    } catch(e) {
      toast("采购研究状态未确认："+String(e.message||e),"bad");
    }finally{
      b.disabled=false;
    }
  }));
  $$("#approvalsBody [data-approval-hold]").forEach((b) => b.addEventListener("click", async () => {
    const id = b.dataset.approvalHold;
    b.disabled = true;
    try {
      await post(`/api/email-outbox/${encodeURIComponent(id)}/hold-review`, {});
      toast("邮件已挂起，可在折叠区恢复；不会发送", "ok");
      await refreshApprovalsAfterAction();
    } catch (e) {
      toast("挂起失败：" + (e.message || e), "bad");
      b.disabled = false;
    }
  }));
  $$("#approvalsBody [data-approval-pause-info-research]").forEach((b) => b.addEventListener("click", async () => {
    const id=b.dataset.approvalPauseInfoResearch;
    const m=approvalItems.find(x=>x.id===id);
    if (!m) return;
    const confirmed=await openActionConfirm({
      title:"暂停通用邮箱跟进，转为采购联系人背调？",
      details:[["客户",m.customer_name||m.customer_id],
               ["当前收件人",m.to_addr||""],["待审邮件",id]],
      message:"保留原邮件和已发送线程，把当前草稿移到「已挂起邮件」，优先安排采购联系人研究。本操作不会自动批准、生成跟进信、安排发送或实际发信。",
      hint:"研究受 Provider 每日额度和实际调度限制；找到新联系人后须人工核验联系方式，再决定后续开发方案。",
      confirmText:"确认暂停并研究",
    });
    if (!confirmed) return;
    b.disabled=true;
    try {
      const result=await post("/api/email-outbox/"+encodeURIComponent(id)+
        "/pause-info-and-research",{});
      toast(result?.changed ?
        "原通用邮箱跟进已挂起；采购联系人背调已进入队列，不会自动发信" :
        "邮件已挂起并安排过研究，没有重复创建任务","ok");
      await refreshApprovalsAfterAction();
    } catch(e) {
      toast("暂停并研究失败："+String(e.message||e),"bad");
      b.disabled=false;
    }
  }));
  $$("#approvalsBody [data-approval-resume]").forEach((b) => b.addEventListener("click", async () => {
    const id = b.dataset.approvalResume;
    b.disabled = true;
    try {
      await post(`/api/email-outbox/${encodeURIComponent(id)}/resume-review`, {});
      toast("已恢复待审核，仍须人工批准才可发送", "ok");
      await refreshApprovalsAfterAction(id);
    } catch (e) {
      toast("恢复失败：" + (e.message || e), "bad");
      b.disabled = false;
    }
  }));
  $$("#approvalsBody [data-approval-recover-presend]").forEach((b) => b.addEventListener("click", async () => {
    const oldId=b.dataset.approvalRecoverPresend;
    const confirmed=await openActionConfirm({
      title:"核实发送前连接失败并重新创建草稿？",
      message:"系统将只读核对邮件服务、SMTP 尝试记录及 Sent 文件夹。只有证明旧任务未进入真正发送阶段，才封存旧编号并生成新待审批邮件。",
      hint:"本操作不会发送、不会转移旧审批，也不会自动定时；新版本仍须你重新预览并批准。",
      confirmText:"核实并创建新审核稿",
    });
    if (!confirmed) return;
    const result=await guard(() => post("/api/email-outbox/" + encodeURIComponent(oldId) + "/recover-presend-failure",{
      reason:"用户核实旧任务为 SMTP connect/login 前置失败，要求新邮件编号重新审核",
    }),"已创建新的待审批草稿（未发送）");
    if (result?.new_id) toast("新审核稿 "+result.new_id+" 已准备，需重新审批", "ok");
    await refreshApprovalsAfterAction(result?.new_id||oldId);
  }));
  $$("#approvalsBody [data-approval-park-uncertain]").forEach((b) => b.addEventListener("click", async () => {
    const emailId = b.dataset.approvalParkUncertain;
    const confirmed = await openActionConfirm({
      title: "关闭这条 SMTP 超时失败待办？",
      message: "系统将核对邮件服务和 Sent 文件夹中本次邮件的 Message-ID。历史上发给同一客户的其他邮件不会误判为本次发送。原错误、尝试时间及证据全部保留，转入折叠的「投递未确认」历史。",
      hint: "这不是删除邮件，也不代表已发送或证明未收到；原编号将停止重发，不会生成新邮件、安排发信或更改客户历史。",
      confirmText: "确认关闭失败待办",
    });
    if (!confirmed) return;
    const result = await guard(() => post("/api/email-outbox/" + encodeURIComponent(emailId) + "/park-delivery-unconfirmed", {}),
      "失败待办已关闭并保留完整投递未确认记录（未重发）");
    if (result?.status === "delivery_unconfirmed") await refreshApprovalsAfterAction(emailId);
  }));
  $$("#approvalsBody [data-approval-replacement]").forEach((b) => b.addEventListener("click", () => {
    const id=b.dataset.approvalReplacement;
    const m=approvalItems.find(x=>x.id===id);
    if (!m) return;
    const bjParts=new Intl.DateTimeFormat('en-CA',{timeZone:'Asia/Shanghai',year:'numeric',month:'2-digit',day:'2-digit'}).formatToParts(new Date());
    const part=k=>bjParts.find(p=>p.type===k)?.value;
    const day=`${part('year')}-${part('month')}-${part('day')}`;
    const modal=$("#modal");
    modal.className="modal";
    modal.innerHTML=`<div class="modal-card" role="dialog" aria-modal="true" aria-labelledby="replaceTitle">
      <h3 id="replaceTitle">手动配置重新联系 · ${esc(id)}</h3>
      <div class="faint">原邮件保持封存。只创建全新待审批草稿，不会立即发送。</div>
      <div class="grid2" style="margin-top:12px">
        <label>发送日期（北京时间）<input id="replaceDate" type="date" min="${day}" value="${day}"></label>
        <label>发送时间（北京时间）<select id="replaceTime">${Array.from({length:48},(_,i)=>{
          const hh=String(Math.floor(i/2)).padStart(2,'0');const mm=i%2?'30':'00';const t=`${hh}:${mm}`;
          return `<option value="${t}" ${t==='14:00'?'selected':''}>${t}</option>`;
        }).join('')}</select></label>
      </div>
      <div class="faint" style="margin-top:12px">提示：原邮件可能已送达，重新联系存在重复投递风险。点击创建仅生成待审核草稿，不会直接发送。</div>
      <div id="replaceError" class="faint" role="alert"></div>
      <div class="modal-actions"><button id="replaceCancel" class="ghost">取消</button><button id="replaceSubmit" class="primary">创建待审核草稿</button></div>
    </div>`;
    $("#replaceCancel").addEventListener('click',closeModal);
    $("#replaceSubmit").addEventListener('click',async()=>{
      const send_at_beijing=$("#replaceDate").value+' '+$("#replaceTime").value;
      const reason='原邮件投递结果待核实，人工申请重新联系';
      const error=$("#replaceError");
      if(!$("#replaceDate").value){
        error.textContent='请选择发送日期。';return;
      }
      const submit=$("#replaceSubmit");submit.disabled=true;
      try{
        const result=await post('/api/email-outbox/'+encodeURIComponent(id)+'/create-replacement-draft',{
          send_at_beijing,reason,acknowledge_duplicate_risk:true
        });
        closeModal();toast(`已创建 ${result.id}，请重新审核`, 'ok');
        await refreshApprovalsAfterAction(result.id);
      }catch(e){error.textContent=String(e?.message||e);submit.disabled=false;}
    });
  }));
  $$("#approvalsBody [data-approval-preview]").forEach((b) => b.addEventListener("click", async () => {
    try { await openEmailPreview(b.dataset.approvalPreview); }
    catch (e) { toast("预览加载失败：" + (e?.message || e), "bad"); }
  }));
  $$("#approvalsBody [data-detail]").forEach((b) => b.addEventListener("click", (ev) => {
    ev.preventDefault(); ev.stopPropagation(); openDetailModal(b.dataset.detail, b);
  }));
  $$("#approvalsBody [data-approval-open]").forEach((b) => b.addEventListener("click", () => {
    openCustomerFromAnywhere(b.dataset.approvalOpen);
  }));
  $$("#approvalsBody [data-approval-edit]").forEach((b) => b.addEventListener("click", () => {
    const m = approvalItems.find((x) => x.id === b.dataset.approvalEdit);
    if (m) void openApprovalDraftForm(m).catch(e => {
      toast("无法打开最新邮件编辑版本：" + String(e?.message || e), "bad");
    });
  }));
  // The approval queue shares the same authenticated AI rewrite dialog/API
  // as customer detail and email preview; no second draft-creation path.
  $$("#approvalsBody [data-approval-ai-rewrite]").forEach((b) => b.addEventListener("click", () => {
    const m = approvalItems.find((x) => x.id === b.dataset.approvalAiRewrite);
    if (m) openAIRewriteModal(m);
  }));
  $$("#approvalsBody [data-approval-open-personal-signature]").forEach((b) => b.addEventListener("click", () => {
    setView("tools");
    document.querySelector('#subtabs [data-tool="email-signature"]')?.click();
  }));
  $$("#approvalsBody [data-approval-verify-recipients]").forEach((b) => b.addEventListener("click", async () => {
    const id=b.dataset.approvalVerifyRecipients;
    b.disabled=true;
    try {
      const result=await post(`/api/email-outbox/${id}/verify-recipients`,{});
      const report=result.report || {};
      if(report.status==="blocked") toast("收件邮箱存在明确问题，请修改后再审核","bad");
      else if(report.status==="warning") toast("DNS/MX 暂时无法确认，请重试或核对官网","warn");
      else toast("格式与 MX 已通过；具体邮箱存在性仍无法保证","ok");
      await refreshApprovalsAfterAction();
    } catch(err) {
      toast("邮箱核验失败："+String(err?.message||err),"bad");
      b.disabled=false;
    }
  }));
  $$("#approvalsBody [data-approval-content-review]").forEach((b) => b.addEventListener("click", async () => {
    const m = approvalItems.find((x) => x.id === b.dataset.approvalContentReview);
    if (!m?.content_hash) return;
    try { await showEmployeeContentReview(m.id, m.content_hash); }
    catch (err) { toast("本人邮件内容审核失败：" + String(err?.message || err), "bad"); }
  }));
  $$("#approvalsBody [data-approval-preflight]").forEach((b) => b.addEventListener("click", async () => {
    const m = approvalItems.find((x) => x.id === b.dataset.approvalPreflight);
    if (!m) return;
    try { await showPersonalApprovalBlockers(m); }
    catch (err) { toast("审批核验失败：" + String(err?.message || err), "bad"); }
  }));
  // One human confirmation for the reviewed visible draft: if an old
  // 4192-era approval lacks a sender, first freeze its exact personal 4193
  // identity, then approve the NEW hash. No queue/SMTP is touched here.
  async function approveRetiredCutoverDraft(m, b, session) {
    if (!session?.user?.id) { toast("请使用本人 CRM 账号重新登录后批准", "bad"); return; }
    b.disabled=true;
    let rebound=false;
    let approvedSuccessfully=false;
    try {
      // Always re-read server truth: old tabs or cached JS may still display
      // an approval button from before the single-writer migration.
      const before=(await api("/api/email-approvals?sent_history_limit=0", {cache:"no-store"}))
        ?.items?.find((x) => x.id===m.id);
      if (!before || !before.legacy_unbound_cutover_blocked || !before.content_hash
          || before.content_hash!==m.content_hash) {
        throw new Error("邮件状态已经改变，请刷新后审核当前版本");
      }
      if (before.error || before.review_held_at || before.sent_at
          || before.scheduled_at || before.email_mcp_msgid || before.smtp_message_id) {
        throw new Error("此邮件有投递或挂起记录，不能自动转换");
      }
      const confirmed=await openActionConfirm({
        title:"确认批准并加入定时发送队列？",
        details:[["客户",before.customer_name||before.customer_id],
                 ["To",before.to_addr||""],["Subject",before.subject||""],
                 ["发件人","当前登录员工已核验的本人邮箱"],
                 ["计划发送（北京时间）",before.send_at_beijing||"尚未设定"]],
        message:"系统核对发件人和签名，绑定本人邮箱后批准最终版本，并立即按已设置的北京时间加入4193定时发送队列；正文、收件人和发送时间均不变。",
        hint:"只有取得远端入队回执才显示排程成功；目前只是加入未来发送队列，不是立刻发送。",
        confirmText:"绑定本人邮箱并批准排程",
      });
      if (!confirmed) return;
      const result=await post(`/api/email-outbox/${encodeURIComponent(m.id)}/rebind-retired-mailbox`,{
        expected_content_hash:before.content_hash,confirmed_by_owner:true,
      });
      if (result?.ok!==true || result.status!=="awaiting_approval"
          || result.manual_approval_required!==true || result.old_approval_revoked!==true
          || result.new_queue_created!==false || result.smtp_sent!==false
          || !result.mailbox_account_id || !result.content_hash) {
        throw new Error("发件身份恢复没有取得完整安全回执，停止审批");
      }
      rebound=true;
      const after=(await api("/api/email-approvals?sent_history_limit=0", {cache:"no-store"}))
        ?.items?.find((x) => x.id===m.id);
      // Rebind may alter immutable owner/hash metadata ONLY. Reject another
      // author's changes (including attachments and planned local time).
      const sameVisible=["to_addr","cc","subject","body_text","body_html",
        "attachments_json","send_at_beijing","in_reply_to","references_json"]
        .every((key) => (before[key]||"")===(after?.[key]||""));
      if (!after || !sameVisible || after.status!=="awaiting_approval"
          || after.approval_status!=="awaiting_approval"
          || after.legacy_unbound_cutover_blocked
          || after.content_hash!==result.content_hash
          || after.mailbox_account_id!==result.mailbox_account_id
          || after.sales_owner_user_id!==session.user.id
          || after.email_mcp_msgid || after.scheduled_at || after.sent_at) {
        throw new Error("发件身份已修正，但版本核对未通过；请刷新重新审核");
      }
      if (after.approval_available===false) {
        throw new Error("本人邮箱已绑定，但还有审批条件未通过；请在邮件卡片查看原因");
      }
      const approved=await post(`/api/email-outbox/${encodeURIComponent(m.id)}/approve-and-schedule`,{
        expected_content_hash:after.content_hash,
        approved_by:session.user.id,confirm_country_policy_exception:false,
        reason:"本人确认原可见内容与签名一致，4193绑定后批准并定时排程",
      });
      if (approved?.approved!==true || approved.email_sent!==false) {
        throw new Error("没有得到有效的本人批准回执，请核查真实状态");
      }
      approvedSuccessfully=true;
      toast(approved.scheduled ? "本人邮箱已批准并进入定时队列；尚未发送" :
        "邮件已获批准，但4193入队未确认："+(approved.reason||approved.queue_state||"待核查"),
        approved.scheduled ? "ok":"bad");
    } catch (err) {
      toast((rebound ? "发件邮箱已安全绑定，但邮件尚未批准：" : "审批前核验未通过：")
        +String(err?.message||err),"bad");
    } finally {
      b.disabled=false;
      try { await refreshApprovalsAfterAction(m.id,
        { revealApprovedAction: approvedSuccessfully }); } catch (_) {}
    }
  }
  $$("#approvalsBody [data-approval-approve]").forEach((b) => b.addEventListener("click", async () => {
    const m = approvalItems.find((x) => x.id === b.dataset.approvalApprove);
    if (!m || !m.content_hash) return;
    const latestBeforeApproval = await loadEmailPreviewDraft(m.id);
    if (latestBeforeApproval.review_held_at) {
      toast("此草稿已挂起，请从已挂起邮件恢复待审核；尚未批准", "warn");
      setView("held");
      void renderHeldEmails({focusId:m.id});
      return;
    }
    let session;
    try { session = await api("/api/session/me", { cache: "no-store" }); }
    catch (err) { toast("当前账号核验失败，拒绝审批：" + String(err?.message || err), "bad"); return; }
    if (m.legacy_unbound_cutover_blocked === true) {
      await approveRetiredCutoverDraft(m,b,session);
      return;
    }
    if (m.mailbox_account_id) {
      if (!m.approval_available || !session?.user?.id) {
        try { await showPersonalApprovalBlockers(m); }
        catch (err) { toast(String(err?.message || err), "bad"); }
        return;
      }
      b.disabled = true;
      try {
        const confirmed = await openActionConfirm({
          title: "确认批准并按照当前时间定时发送？",
          details: [
            ["客户", m.customer_name || m.customer_id],
            ["发件人", m.personal_release?.mailbox_address || "当前登录员工邮箱"],
            ["To", m.to_addr || ""],
            ["Subject", m.subject || ""],
            ["计划发送（北京时间）", m.send_at_beijing || "待设定"],
          ],
          message: m.legacy_approval_restorable
            ? "系统核验原4192签名一致后冻结本人4193邮箱，批准当前可见版本并按所示北京时间立即提交定时队列。"
            : "本次一次完成：先准备追踪版本（如已启用）、批准最终内容哈希，再按所示北京时间提交4193定时队列。邮件不会在批准时提前发出。",
          hint: "排程前会检查未来时间、客户工作时段和全部发送门禁；只有取得真实队列回执才算入队成功。",
          confirmText: "批准并定时发送",
        });
        if (!confirmed) return;
        const result = await waitForApprovalReceipt(approveConfirmedPersonalVersion(
          m, session, "当前登录员工本人一次确认批准最终邮件版本"));
        if(result.scheduled){
          toast(result.trackingPrepared
            ? "追踪已准备，邮件已批准并加入本人4193定时队列"
            : "邮件已批准并加入本人4193定时队列","ok");
        }else{
          toast("邮件已批准，但尚未取得4193排程回执："+String(result.approved.reason||
            result.scheduleState||"待核查")+
            "。请检查当前状态；系统不会重复提交。","bad");
        }
        await refreshApprovalsAfterAction(m.id,
          { revealApprovedAction: !result.scheduled });
      } catch (err) {
        if (err?.code === "approval_receipt_timeout") {
          try {
            const latest=(await api("/api/email-approvals?sent_history_limit=0",{cache:"no-store"}))
              ?.items?.find(x=>x.id===m.id);
            if (latest?.status==="scheduled" && latest.email_mcp_msgid)
              toast("原请求已入4193定时队列；未再次提交","ok");
            else if (latest?.status==="approved" && latest.approval_valid === true)
              toast("原请求已批准，但排程仍需核对。不会自动重复提交","bad");
            else toast("审批及排程响应超时；请刷新核实当前真实状态，禁止重复点击","bad");
          } catch (_) {
            toast("审批回执不确定，且状态查询失败；请刷新核对，不要连续重复点击","bad");
          }
          try { await refreshApprovalsAfterAction(m.id); } catch (_) {}
        } else {
          toast("审批失败，未发送邮件：" + String(err?.message || err), "bad");
          try { await refreshApprovalsAfterAction(m.id); } catch (_) {}
        }
      } finally {
        b.disabled = false;
      }
      return;
    }
    const confirmed = await openActionConfirm({
      title: "确认批准当前邮件版本？",
      details: [
        ["客户", m.customer_name || m.customer_id],
        ["To", m.to_addr || ""],
        ["Subject", m.subject || ""],
      ],
      message: "批准会绑定当前 content_hash。",
      hint: "本步骤只批准当前版本，不会发送邮件。",
      confirmText: "确认批准",
    });
    if (!confirmed) return;
    await guard(() => post(`/api/email-outbox/${m.id}/approve`, {
      expected_content_hash: m.content_hash,
      approved_by: "user",
      confirm_country_policy_exception: false,
      reason: "待审批邮件集中页人工批准当前版本",
    }), "当前邮件版本已批准");
    await refreshApprovalsAfterAction(m.id, { revealApprovedAction: true });
  }));
  $$("#approvalsBody [data-approval-revoke]").forEach((b) => b.addEventListener("click", async () => {
    if (!confirm("撤销当前邮件版本的批准？")) return;
    await guard(() => post(`/api/email-outbox/${b.dataset.approvalRevoke}/revoke-approval`, {
      reason: "待审批邮件集中页人工撤销批准",
    }), "已撤销批准");
    await refreshApprovalsAfterAction();
  }));
  $$("#approvalsBody [data-approval-send]").forEach((b) => b.addEventListener("click", () => {
    const m = approvalItems.find((x) => x.id === b.dataset.approvalSend);
    void submitImmediateSend(m, b, false);
  }));
  $$("#approvalsBody [data-approval-send-expired]").forEach((b) => b.addEventListener("click", () => {
    const m = approvalItems.find((x) => x.id === b.dataset.approvalSendExpired);
    void submitImmediateSend(m, b, true);
  }));
  $$("#approvalsBody [data-approval-reschedule]").forEach((b) => b.addEventListener("click", () => {
    const m = approvalItems.find((x) => x.id === b.dataset.approvalReschedule);
    if (!m || !m.content_hash) return;
    openBeijingTimePicker({
      title: "重新设定邮件发送时间",
      subtitle: `${m.customer_name || m.customer_id} · ${m.to_addr || ""}`,
      confirmText: "设为新时间",
      onConfirm: async (normalized) => {
        if (!confirm(`确认把 ${m.id} 的计划发送时间改为 ${normalized}？\n\n只修改同一封 AI 草稿的时间，不会调用 Email MCP、不会排程、不会发送。由于发送时间属于审批版本，修改后需要重新人工批准。`)) return;
        try {
          if (m.mailbox_account_id) {
            await guard(() => patch(`/api/email-outbox/${encodeURIComponent(m.id)}`, {
              send_at_beijing: normalized,
              manual_send_time_override: true,
              reason: "当前员工本人重新设定发送时间；旧批准自动失效",
            }), "发送时间已更新；请重新批准当前版本");
          } else {
            await guard(() => post(`/api/email-outbox/${m.id}/reschedule`, {
              expected_content_hash: m.content_hash,
              send_at_beijing: normalized,
              reason: "待审批页人工重新设定过期发送时间",
            }), "发送时间已更新，请重新批准当前版本");
          }
        } catch (e) { return; }
        await refreshApprovalsAfterAction(m.id);
      },
    });
  }));
  $$("#approvalsBody [data-approval-confirm-manual-time]").forEach((b) => b.addEventListener("click", async () => {
    const m=approvalItems.find(x=>x.id===b.dataset.approvalConfirmManualTime);
    if (!m?.content_hash || !m.send_at_beijing || m.planned_time_expired) return;
    const confirmed=await openActionConfirm({
      title:"确认采用你指定的北京时间？",
      details:[["邮件",m.id],["收件人",m.to_addr||""],
        ["北京时间",m.send_at_beijing]],
      message:"这封邮件将不再检测客户国家、时区及当地工作时间。仅确认时间，不会批准、入队或发送邮件。",
      hint:"确认时间后点击「批准并定时发送」，通过全部检查即自动排程，无需第二次点击。",
      confirmText:"确认按此北京时间",
    });
    if (!confirmed)return;
    b.disabled=true;
    try {
      await patch(`/api/email-outbox/${encodeURIComponent(m.id)}`,{
        expected_content_hash:m.content_hash,
        send_at_beijing:m.send_at_beijing,
        manual_send_time_override:true,
        reason:"CRM 本人明确确认当前北京时间，跳过客户本地时段校验",
      });
      toast("已确认人工北京时间；下一步直接批准并定时发送。当前尚未入队。","ok");
      await refreshApprovalsAfterAction(m.id);
    }catch(err){
      toast("确认人工时间失败："+String(err?.message||err),"bad");
      try{await refreshApprovalsAfterAction(m.id);}catch(_){}
    }finally{b.disabled=false;}
  }));
  // A missing customer location is a correct fail-closed send gate, but must
  // not strand an otherwise editable draft behind an unhelpful 409. Let the
  // human confirm geography, then replan the SAME unsent EML without approval.
  async function repairApprovalCustomerLocation(m) {
    const detail=await api(`/api/customers/${encodeURIComponent(m.customer_id)}`,{cache:"no-store"});
    const customer=detail?.customer;
    if (!customer || customer.id!==m.customer_id)
      throw new Error("客户档案已变化，请刷新审核页面");
    const contact=(detail.contacts||[]).find(c=>c.id===m.contact_id);
    const phone=String(contact?.phone||"").trim();
    // Country code from the original card is only a visible suggestion:
    // it never becomes customer geography until the owner saves the form.
    const taiwanPhone=/^\+886(?:\d|[\s()\-])/.test(phone);
    openCustomerLocationForm(customer,{
      suggestedCountry: !customer.country && taiwanPhone ? "中国台湾" : "",
      suggestedTimezone: !customer.country && taiwanPhone ? "Asia/Taipei" : "",
      suggestionReason: taiwanPhone
        ? `名片联系电话 ${phone} 使用 +886 区号，初步建议中国台湾／Asia/Taipei；请你核对实际办公地再保存。`
        : "此客户尚缺可用于排程的国家／时区。请根据可靠资料确认实际办公地。",
      afterSave: async () => {
        try {
          const latest=(await api("/api/email-approvals?sent_history_limit=0",{cache:"no-store"}))
            ?.items?.find(x=>x.id===m.id);
          if (!latest || latest.content_hash!==m.content_hash ||
              !["draft","awaiting_approval","approved"].includes(latest.status))
            throw new Error("邮件版本已变化，请核对当前审核稿");
          const updated=await post(`/api/email-outbox/${encodeURIComponent(m.id)}/refresh-local-send-time`,{
            expected_content_hash:latest.content_hash,
            reason:"负责人确认国家／时区后刷新客户最近工作时间；不批准、不发送"
          });
          // AQ04G.refresh returns sent/scheduled, not the old email_sent /
          // remote_queued fields. Checking nonexistent keys displayed a
          // false failure after a successful, safe local-time refresh.
          if (!updated?.updated || updated.sent!==false || updated.scheduled!==false)
            throw new Error("未取得明确的重新排期回执");
          toast(`已按 ${updated.tz} 更新至 ${updated.send_at_beijing}（北京时间），请审核新版`,"ok");
        } catch(error) {
          toast("客户国家／时区已保存，但邮件时间尚未更新："+String(error?.message||error),"bad");
        } finally { await refreshApprovalsAfterAction(m.id); }
      },
    });
  }
  $$("#approvalsBody [data-approval-refresh-local]").forEach((b) => b.addEventListener("click", async () => {
    const m=approvalItems.find(x=>x.id===b.dataset.approvalRefreshLocal);
    if (!m || !m.content_hash) return;
    b.disabled=true;
    try {
      if (!String(m.customer_country||"").trim()) {
        await repairApprovalCustomerLocation(m);
        return;
      }
      const updated=await post("/api/email-outbox/"+encodeURIComponent(m.id)+"/refresh-local-send-time",{
        expected_content_hash:m.content_hash,
        reason:"用户更新至客户最近可执行工作时间；仅修改待审计划"
      });
      if (updated?.updated) {
        toast("已更新到客户最近工作时间；需要重新审核后定时发送","ok");
        await refreshApprovalsAfterAction(m.id);
      }
    } catch(err) {
      if (/客户国家或时区不足|客户国家或时区无法|客户时区.*无法/i.test(String(err?.message||""))) {
        try { await repairApprovalCustomerLocation(m); }
        catch(locError) { toast("无法打开客户位置设置："+String(locError?.message||locError),"bad"); }
      } else toast("刷新客户当地时间失败："+String(err?.message||err),"bad");
    } finally {b.disabled=false;}
  }));
  // A previously claimed 4193 intent may be in_flight: a signed GET is
  // safe, but never treat that state as permission to create a second POST.
  $$("#approvalsBody [data-approval-reconcile-handoff]").forEach((b) => b.addEventListener("click", async () => {
    const m=approvalItems.find((x) => x.id===b.dataset.approvalReconcileHandoff);
    if (!m?.mailbox_account_id || !["in_flight","needs_reconcile"].includes(m.personal_handoff_state)) return;
    b.disabled=true;
    try {
      const result=await post(`/api/email-outbox/${encodeURIComponent(m.id)}/reconcile-personal-handoff`,{});
      if (result?.state==="accepted" && result.ok===true) {
        toast("4193 签名回执已确认原定时任务，不会重新入队", "ok");
      } else {
        toast("原定时任务尚未获得可靠回执；系统未重新入队或发送", "bad");
      }
    } catch(e) {
      toast("4193 排程回执核对失败："+String(e?.message||e),"bad");
    } finally {
      b.disabled=false;
      await refreshApprovalsAfterAction(m.id);
    }
  }));
  $$("#approvalsBody [data-approval-schedule]").forEach((b) => b.addEventListener("click", async () => {

    const m = approvalItems.find((x) => x.id === b.dataset.approvalSchedule);
    if (!m || !m.content_hash) return;
    if (m.mailbox_account_id && !m.schedule_available &&
        !["prepared","needs_reconcile"].includes(m.personal_handoff_state)) {
      toast(m.schedule_block_reason || "当前员工邮箱定时发送尚未就绪", "bad");
      return;
    }
    if (!confirm(`确认定时发送？\n\n客户：${m.customer_name || m.customer_id}\nTo: ${m.to_addr || ""}\n时间（北京）：${m.send_at_beijing || ""}\nSubject: ${m.subject || ""}\n\n系统会先核实该邮件是否已入队；已有真实排程只恢复 CRM 显示，不会重复入队。否则按原审批执行发送前风控后入队。`)) return;
    if (m.mailbox_account_id) {
      const id=encodeURIComponent(m.id);
      b.disabled=true;
      try {
        if (m.personal_handoff_state === "needs_reconcile") {
          // A remote scheduled job may already exist even when CRM missed
          // the initial 4193 ACK (e.g. second-precision time normalization).
          // Settle that signed, exact owner/hash/time receipt FIRST; never
          // try to recover/re-post an already existing remote queue record.
          const settled=await post(`/api/email-outbox/${id}/reconcile-personal-handoff`,{});
          if (settled?.state === "accepted") {
            if (settled?.ok!==true || settled?.requires_delivery_reconciliation) {
              toast("4193 已有排程或投递进度，正在核对；请勿重复创建", "bad");
            } else {
              toast("已核实原 4193 定时任务，CRM 已同步到定时队列；没有重复入队", "ok");
            }
            await refreshApprovalsAfterAction(m.id);
            return;
          }
          if (settled?.state !== "needs_reconcile" || !settled?.requires_reconciliation) {
            throw new Error("旧 4193 定时状态不明，禁止重复创建任务");
          }
          // Only a confirmed ABSENT remote receipt may re-arm the old
          // attempt. The existing non-replay audit checks still apply.
          const recovered=await post(`/api/email-outbox/${id}/rearm-personal-handoff`,{
            expected_content_hash:m.content_hash,confirmed_by_owner:true
          });
          if (recovered?.ok!==true || recovered.state!=="prepared"
              || recovered.remote_not_found_verified!==true
              || recovered.new_dispatch!==false) {
            throw new Error("旧定时交接尚未确认完全未入队；没有重新提交排程");
          }
        }
        const prepared=await post(`/api/email-outbox/${id}/prepare-personal-handoff?expected_content_hash=${encodeURIComponent(m.content_hash)}`,{});
        if (prepared?.ok!==true || !["prepared"].includes(prepared.state)) {
          throw new Error("本人邮件交接准备未确认；没有创建远端定时任务");
        }
        const result=await post(`/api/email-outbox/${id}/dispatch-personal-handoff`,{});
        if (result?.ok===true && result.state==="accepted" && result.remote_msgid) {
          toast("本人邮箱已确认定时任务入队；邮件尚未发送", "ok");
        } else if (result?.state==="needs_reconcile" || result?.requires_reconciliation) {
          toast("定时入队结果待核对。请勿重复创建；系统将按同一邮件编号读取 4193 回执。", "bad");
        } else if (result?.state==="prepared" && result?.remote_post_attempted===false) {
          toast("4193 回执预检连接暂不可用，没有发起排程提交；连接恢复后可重新确认。", "bad");
        } else {
          throw new Error("4193 未返回可核实的定时入队回执；没有报告排程成功");
        }
      } catch (e) {
        toast("本人邮箱定时发送未确认："+String(e.message||e),"bad");
        await refreshApprovalsAfterAction(m.id);
        return;
      } finally {
        b.disabled=false;
      }
      await refreshApprovalsAfterAction(m.id);
      return;
    }
    try {
      const p1 = p1RetryContext && p1RetryContext.channel === "email" && p1RetryContext.id === m.id ? p1RetryContext : null;
      await guard(() => post(`/api/email-outbox/${m.id}/schedule`, {
        expected_content_hash: m.content_hash,
        reason: p1 ? `P1 安全重排：${p1.taskId}/${p1.verificationId}` : "待审批邮件集中页确认定时发送",
        p1_task_id: p1 ? p1.taskId : null,
        p1_verification_id: p1 ? p1.verificationId : null,
      }), "Email MCP 定时任务已创建");
      if (p1) p1RetryContext = null;
    } catch (e) { return; }
    await refreshApprovalsAfterAction(m.id);
  }));
  $$("#approvalsBody [data-approval-cancel]").forEach((b) => b.addEventListener("click", async () => {
    const m = approvalItems.find((x) => x.id === b.dataset.approvalCancel);
    if (!m) return;
    if (!confirm(`确认取消定时并退回待审核？\n\n${m.customer_name || m.customer_id} · ${m.subject || "无主题"}\n\n保留原 To/CC、主题、正文和附件，不调用 AI 重新生成；旧任务编号封存，新审核稿需要再次批准，不会自动发送。`)) return;
    b.disabled = true;
    if (m.mailbox_account_id) {
      try {
        const result=await post(`/api/email-outbox/${encodeURIComponent(m.id)}/cancel-personal-delivery`,{});
        if (result?.state==="cancelled") {
          if (result.new_id) {
            approvalFocus={channel:"email",id:result.new_id,
              note:"个人队列取消已获正式回执：旧编号封存，新邮件为原文案的待审核版本；请核对时间和附件后重新批准。"};
            toast("本人邮箱已确认取消；原邮件已自动复制为新编号的待审核稿，未发送", "ok");
          } else {
            toast("本人邮箱已确认取消；同一待办已存在发送记录或需人工核查，未创建重复邮件", "bad");
          }
        } else if (result?.state==="delivery_unknown" || result?.status==="delivery_unconfirmed") {
          toast("4193 已执行过该邮件，投递结果尚未确认，无法再取消定时；该编号已封存且禁止自动重发。", "bad");
        } else if (result?.state==="cancel_requested" || result?.requires_reconciliation) {
          toast("已提交个人队列取消核验，但尚未确认取消；请勿重新排程或重复发送。", "bad");
        } else if (result?.status==="sent" || result?.state==="accepted") {
          toast("邮件已进入发送或已发送，取消未生效；请核对投递回执。", "bad");
        } else {
          toast("个人定时取消未取得明确回执，请核对 4193 队列。", "bad");
        }
      } catch (e) {
        toast("本人邮箱定时取消未确认："+String(e.message||e),"bad");
      }
      await refreshApprovalsAfterAction(approvalFocus?.channel==="email" &&
            approvalFocus?.id!==m.id ? approvalFocus.id : m.id);
      b.disabled=false;
      return;
    }
    const result = await cancelEmailScheduleToReview(
      m.id, "待审批集中页取消定时并恢复原稿",
    );
    if (result?.new_id) approvalFocus = {
      channel: "email", id: result.new_id,
      note: "取消定时成功：原稿已保留，当前为全新未批准的审核版本；请重新确认发送时间后再批准。",
    };
    await refreshApprovalsAfterAction(result?.new_id || null);
    b.disabled = false;
  }));
  $$("#approvalsBody [data-approval-delete]").forEach((b) => b.addEventListener("click", async () => {
    const m = approvalItems.find((x) => x.id === b.dataset.approvalDelete);
    if (!m) return;
    if (!confirm(`删除这封 CRM 邮件草稿？\n\n${m.customer_name || m.customer_id} · ${m.subject || "无主题"}\n\n这不会向邮箱服务器发送任何内容。`)) return;
    await guard(() => del(`/api/email-outbox/${m.id}`), "邮件草稿已删除");
    await refreshApprovalsAfterAction();
  }));
}

/* ============================================================
 * 一、客户视图
 * ============================================================ */
function params() {
  const q = encodeURIComponent($("#q").value.trim());
  return `/api/customers?q=${q}&priority=${$("#priority").value}` +
    `&stage=${encodeURIComponent($("#stage").value)}&excluded=${$("#excluded").value}` +
    `&order=${$("#order").value}&limit=500&compact=1`;
}

function statusPill(c) {
  const st = c.status || "（未设状态）";
  const tag = TAX.stage_of[st] || "—";
  return `<span class="pill st" title="${esc(tag)}">${esc(st)}</span>`;
}

let customerListLoadPromise = null;
function ensureCustomerListLoaded(force = false) {
  const list = $("#list");
  if (!force && list?.dataset.loaded === "1") return Promise.resolve();
  if (customerListLoadPromise) return customerListLoadPromise;
  customerListLoadPromise = loadList().finally(() => { customerListLoadPromise = null; });
  return customerListLoadPromise;
}

async function loadList() {
  const keep = $("#list").scrollTop;
  const data = await api(params());
  $("#list").innerHTML = data.items.map((c) => `
    <div class="item ${c.id === currentId ? "active" : ""}" data-id="${c.id}">
      <div class="name">${esc(c.name)}</div>
      <div class="meta">
        ${c.priority ? `<span class="pill ${esc(c.priority)}">${esc(c.priority)}</span>` : ""}
        ${statusPill(c)}
        ${c.country ? `<span>${esc(c.country)}</span>` : ""}
        ${c.n_inbound_real > 0 ? `<span class="pill reply">有效回复 ${c.n_inbound_real}</span>` : ""}
        ${c.excluded ? (c.source_primary === "Customer Intake" && c.status === "待背调"
          ? `<span class="pill warn">已建档 · 官网核验中</span>`
          : `<span class="pill ex">已排除</span>`) : ""}
      </div>
      <div class="last">
        ${c.n_events} 事件
        ${c.days_since_last != null ? ` · ${c.days_since_last} 天前互动` : ""}
        ${c.need_followup ? `<span class="pill warn">该跟进</span>` : ""}
        ${c.next_due ? ` · 待办 ${d10(c.next_due)}` : ""}
      </div>
    </div>`).join("") || `<div class="empty">无匹配客户</div>`;
  $("#listFoot").textContent = `共 ${data.total} 家（显示 ${data.items.length}）`;
  $("#list").dataset.loaded = "1";
  $$("#list .item").forEach((el) =>
    el.addEventListener("click", async () => {
      const id = el.dataset.id;
      document.body.classList.add("show-detail");
      $("#detail").innerHTML = `<div class="detail-head"><button id="btnBackLoading" class="ghost mobile-only">← 返回客户列表</button><div class="empty">正在加载客户详情…</div></div>`;
      $("#btnBackLoading")?.addEventListener("click", () => {
        document.body.classList.remove("show-detail");
        loadList();
      });
      try {
        await selectCustomer(id);
      } catch (e) {
        console.error("selectCustomer failed", id, e);
        $("#detail").innerHTML = `<div class="detail-head"><button id="btnBackError" class="ghost mobile-only">← 返回客户列表</button><div class="alert bad"><b>客户详情加载失败</b><br>${esc(e?.message || e || "未知错误")}<br><span class="faint">客户：${esc(id)}</span></div></div>`;
        $("#btnBackError")?.addEventListener("click", () => {
          document.body.classList.remove("show-detail");
          loadList();
        });
        toast(`客户详情加载失败：${e?.message || e}`, "bad");
      }
    }));
  $("#list").scrollTop = keep;
}

function dotClass(e) {
  if (e.event_type && e.event_type.includes("退信")) return "bad";
  if (e.direction === "in") return "in";
  return "out";
}

function cadenceHtml(c) {
  if (!c.cadence) return "";
  const k = c.cadence;
  return `<div class="cadence ${k.due ? "due" : ""}">
    <span class="stage">节奏 · ${esc(k.stage)}</span>
    <span class="act">${k.due ? "⏰ 到点了：" : "下一步："}${esc(k.action)}</span>
    <span class="faint">首次触达 ${k.days_since_first ?? "—"} 天前 · 最后一次外发 ${k.days_since_last_out ?? "—"} 天前</span>
  </div>`;
}

function sendPlanHtml(sp) {
  if (!sp) return "";
  if (!sp.tz) return `<div class="alert warn">未识别时区，无法换算推荐发送时间。请在本页「资料」里补上国家或时区。</div>`;
  const cp = (v) => `data-copy="${esc(v || "")}"`;
  return `<div class="sendplan">
    <div class="slot"><div class="t">推荐发邮件（客户当地）</div>
      <div class="v">${esc(sp.email_local || "—")}</div>
      <div class="bj">北京时间 ${esc(sp.email_bj || "—")} <button class="mini" ${cp(sp.email_bj)}>复制</button></div></div>
    <div class="slot"><div class="t">推荐发 WhatsApp（客户当地）</div>
      <div class="v">${esc(sp.wa_local || "—")}</div>
      <div class="bj">北京时间 ${esc(sp.wa_bj || "—")} <button class="mini" ${cp(sp.wa_bj)}>复制</button></div></div>
    <div class="slot"><div class="t">时区 / 依据</div>
      <div class="v">${esc(sp.tz)}</div>
      <div class="bj">${esc(sp.note || "")}</div></div>
  </div>`;
}

function verifyPill(k) {
  const r = k.verify_result;
  if (!r) return `<span class="pill st">未核验</span>`;
  const cls = r === "通过" ? "ok" : (r === "待核验" ? "warn" : "bad");
  return `<span class="pill ${cls}" title="${esc(k.verify_note || "")}">${esc(r)}</span>`;
}

function qevContactLabel(q) {
  if (!q) return null;
  const status=String(q.status||"");
  if(q.historical_reachable&&q.passed_for_ai)return [q.proactive_business_route_prohibited?"历史邮箱可达 · 禁止主动开发":"历史邮箱可达 · 免重复核验",q.proactive_business_route_prohibited?"warn":"ok"];
  if(status==="historical_reachable")return ["历史可达证据待复核","warn"];
  if (q.verdict==="valid" && q.proactive_business_route_prohibited)
    return ["QEV 有效 · 禁止主动开发","warn"];
  if (status==="passed") return q.passed_for_ai
    ? ["QEV API 已通过","ok"] : ["QEV 结果待人工复核","warn"];
  if (status==="blocked" && q.verdict==="invalid")
    return [q.is_fresh ? "QEV API 验证无效" : "QEV 曾判无效 · 待人工复核","bad"];
  if (status==="uncertain") {
    if (q.verdict==="valid") {
      if (!q.is_fresh) return ["QEV 有效 · 待人工复核","warn"];
      if (q.passed_for_ai) return ["QEV 有效 · 证据支持写信","ok"];
      return [q.disposable===1?"QEV 有效 · 临时邮箱风险":q.accept_all===1?"QEV 有效 · Catch-all，待证据复核":"QEV 有效 · 风险待复核","warn"];
    }
    return ["QEV Unknown · 待复核","warn"];
  }
  if (status==="mx_blocked") return ["MX 无有效邮件服务器 · QEV 未调用","bad"];
  if (status==="mx_retry") return ["DNS 查询异常 · 待复核","warn"];
  if (status==="retry") return ["QEV API 调用失败 · 待人工复核（不自动重试）","warn"];
  if (status==="queued") return ["QEV 排队待验证","st"];
  if (status==="verifying" || status==="mx_checking")
    return ["邮箱验证执行中","st"];
  return ["QEV 校验待确认","warn"];
}

function qevContactHistoryHtml(k) {
  const q=k.qev_verification;
  const stage=qevContactLabel(q);
  if (!q || !stage) return "";
  const reasons={
    rejected_email:"服务商判定邮箱不可投递",
    accepted_email:"服务商报告地址有效；仍需结合安全标志",
    mx_no_mail_exchange:"域名无有效 MX，不调用第三方 API",
    mx_dns_inconclusive:"DNS 结果不确定，未调用第三方 API",
    provider_exception:"第三方接口异常",
    provider_unsuccessful:"第三方接口未成功返回",
    network_or_timeout:"第三方连接超时或不可用（旧记录）",
    api_timeout:"第三方 API 请求超时",
    api_network_error:"第三方网络连接失败",
    verified_email_mismatch:"第三方返回了不匹配的邮箱地址",
  };
  const friendly=(v)=>reasons[v]||v||"—";
  const entries=(q.history||[]).map(h=>{
    const stage=h.stage==="mx"?"免费 MX":"QuickEmailVerification API";
    const result=h.result==="passed"?"通过":
      h.result==="blocked"?"无效":h.result==="uncertain"?(h.provider_verdict==="valid"?"有效 · 有风险":h.provider_verdict==="unknown"?"Unknown":"风险待复核"):
      h.result==="mx"?"MX":h.result==="in_flight"?"调用已预留":
      h.result||"未知";
    return `<div class="faint" style="padding:4px 0;border-bottom:1px solid var(--border,#ddd)">
      ${esc(h.at||"—")} · ${esc(stage)} · ${esc(result)}
      · ${esc(friendly(h.reason))}
      ${h.api_call_reserved?" · 第三方调用已计入请求审计":" · 不扣第三方额度"}
    </div>`;
  }).join("");
  return `<details class="qev-contact-history" style="margin:5px 0 8px">
    <summary class="faint" style="cursor:pointer">
      <b>查看邮箱验证记录</b> · ${esc(q.provider)} · 最近检查 ${esc(q.checked_at||"未完成")}
    </summary>
    <div class="faint" style="padding:7px 8px">
      当前邮箱：${esc(q.email)} · 结果：<b>${esc(stage[0])}</b>
      · 服务商结果：${esc(q.verdict||"—")}
      · 原因：${esc(friendly(q.reason))}
      · safe_to_send：${q.safe_to_send===1?"是":q.safe_to_send===0?"否":"未确认"}
      · Catch-all：${q.accept_all===1?"是":q.accept_all===0?"否":"未确认"}
      · 部门邮箱：${q.role_email===1?"是":q.role_email===0?"否":"未确认"}
      · 临时邮箱：${q.disposable===1?"是":q.disposable===0?"否":"未确认"}
      · QEV 写信风险评估：${q.passed_for_ai?"通过（仍需商务资格及审批）":"待复核或不通过"}
      · 原核验时间参考期限：${esc(q.valid_until||"无")}（不触发自动复验）
      · 已尝试第三方调用：${Number(q.attempts||0)} 次
    </div>
    ${entries||'<div class="faint">尚无历史 API 调用；可能正在等待 MX 或第三方排队。</div>'}
    <div class="faint">记录按邮箱地址分别保存。修改联系人邮箱后，新地址必须独立验证。无效结果不等于永久禁联。</div>
  </details>`;
}

function qevRecoveryProgressHtml(jobs) {
  if (!Array.isArray(jobs) || !jobs.length) return "";
  const states={
    pending:"等待恢复任务",checking_alternatives:"筛选备用联系人",
    verifying_email:"备用邮箱正在验证",research_required:"等待采购联系人背调",
    researching:"采购联系人背调进行中",
    ready_for_draft:"新收件人已通过验证 · 等待 AI 写信",
    existing_email_protected:"旧邮件受保护 · 核对安全替代条件",
    awaiting_approval:"新邮件已生成 · 等待人工审批",
    retry_wait:"等待限定重试",needs_human:"需要人工核查",
    completed:"恢复流程已完成",closed:"恢复流程已关闭"
  };
  return `<section class="card" style="padding:12px;margin:12px 0">
    <b>QEV 无效邮箱 · 自动联系人恢复（${jobs.length}）</b>
    <div class="faint">不会因为一个无效邮箱放弃整家客户；不会自动批准、排程或发送邮件。</div>
    ${jobs.map(j=>`<details style="border-top:1px solid var(--border,#ddd);margin-top:9px;padding-top:9px">
      <summary style="cursor:pointer"><b>${esc(states[j.state]||j.state)}</b> · 旧邮箱
        ${esc(j.failed_email)}${j.new_email_id?" · 新待审 "+esc(j.new_email_id):""}</summary>
      <div class="faint" style="padding:8px">
        QEV 原因：${esc(j.verification_reason||"—")} · ${esc(j.verification_at||"—")}
        · 新候选 ${esc(j.selected_contact_id||"待确定")}
        · 已检查 ${(j.candidates_checked||[]).length} 人
        · 研究次数 ${Number(j.research_calls||0)}
        · 下次推进 ${esc(j.next_worker_at||"待人工处理")}
        · 最近原因 ${esc(j.last_reason||"—")}
      </div>
      ${(j.candidates_checked||[]).map(x=>`<div class="faint">
        候选 ${esc(x.contact_id)} · QEV ${esc(x.qev||"待核验")}</div>`).join("")}
      ${(j.history||[]).map(x=>`<div class="faint" style="padding:4px 0;border-bottom:1px solid var(--border,#ddd)">
        ${esc(x.happened_at)} · ${esc(states[x.new_state]||x.new_state)}
        · ${esc(x.reason)}${x.new_email_id?" · "+esc(x.new_email_id):""}</div>`).join("")}
    </details>`).join("")}
  </section>`;
}

function contactsHtml(c, contacts) {
  if (!contacts.length) return `<div class="contact"><div class="crow faint">暂无正式联系人；如有潜客研究线索，可在下方继续核验</div></div>`;
  return contacts.slice().sort((a,b) => Number(!!b.is_primary)-Number(!!a.is_primary)).map((k) => `<div class="contact">
    <div class="crow">
      <b>${esc(k.name || "(未具名)")}</b>
      ${k.role ? `<span class="muted">${esc(k.role)}</span>` : ""}
      ${k.email ? `<span>${esc(k.email)}</span>` : `<span class="faint">无邮箱</span>`}
      ${k.whatsapp ? `<span class="faint">WA ${esc(k.whatsapp)}</span>` : ""}
      ${k.wechat ? `<span class="faint">微信 ${esc(k.wechat)}</span>` : ""}
      ${k.phone ? `<span class="faint">${esc(k.phone)}</span>` : ""}
      ${k.level ? `<span class="pill">${esc(k.level)}</span>` : ""}
      ${k.is_primary ? `<span class="pill pri">推荐收件人</span>` : ""}
      ${String(k.source || "").startsWith("LUOKE_REPLIED_CONTACT:") ? `<span class="pill pri" title="${esc(String(k.source).slice(21))}">洛可客户真实回复 · 已同步</span>` : ""}
      ${k.is_fallback ? `<span class="pill fb">回退收件人</span>` : ""}
      ${k.is_do_not_send ? (String(k.source || "").startsWith("LUOKE_SAVED_CONTACT:") ? `<span class="pill warn">历史名片 · 待重新核验</span>` : `<span class="pill ex">禁止发送</span>`) : ""}
      ${k.email ? verifyPill(k) : ""}
      ${k.qev_verification && qevContactLabel(k.qev_verification)
        ? `<span class="pill ${qevContactLabel(k.qev_verification)[1]}" title="与左侧 MX 技术核验独立：这是 QuickEmailVerification 邮箱投递风险检查">${esc(qevContactLabel(k.qev_verification)[0])}</span>` : ""}
    </div>
    ${qevContactHistoryHtml(k)}
    <div class="cact">
      ${k.email ? `<button class="mini" data-vfy="${k.id}">核验邮箱</button>` : ""}
      <button class="mini" data-research-contact="${esc(k.id)}">以此联系人为线索重新背调</button>
      ${k.email && !k.is_primary ? `<button class="mini" data-pri="${k.id}">设为推荐</button>` : ""}
      ${k.email && !k.is_fallback ? `<button class="mini" data-fb="${k.id}">设为回退</button>` : ""}
      <button class="mini" data-dnd="${k.id}" data-on="${k.is_do_not_send ? 1 : 0}">${k.is_do_not_send ? "解除禁发" : "标记禁发"}</button>
      <button class="mini" data-edit="${k.id}">编辑</button>
      <button class="mini danger" data-delcon="${k.id}">删除</button>
    </div>
  </div>`).join("");
}

function prospectResearchContactsHtml(items) {
  if (!Array.isArray(items) || !items.length) return "";
  // Research leads stay outside formal CRM contacts and outbound recipients.
  const label = (k) => k.verification_status === "accepted"
    ? "研究已接受 · 未入正式联系人"
    : k.verification_status === "rejected" ? "研究已排除"
    : k.verification_status === "verified" ? "研究已核验 · 未入正式联系人"
    : "待核验研究线索";
  const sourceUrl = (value) => {
    try {
      const url = new URL(String(value || ""));
      return ["http:", "https:"].includes(url.protocol) ? url.href : "";
    } catch (_) { return ""; }
  };
  const cards = items.map((k) => {
    const confidence = Number(k.confidence);
    const pct = Number.isFinite(confidence) && confidence >= 0 && confidence <= 1
      ? Math.round(confidence * 100) + "% 研究置信度" : "";
    const source = sourceUrl(k.source_url);
    return `<div class="contact">
      <div class="crow">
        <b>${esc(k.name || "(未具名)")}</b>
        ${k.job_title || k.department ? `<span class="muted">${esc(k.job_title || k.department)}</span>` : ""}
        <span class="pill warn">${esc(label(k))}</span>
        ${pct ? `<span class="faint">${esc(pct)}</span>` : ""}
        ${k.is_gateway ? '<span class="pill">官网转介入口</span>' : ""}
      </div>
      <div class="crow">
        ${k.email ? `<span>Email：${esc(k.email)}</span>` : ""}
        ${k.phone ? `<span>电话：${esc(k.phone)}</span>` : ""}
        ${k.whatsapp ? `<span>WhatsApp：${esc(k.whatsapp)}</span>` : ""}
        ${k.linkedin ? `<span>LinkedIn：${esc(k.linkedin)}</span>` : ""}
      </div>
      ${k.verification_reason || k.role_reason ? `<div class="faint">${esc([k.verification_reason,k.role_reason].filter(Boolean).join(" · "))}</div>` : ""}
      ${k.source_text ? `<div class="faint">研究来源摘录：${esc(k.source_text)}</div>` : ""}
      <div class="cact">
        ${k.email ? `<button class="mini" data-copy="${esc(k.email)}">复制邮箱</button>` : ""}
        ${k.phone ? `<button class="mini" data-copy="${esc(k.phone)}">复制电话</button>` : ""}
        ${source ? `<a class="mini" href="${esc(source)}" target="_blank" rel="noopener noreferrer">查看来源</a>` : ""}
        <span class="faint">来源潜客：${esc(k.candidate_id || "")} · ${esc(k.id || "")}</span>
      </div>
    </div>`;
  }).join("");
  return `<details class="sect prospect-research-contacts" ${items.length <= 4 ? "open" : ""}>
    <summary>潜客研究联系人 · ${items.length} 条未转入正式联系人</summary>
    <div class="faint">来自潜客阶段的研究线索；仅供人工核验，不参与 AI 发信收件人选择或自动发送。</div>
    ${cards}
  </details>`;
}

function linkedSourceCustomersHtml(items) {
  if (!Array.isArray(items) || !items.length) return "";
  return `<details class="sect linked-source-customers" open>
    <summary>已归并的原始客户档案 · ${items.length} 份</summary>
    <div class="faint">为防止重复开发已统一到当前主客户。原始客户号、联系人、研究、历史邮件及审计仍各自保存；这些原档不会独立自动发信。</div>
    ${items.map(x => `<div class="contact">
      <div class="crow">
        <b>${esc(x.name || x.id)}</b>
        <span class="faint">${esc(x.id)} · ${esc(x.domain || "")}</span>
        <span class="pill">联系人 ${Number(x.contacts_count || 0)}</span>
        <span class="pill">事件 ${Number(x.events_count || 0)}</span>
        <span class="pill">邮件 ${Number(x.emails_count || 0)}</span>
      </div>
      <div class="cact"><button class="mini" type="button" data-linked-source="${esc(x.id)}">查看原始档案</button></div>
    </div>`).join("")}
  </details>`;
}

function tasksHtml(tasks) {
  if (!tasks.length) return `<div class="contact"><div class="crow faint">无待办</div></div>`;
  return tasks.map((k) => {
    const send = k.is_send ? 1 : 0;
    const hay = `${k.action || ""}\n${k.note || ""}`.toLowerCase();
    const maybeWa = hay.includes("whatsapp") || /\bwa\b/i.test(hay);
    const maybeLinkedIn = hay.includes("linkedin") || hay.includes("领英");
    const maybeBounce = hay.includes("退信") || hay.includes("bounce") || hay.includes("returned");
    const autoRecovery = hay.includes("agent自动恢复中") || hay.includes("当前由 gate recovery 自动研究/核验");
    const aiReplyTask = k.task_type === "reply_ai_clarification" || hay.includes("【ai人工澄清】");
    return `<div class="tl-item">
      <div class="tl-time">${esc(d10(k.due_date))}${k.kind === "info" ? `<br><span class="tz">线索</span>` : ""}</div>
      <div class="tl-dot ${k.status === "done" ? "" : "task"}${send ? " send" : ""}"></div>
      <div class="tl-body"><div class="title">${esc(k.action || "跟进")}<span class="badge">${esc(k.status)}</span>${k.assigned_user_name ? `<span class="badge">负责：${esc(k.assigned_user_name)}</span>` : ""}
        ${autoRecovery ? `<span class="badge" title="系统会按 Gate Recovery 计划自动研究和核验；耗尽后才转人工">系统自动恢复</span>` : (send ? `<span class="badge send" title="${maybeLinkedIn ? "LinkedIn人工动作；完成后记录实际执行结果" : "到点发出后点「完成并记录」，确认实际发送时间并自动写入时间线"}">${maybeLinkedIn ? "LinkedIn人工" : "预约发送"}</span>` : "")}
        ${k.status === "open" && aiReplyTask ? `<button class="mini primary" data-ai-clarification-task="${esc(k.id)}">回答 AI</button>` : ""}
        ${k.status === "open" && !autoRecovery && !aiReplyTask ? `<button class="mini${send ? " primary" : ""}" data-done="${k.id}" data-send="${send}" title="${send ? (maybeLinkedIn ? "记录实际 LinkedIn 动作并完成" : "确认实际发送时间并完成（自动记一条 outbound 事件）") : "标记为已完成"}">${send ? "完成并记录" : "完成"}</button>` : ""}
        ${k.status === "open" && maybeWa && !autoRecovery ? `<button class="mini" data-wa-unavail="${k.id}" title="一键记录WhatsApp不可用；若待办里有备用邮件，会自动转换为备用邮件待发送">WA不可用</button>` : ""}
        ${k.status === "open" && maybeBounce ? `<button class="mini danger" data-email-bounce="${k.id}" title="一键记录邮箱退信，标记联系人禁发并完成该待办">邮箱退信</button>` : ""}
        ${k.status !== "open" && !aiReplyTask ? `<button class="mini" data-reopen="${k.id}">重开</button>` : ""}
        ${k.status === "open" && !maybeLinkedIn && !autoRecovery && !aiReplyTask ? `<button class="mini" data-sendtoggle="${k.id}" data-on="${send}" title="预约发送：完成后会记一条 outbound 事件，闭环跟进节奏">${send ? "取消预约" : "预约发送"}</button>` : ""}</div>
        ${k.note ? noteBlock(k.note) : ""}</div>
    </div>`;
  }).join("");
}

function emailDraftsHtml(items) {
  if (!items.length) return `<div class="contact"><div class="crow faint">暂无邮件草稿</div></div>`;
  return items.map((m) => {
    const files = parseList(m.attachments);
    const bounced = Array.isArray(m.bounced_recipients) ? m.bounced_recipients : parseList(m.bounced_recipients_json);
    const recipientResults = Array.isArray(m.recipient_results) ? m.recipient_results : parseList(m.recipient_results_json);
    const body = String(m.body_text || "");
    const approved = m.approval_valid === true;
    const failed = m.status === "failed";
    const dispatchable = approved && m.status === "approved";
    const personal = Boolean(m.mailbox_account_id);
    const hashShort = m.content_hash ? String(m.content_hash).slice(0, 12) : "未生成";
    const bodyHtml = body ? (isLongText(body)
      ? `<div class="text msg"><div class="msg-preview">${esc(previewOf(body))}</div>${detailButton(body, "邮件草稿 · 正文", [m.subject ? "主题：" + m.subject : "", m.to_addr ? "To：" + m.to_addr : ""])}</div>`
      : `<div class="text">${esc(body)}</div>`) : (m.body_html ? `<div class="faint">HTML 草稿（无纯文本正文）</div>` : "");
    return `<div class="tl-item">
      <div class="tl-time">${esc((m.updated_at || m.created_at || "").slice(0, 16) || "—")}
        ${m.send_at_beijing ? `<br><span class="tz">计划 ${esc(String(m.send_at_beijing).slice(0, 16))}</span>` : ""}</div>
      <div class="tl-dot task ${approved ? "" : "send"}"></div>
      <div class="tl-body">
        <div class="title">${esc(m.subject || "（无主题草稿）")}
          ${m.status === "delivery_unconfirmed" ? `<span class="pill warn">投递未确认 · 不重发</span>` : approved ? `<span class="pill ok">批准有效</span>` : `<span class="pill warn">待批准</span>`}
          <span class="badge">${esc(m.status || "awaiting_approval")}</span>
          <button class="mini" data-email-preview="${m.id}">预览邮件</button>
          ${["draft","awaiting_approval"].includes(m.status) ? `<button class="mini" data-email-ai-rewrite="${esc(m.id)}">AI 重新撰写</button>` : ""}
          ${m.status === "awaiting_approval" && personal ? `<button class="mini primary" data-email-approve="${m.id}">批准并定时发送</button>` : ""}
          ${emailRewriteSource(m) ? `<button class="mini" data-email-preview="${esc(emailRewriteSource(m))}">查看原稿 ${esc(emailRewriteSource(m))}</button>` : ""}
          ${m.status === "approved" && personal ? `<button class="mini primary" data-email-manage="${esc(m.id)}">查看未完成的排程交接</button>` : ""}
          ${dispatchable && !personal && m.send_at_beijing ? `<button class="mini primary" data-email-schedule="${m.id}">定时发送</button>` : ""}
          ${dispatchable ? `<button class="mini" data-email-revoke="${m.id}">撤销批准</button>` : ""}
          ${m.status === "scheduled" ? `<button class="mini danger" data-email-cancel="${m.id}">取消定时</button>` : ""}
          ${m.status === "cancelled" && m.email_mcp_msgid ? `<button class="mini" data-email-restore-cancelled="${esc(m.id)}">恢复原稿待审</button>` : ""}
          ${m.status === "cancelled" && m.smtp_status !== "failed" && (m.email_mcp_msgid || /旧任务已取消|原定时|旧编号/.test(String(m.error || ""))) ? `<button class="mini" data-email-rebuild-cancelled="${esc(m.id)}">用 AI 重新生成</button>` : ""}
          ${m.status === "failed" && /^SMTP pre-send connection\/login failed:/.test(String(m.error || "")) ? `<button class="mini" data-email-recover-presend="${esc(m.id)}">发送前故障 · 重建审核稿</button>` : ""}
          ${["scheduled", "sending"].includes(m.status) ? `<button class="mini" data-email-sync="${m.id}">刷新发送状态</button>` : ""}
          ${["awaiting_approval", "approved"].includes(m.status) ? `<button class="mini" data-email-edit="${m.id}">编辑</button><button class="mini danger" data-email-del="${m.id}">删除</button>` : ""}
          ${dispatchable && !personal && !m.send_at_beijing ? `<button class="mini primary" data-email-send="${m.id}">立即发送</button>` : ""}
        </div>
        <div class="who">To：${esc(m.to_addr || "未填写")}${m.cc ? ` · CC：${esc(m.cc)}` : ""}</div>
        ${m.contact_name || m.contact_email ? `<div class="who">联系人：${esc(m.contact_name || "")} ${esc(m.contact_email || "")}</div>` : ""}
        ${m.task_action ? `<div class="who">关联待办：${esc(m.task_action)}</div>` : ""}
        <div class="who">content_hash：<code>${esc(hashShort)}</code>${approved && m.approved_by ? ` · 批准人 ${esc(m.approved_by)}` : ""}${approved && m.approved_at ? ` · ${esc(String(m.approved_at).slice(0, 16))}` : ""}</div>
        <div class="who">external_id：<code>${esc(m.external_id || m.id)}</code></div>
        ${m.email_mcp_msgid ? `<div class="who">Email MCP msgid：<code>${esc(m.email_mcp_msgid)}</code></div>` : ""}
        ${m.smtp_message_id ? `<div class="who">SMTP Message-ID：<code>${esc(m.smtp_message_id)}</code></div>` : ""}
        ${m.sent_at ? `<div class="who">实际发送（北京）：${esc(String(m.sent_at).slice(0, 19))}</div>` : ""}
        ${m.smtp_status || m.archive_status ? `<div class="who">SMTP：${esc(m.smtp_status || "—")} · Sent归档：${esc(m.archive_status || "—")}</div>` : ""}
        ${m.delivery_status ? `<div class="who">投递状态：${esc(m.delivery_status)}${bounced.length ? ` · 退信地址 ${bounced.map(esc).join("、")}` : ""}</div>` : ""}
        ${recipientResults.length ? `<div class="who tags"><span>SMTP逐地址</span>${recipientResults.map((r) => typeof r === "string" ? `<span class="tag">${esc(r)}</span>` : `<span class="tag ${r.status === "refused" ? "bad" : ""}">${esc(r.address || "—")} · ${esc(r.status || "unknown")}${r.smtp_code ? ` (${esc(r.smtp_code)})` : ""}</span>`).join("")}</div>` : ""}
        ${m.delivery_status === "partial_smtp_refusal" ? `<div class="alert bad">SMTP 只接受了部分地址。系统已报警，并禁止整封自动重发；请仅处理被拒地址。</div>` : ""}
        ${m.delivery_status === "partial_bounce" ? `<div class="alert bad">检测到部分地址永久退信：${bounced.map(esc).join("、")}。只禁发失败地址；同封邮件其他 To/CC 不自动视为失败。</div>` : ""}
        ${m.delivery_status === "bounced" ? `<div class="alert bad">该邮件已记录的全部收件地址均永久退信。相关地址已禁发，请改用已核验的备用联系人/渠道。</div>` : ""}
        ${["temporary_delivery_failure","partial_temporary_delivery_failure","temporary_delivery_pending"].includes(m.delivery_status) ? `<div class="alert warn">临时投递失败：不永久禁联、不自动重发。邮箱满时优先研究替代联系人；连续3个不同邮箱满后暂停自动研究。</div>` : ""}
        ${m.last_bounce_reason ? `<div class="who">最近退信：${esc(String(m.last_bounce_at || "").slice(0, 19))} · ${esc(m.last_bounce_reason)}</div>` : ""}
        ${m.needs_attention ? `<div class="pill warn">需要人工处理</div>` : ""}
        ${m.status === "sending" ? `<div class="alert warn">发送结果尚未确认。CRM 已锁定 sending，并会持续按 external_id 查询 Email MCP；确认前不会重复 SMTP。</div>` : ""}
        ${m.status === "scheduled" ? `<div class="alert ok">已创建 Email MCP 定时任务；系统会自动同步到点后的发送结果。</div>` : ""}
        ${m.status === "sent" ? `<div class="alert ok">邮件已发送，CRM 已自动记录 outbound event${m.task_id ? "并完成关联待办" : ""}。</div>` : ""}
        ${m.status === "sent_archive_failed" ? `<div class="alert bad">SMTP 已发送，但 Sent 归档失败。不要重新发送邮件；只处理归档问题。</div>` : ""}
        ${m.status === "failed" ? `<div class="alert bad">SMTP 失败。若属于读取超时，仍可能已被服务器接收；禁止未经核实直接重发。</div>` : ""}
        ${m.status === "delivery_unconfirmed" ? `<div class="alert warn">SMTP 超时后投递情况无法确认。已核查邮件服务和 Sent 文件夹并暂停重发；本记录既不算发送成功，也不证明未送达。</div>` : ""}
        ${m.status === "cancelled" ? `<div class="alert warn">原定时任务已取消，旧邮件编号不可再次发送。如需继续联系，请创建新编号邮件，重新审核并批准。</div>` : ""}
        ${m.error ? `<div class="alert ${m.status === "delivery_unconfirmed" ? "warn" : "bad"}">原始错误：${esc(m.error)}</div>` : ""}
    ${failed && m.retry_reason ? `<div class="alert ${m.retry_state === "verify_then_retry" ? "warn" : "bad"}">失败处置：${esc(m.retry_reason)}</div>` : ""}
        ${bodyHtml}
        ${files.length ? `<div class="who tags"><span>附件</span>${files.map((p) => `<span class="tag">${esc(p)}</span>`).join("")}</div>` : ""}
      </div>
    </div>`;
  }).join("");
}

async function loadCustomerEngagement(customerId) {
  const timeline = $("#customerTimelineEvents");
  if (!timeline) return;
  try {
    const state = await api("/api/employee-workspace/engagement/v1/status",
                            { cache: "no-store" });
    if (currentId !== customerId || !timeline.isConnected) return;
    if (!state.enabled || !state.schema_ready) return;
    const detail = await api("/api/employee-workspace/engagement/v1/customers/" +
      encodeURIComponent(customerId) + "?limit=30", { cache: "no-store" });
    if (currentId !== customerId || !timeline.isConnected) return;
    const rollups = Array.isArray(detail.email_rollups) ? detail.email_rollups : [];
    const signals = Array.isArray(detail.signals) ? detail.signals : [];
    // The formal outbox's crm_event_id is the only valid join to the sent
    // timeline node. Never guess from subject, recipient or time; this is a
    // read-only rendering, not a new buyer activity or CRM event mutation.
    const outboundEvents = new Set(currentTimelineEvents.filter((e) =>
      e.channel === "email" && e.direction === "out").map((e) => String(e.id)));
    const byEvent = new Map();
    for (const mail of rollups) {
      const eventId = String(mail.crm_event_id || "");
      if (!eventId || !outboundEvents.has(eventId)) continue;
      const existing = byEvent.get(eventId) || [];
      existing.push({ mail, signals: signals.filter((s) => s.email_id === mail.email_id),
                      ownerTest: state.tracking_mode === "owner_test" });
      byEvent.set(eventId, existing);
    }
    currentEngagementByEvent = byEvent;
    const filter = $("#timelineSalesFilter")?.value || "";
    timeline.innerHTML = eventsHtml(filter
      ? currentTimelineEvents.filter((e) => e.sales_owner_user_id === filter)
      : currentTimelineEvents);
  } catch (_) {
    // Optional owner-scoped signals never block customer timeline operations.
  }
}

function eventsHtml(events) {
  if (!events.length) return `<div class="contact"><div class="crow faint">暂无事件</div></div>`;
  return events.map((e) => {
    const prods = parseList(e.related_products), files = parseList(e.attachments);
    const source = String(e.source || "");
    const signedManual = source.startsWith("signed_manual_private:")
      || source.startsWith("signed_manual_public:");
    const legacyManual = source === "手工登记";
    // 源信息保留了人工声称的原渠道；仅用于展示，不能当作平台核验。
    const claimedManualChannel = signedManual ? source.split(":")[2] : "";
    const displayChannel = (signedManual && CH[claimedManualChannel])
      ? CH[claimedManualChannel] : (CH[e.channel] || e.channel);
    const actor = signedManual ? source.split(":")[1] : currentCustomer?.owner_user_id;
    const canMaintain = Boolean(currentSignedActorId && currentCustomer?.owner_user_id === currentSignedActorId
      && currentCustomer?.employee_policy?.can_edit_customer !== false);
    const speaker = (signedManual || legacyManual) ? "人工笔记（未核验收发）"
      : e.direction === "in" ? "客户来信"
      : (e.event_type === "准备" || e.channel === "other") ? "系统记录" : "我方发出";
    const salesTag = e.sales_owner_name ? `<span class="badge">负责：${esc(e.sales_owner_name)}</span>` : "";
    const actorTag = e.actor_name ? `<span class="badge">操作：${esc(e.actor_name)}</span>` : "";
    const accountTag = e.account_address
      ? `<span class="badge">${e.direction === "in" ? "本方收件账号" : "本方通道"}：${esc(e.account_address)}</span>`
      : ((e.channel === "email" && e.attribution_method === "legacy_default")
          ? `<span class="badge">历史邮箱账号未独立核实</span>` : "");
    const manual = signedManual || legacyManual;
    // 人工记录的摘要不是平台发出的逐字原文；结果与摘要须独立展示。
    // 发生时间不明时，创建时间只能标注为“登记于”，绝不能冒充发送时分。
    const recordedTime = String(e.created_at || "").slice(0, 16);
    const eventTimeHtml = e.occurred_at_bj
      ? esc(String(e.occurred_at_bj).slice(0, 19))
      : (manual ? "发生时间未提供" : "时间未知");
    const registrationHtml = manual && recordedTime
      ? `<br><span class="tz">登记于 ${esc(recordedTime)}（非发送时刻）</span>` : "";
    const manualSummary = manual && e.summary && e.summary !== e.body ? String(e.summary) : "";
    const openedEngagement = e.channel === "email" && e.direction === "out"
      ? (currentEngagementByEvent.get(String(e.id)) || []).filter(({mail}) => Number(mail.open_requests || 0) > 0)
      : [];
    const engagementIcons = openedEngagement.map(({mail}) => `
      <button type="button" class="mini" data-engagement-toggle="${esc(mail.email_id)}"
        aria-label="查看邮件 ${esc(mail.email_id)} 的打开与点击请求" aria-expanded="false"
        title="有邮件打开请求 · 点击查看互动详情"
        style="display:inline-flex;align-items:center;justify-content:center;padding:3px 6px;vertical-align:middle;color:#2563eb">
        <svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor"
          stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
          <path d="M3 10h18v10a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"/>
          <path d="m3 11 9 6 9-6"/>
          <path d="m4 8 8-6 8 6"/>
        </svg>
      </button>`).join("");
    const engagementDetails = openedEngagement.map(({mail, signals}) => `
        <div class="contact" data-engagement-detail="${esc(mail.email_id)}"
             style="display:none;margin-top:10px;padding:10px">
          <div><b>邮件互动 · ${esc(mail.email_id)}</b>
            <button type="button" class="mini" data-engagement-email="${esc(mail.email_id)}">查看邮件详情</button>
            ${mail.tracking_enabled ? "" : '<span class="faint">· 后续追踪已撤销</span>'}</div>
          ${engagementRollupHtml(mail)}
          ${engagementSignalsHtml(signals, 12)}
        </div>`).join("");
    let note = manual ? (e.outcome || "") : (e.outcome || ((e.summary && e.summary !== e.body) ? e.summary : ""));
    if (note && e.body && e.body.includes(note)) note = "";
    return `<div class="tl-item">
      <div class="tl-time">${eventTimeHtml}${registrationHtml}${e.occurred_at_local ? `<br><span class="tz">当地 ${esc(String(e.occurred_at_local).slice(0, 16))}</span>` : ""}</div>
      <div class="tl-dot ${dotClass(e)}"></div>
      <div class="tl-body">
        <div class="title">${esc(displayChannel)} · ${speaker}${e.event_type ? ` · ${esc(e.event_type)}` : ""}
          ${e.batch ? `<span class="badge">${esc(e.batch)}</span>` : ""}
          ${e.intent ? `<span class="pill ${TAX.non_effective_intents.includes(e.intent) ? "st" : "ok"}">${esc(e.intent)}</span>` : ""}
          ${signedManual || legacyManual ? `<span class="badge">人工记录 · 未核验</span>` : ""}
          ${salesTag}${actorTag}${accountTag}${engagementIcons}
          <button class="mini" data-eedit="${esc(e.id)}">${canMaintain ? "查看与维护" : "查看记录"}</button>
          ${canMaintain && (signedManual || legacyManual) && actor === currentSignedActorId
            ? `<button class="mini danger" data-edelete="${esc(e.id)}">删除笔记</button>` : ""}
          </div>
        ${e.subject ? `<div class="text">主题：${esc(e.subject)}</div>` : ""}
        ${e.channel === "email" && (e.mail_from || e.mail_to || e.mail_cc)
          ? `<div class="who">发件：${esc(e.mail_from || "未单独记录")} · 收件：${esc(e.mail_to || "未单独记录")}${e.mail_cc ? ` · 抄送：${esc(e.mail_cc)}` : ""}</div>` : ""}
        ${manual && e.body ? `<div class="who">人工转录消息正文（未经平台核验）：</div>` : ""}
        ${e.body ? msgBlock(e) : ""}
        ${manualSummary ? `<div class="who msg">人工沟通摘要（非逐字消息）：${isLongText(manualSummary)
          ? `<span class="msg-preview">${esc(previewOf(manualSummary))}</span>${detailButton(manualSummary, "人工沟通摘要 · 非渠道原文", ["本条仅为员工记录，未经 WhatsApp 平台独立核验"])}`
          : esc(manualSummary)}</div>` : ""}
        ${manual && !e.body ? `<div class="faint">未保存逐字消息正文；以上仅为人工记录，不能当作平台发送回执。</div>` : ""}
        ${note ? `<div class="who outcome">结果：${esc(note)}</div>` : ""}
        ${engagementDetails}
        ${(e.communication_notes || []).length ? `<div class="who">补充说明 · ${(e.communication_notes || []).length} 条</div>
          ${(e.communication_notes || []).slice(-2).map(n => `<div class="who">${esc(String(n.created_at || "").slice(0, 16))} · ${esc(n.body)}</div>`).join("")}` : ""}
        ${prods.length ? `<div class="who tags"><span>产品</span>${prods.map((p) => `<span class="tag">${esc(p)}</span>`).join("")}</div>` : ""}
        ${files.length ? `<div class="who tags"><span>附件</span>${files.map((p) => `<span class="tag" data-file="${esc(p)}">${esc(p)}</span>`).join("")}</div>` : ""}
        ${e.contact_name || e.contact_email ? `<div class="who">${esc(e.contact_name || "")} ${esc(e.contact_email || "")}</div>` : ""}
      </div>
    </div>`;
  }).join("");
}

function quotesHtml(quotes) {
  if (!quotes.length) return `<div class="faint">还没有报价记录</div>`;
  return `<table class="tbl"><thead><tr>
      <th>牌号</th><th>商机</th><th>价格</th><th>数量/MOQ</th><th>条款</th><th>有效期</th><th></th>
    </tr></thead><tbody>${quotes.map((q) => `<tr>
      <td>${esc(q.product_code || q.product_name || "—")}${q.packing ? `<div class="sub">${esc(q.packing)}</div>` : ""}</td>
      <td>${q.opportunity_id ? `<span class="pill st">${esc(q.opportunity_title || q.opportunity_id)}</span>` : `<span class="faint">客户级</span>`}</td>
      <td>${q.price != null ? `${esc(q.currency || "")} ${q.price}${q.unit ? "/" + esc(q.unit) : ""}` : "—"}</td>
      <td>${esc(q.qty || "—")}${q.moq ? `<div class="sub">MOQ ${esc(q.moq)}</div>` : ""}</td>
      <td>${esc(q.incoterm || "—")}${q.destination ? `<div class="sub">${esc(q.destination)}</div>` : ""}</td>
      <td>${esc(d10(q.valid_until))}</td>
      <td><button class="mini ghost" data-editquote="${q.id}">编辑</button> <button class="mini danger" data-delquote="${q.id}">删除</button></td>
    </tr>`).join("")}</tbody></table>`;
}

function changesHtml(changes) {
  if (!changes.length) return `<div class="faint">暂无变更记录</div>`;
  return `<div class="hist">${changes.slice(0, 80).map((h) => `<div class="hrow">
      <span class="t">${esc(String(h.changed_at || "").slice(5, 16))}</span>
      <span class="f">${esc(h.entity)}·${esc(h.field)}</span>
      <span><span class="o">${esc(h.old_value ?? "—")}</span> → <span class="n">${esc(h.new_value ?? "—")}</span></span>
    </div>`).join("")}</div>`;
}

// ---------------------------------------------------------------- 背调资料
// 库里 26 家已写好的 profile_md（最长 5061 字）以前在网页上完全看不到，
// 只能去翻 .md 文件。这里补一个极简渲染：只支持资料里真实用到的语法
// （标题 / 列表 / 粗体 / 行内代码 / 表格行），先 esc 再做行内替换。
function mdHtml(md) {
  const lines = esc(md).split("\n");
  const out = [];
  let inList = false;
  const inline = (s) => s.replace(/`([^`]+)`/g, "<code>$1</code>")
                          .replace(/\*\*([^*]+)\*\*/g, "<b>$1</b>");
  const closeList = () => { if (inList) { out.push("</ul>"); inList = false; } };
  for (const raw of lines) {
    const line = raw.replace(/\s+$/, "");
    let m;
    if ((m = line.match(/^(#{1,6})\s+(.*)$/))) {
      closeList();
      const h = Math.min(m[1].length + 3, 6);
      out.push(`<h${h}>${inline(m[2])}</h${h}>`);
    } else if ((m = line.match(/^\s*[-*+]\s+(.*)$/)) ||
               (m = line.match(/^\s*\d+[.)]\s+(.*)$/))) {
      if (!inList) { out.push("<ul>"); inList = true; }
      out.push(`<li>${inline(m[1])}</li>`);
    } else if (/^\s*\|/.test(line)) {
      if (/^\s*\|[\s:|-]+\|\s*$/.test(line)) continue;      // 表格分隔行丢掉
      closeList();
      const cells = line.replace(/^\s*\|/, "").replace(/\|\s*$/, "")
                        .split("|").map((x) => inline(x.trim()));
      out.push(`<div class="md-row">${cells.map((x) => `<span>${x}</span>`).join("")}</div>`);
    } else if (!line.trim()) {
      closeList();
    } else {
      closeList();
      out.push(`<p>${inline(line)}</p>`);
    }
  }
  closeList();
  return out.join("");
}

// 短的直接展开，长的默认折叠（5061 字展开会把时间线挤出屏幕）
const PROFILE_OPEN_CHARS = 700;
function archivedMergeLink(legacy) {
  const t = legacy?.archive_merge_target;
  if (!t) return "";
  if (!t.lanjing_customer_id) return `<div class="alert warn">洛可原记录已合并到 ${esc(t.name)}，但对应的澜晶关联尚未唯一确认，请人工核对。</div>`;
  return `<div class="alert warn">洛可历史归并主记录：${esc(t.name)}。<button class="mini" data-legacy-merge="${esc(t.lanjing_customer_id)}" type="button">查看主客户信息（当前 CRM）</button>。不自动合并澜晶账户、不继承联系权限。</div>`;
}

function profileHtml(c, legacy) {
  const own = String(c.profile_md || "").trim();
  const archival = String(legacy?.legacy_profile_md || "").trim();
  // The current Lanjing profile is always authoritative for Lanjing. When
  // absent, render the preserved Luoke markdown in the exact SAME profile
  // section, without copying it to the Lanjing DB or changing send eligibility.
  const fromArchive = !own && !!archival;
  const visible = own || archival;
  const long = visible.length > PROFILE_OPEN_CHARS;
  const isHistorical = /^LUOKE:CUS-[0-9]+$/.test(String(c.source_ref || ""));
  const waiting = !own && !archival && isHistorical && !legacy?.has_legacy_history;
  const meta = fromArchive ? " · 洛可原背调" : own ? " · 澜晶" : "";
  const action = own
    ? '<button class="mini" id="btnProfileEdit">编辑</button>'
    : '<button class="mini" id="btnProfileAdd">＋ 记录澜晶资料</button>';
  const restrictions = legacy?.legacy_restriction_summary;
  const warning = restrictions && (restrictions.email_hard_blocks || restrictions.company_hard_blocks || restrictions.review_holds)
    ? `<div class="alert warn">历史联系限制：禁发邮箱 ${Number(restrictions.email_hard_blocks || 0)} · 公司级限制 ${Number(restrictions.company_hard_blocks || 0)} · 需要复核 ${Number(restrictions.review_holds || 0)}。查看档案不解除澜晶联系限制。</div>`
    : "";
  const sourceNote = fromArchive
    ? '<div class="who faint">以下为洛可原始背调全文（只读），不是澜晶新背调；编辑仅作用于澜晶自己的资料。</div>'
    : "";
  const extraOriginal = own && archival
    ? `<details class="profile-historical-original">
         <summary>洛可历史背调 · ${archival.length} 字（只读）</summary>
         <div class="md">${mdHtml(archival)}</div>
       </details>`
    : "";
  const merged = legacy?.archive_merge_target ? archivedMergeLink(legacy) : "";
  return `<details class="sect profile" ${(!long || fromArchive) ? "open" : ""}>
    <summary>背调资料${meta} · ${visible ? visible.length + " 字" : waiting ? "原档加载失败" : "暂无"}
      ${action}</summary>
    ${sourceNote}
    ${waiting ? '<div class="faint">历史背调暂时无法读取，请点击上方“刷新”重试。</div>' : ""}
    ${visible ? `<div class="md">${mdHtml(visible)}</div>` : ""}
    ${warning}
    ${merged}
    ${extraOriginal}
  </details>`;
}

function openProfileForm(isNew) {
  const md = isNew ? "" : ((currentCustomer && currentCustomer.profile_md) || "");
  $("#modal").className = "modal";
  $("#modal").innerHTML = `
    <div class="modal-card">
      <h3>背调资料 · ${esc(currentCustomer ? currentCustomer.name : "")}</h3>
      <div class="hint">默认**追加**到末尾并加小标题，不会覆盖已有调研。
        要整篇重写请勾选下面的「覆盖」。</div>
      <label class="full">小标题（追加时用）<input id="p_head" value="${d10(new Date().toISOString())} 复核"></label>
      <label class="full">内容（markdown）<textarea id="p_md" rows="14" placeholder="# 主体&#10;- 国家/城市：&#10;- 业务类型：&#10;&#10;## 采购线索&#10;- ...">${esc(md)}</textarea></label>
      <div class="boxline">
        <label class="chk"><input id="p_replace" type="checkbox"> 覆盖整篇（replace）</label>
      </div>
      <div class="modal-actions">
        <button id="p_cancel" class="ghost">取消</button>
        <button id="p_save" class="primary">保存</button>
      </div>
    </div>`;
  $("#p_cancel").addEventListener("click", closeModal);
  $("#modal").addEventListener("click", (e) => { if (e.target.id === "modal") closeModal(); });
  $("#p_save").addEventListener("click", async () => {
    const replace = $("#p_replace").checked;
    const payload = {
      markdown: $("#p_md").value,
      mode: replace ? "replace" : "append",
      heading: replace ? null : ($("#p_head").value || null),
      reason: replace ? "网页重写背调资料" : "网页追加背调资料",
    };
    if (replace && !confirm("覆盖整篇背调资料？原有内容将不再保留。")) return;
    await guard(() => api(`/api/customers/${currentId}/profile`,
      { method: "PUT", headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload) }),
      replace ? "已整篇覆盖" : "已追加");
    closeModal(); selectCustomer(currentId);
  });
}

const SAMPLE_STATUS_LABELS = {
  awaiting_details: "待补样品信息",
  awaiting_shipment_confirmation: "待确认寄出",
  shipped: "已寄出",
  delivered: "已送达",
  feedback_due: "待测试反馈",
  completed: "反馈已处理",
  cancelled: "已取消",
};

function opportunitySamplesHtml(samples) {
  const items = samples || [];
  if (!items.length) return "";
  return `<div class="opportunity-samples">
    <div class="opportunity-subtitle">样品跟踪 · ${items.length}</div>
    ${items.map((s) => {
      const status = String(s.status || "");
      let action = "";
      if (["awaiting_details", "awaiting_shipment_confirmation"].includes(status)) {
        action = `<button class="mini ghost" type="button" data-sample-shipment="${esc(s.id)}">记录寄出</button>`;
      } else if (status === "shipped") {
        action = `<button class="mini ghost" type="button" data-sample-delivery="${esc(s.id)}">记录送达</button>`;
      } else if (["delivered", "feedback_due"].includes(status)) {
        action = `<button class="mini ghost" type="button" data-sample-feedback="${esc(s.id)}">反馈已处理</button>`;
      }
      const logistics = [
        s.requested_qty ? `数量 ${s.requested_qty}` : "",
        s.courier || "",
        s.tracking_no || "",
      ].filter(Boolean).map(esc).join(" · ");
      const times = [
        s.shipped_at ? `寄出 ${s.shipped_at}` : "",
        s.delivered_at ? `送达 ${s.delivered_at}` : "",
        s.feedback_due_at ? `反馈节点 ${s.feedback_due_at}` : "",
      ].filter(Boolean).map(esc).join(" · ");
      return `<div class="opportunity-sample" data-sample-id="${esc(s.id)}">
        <div class="opportunity-sample-main">
          <b>${esc(s.product_code || "样品")}</b>
          <span class="pill st">${esc(SAMPLE_STATUS_LABELS[status] || status || "—")}</span>
          <span class="faint">${esc(s.id)}</span>
        </div>
        ${logistics ? `<div class="faint opportunity-sample-meta">${logistics}</div>` : ""}
        ${times ? `<div class="faint opportunity-sample-meta">${times}</div>` : ""}
        ${action ? `<div class="opportunity-sample-actions">${action}</div>` : ""}
      </div>`;
    }).join("")}
  </div>`;
}

function findOpportunitySample(sampleId) {
  for (const o of currentOpportunities || []) {
    const hit = (o.samples || []).find((s) => s.id === sampleId);
    if (hit) return { sample: hit, opportunity: o };
  }
  return null;
}

function openSampleShipmentForm(sampleId) {
  const found = findOpportunitySample(sampleId);
  if (!found) { toast("样品记录不存在，请刷新后重试", "bad"); return; }
  const s = found.sample;
  $("#modal").className = "modal";
  $("#modal").innerHTML = `
    <div class="modal-card">
      <h3>记录样品寄出 · ${esc(s.product_code || s.id)}</h3>
      <div class="alert warn">这里只登记已经发生的真实物流事实。发送过样品邮件不等于已寄出；必须填写真实寄出时间，并至少提供快递公司或运单号之一。</div>
      <div class="grid2">
        <label>快递公司<input id="smp_courier" value="${esc(s.courier || "")}" placeholder="如 DHL / FedEx"></label>
        <label>运单号<input id="smp_tracking" value="${esc(s.tracking_no || "")}" placeholder="真实 tracking number"></label>
        <label>寄出时间<input id="smp_shipped_at" type="datetime-local"></label>
        <label>样品数量<input id="smp_qty" value="${esc(s.requested_qty || "")}" placeholder="如 500 g"></label>
      </div>
      <label class="full">寄送信息 / 依据<textarea id="smp_shipping_details" rows="3" placeholder="如客户确认的收件地址、货代信息或内部寄样记录">${esc(s.shipping_details || "")}</textarea></label>
      <div class="modal-actions"><button id="smp_cancel" class="ghost">取消</button><button id="smp_save" class="primary">确认记录寄出</button></div>
    </div>`;
  $("#smp_cancel").addEventListener("click", closeModal);
  $("#modal").addEventListener("click", (e) => { if (e.target.id === "modal") closeModal(); });
  $("#smp_save").addEventListener("click", async (ev) => {
    const courier = $("#smp_courier").value.trim();
    const trackingNo = $("#smp_tracking").value.trim();
    const shippedAt = $("#smp_shipped_at").value.trim();
    if (!shippedAt) { toast("请填写真实寄出时间", "bad"); return; }
    if (!courier && !trackingNo) { toast("快递公司或运单号至少填写一项", "bad"); return; }
    ev.currentTarget.disabled = true;
    try {
      await guard(() => post(`/api/v3/samples/${encodeURIComponent(sampleId)}/shipment`, {
        courier: courier || null,
        tracking_no: trackingNo || null,
        shipped_at: shippedAt.replace("T", " "),
        requested_qty: $("#smp_qty").value.trim() || null,
        shipping_details: $("#smp_shipping_details").value.trim() || null,
        reason: "CRM 样品跟踪人工确认寄出",
      }), "样品寄出事实已记录");
      closeModal();
      if (currentId) await selectCustomer(currentId, { keepScroll: true });
    } catch (e) { ev.currentTarget.disabled = false; }
  });
}

function openSampleDeliveryForm(sampleId) {
  const found = findOpportunitySample(sampleId);
  if (!found) { toast("样品记录不存在，请刷新后重试", "bad"); return; }
  const s = found.sample;
  $("#modal").className = "modal";
  $("#modal").innerHTML = `
    <div class="modal-card">
      <h3>记录样品送达 · ${esc(s.product_code || s.id)}</h3>
      <div class="alert warn">只有确认真实送达后才登记。系统会从送达日开始计算测试反馈节点；不会自动判断客户测试结果。</div>
      <div class="grid2">
        <label>送达时间<input id="smp_delivered_at" type="datetime-local"></label>
        <label>几天后询问测试反馈<input id="smp_feedback_days" type="number" min="1" max="90" value="7"></label>
      </div>
      <div class="faint">当前物流：${esc([s.courier, s.tracking_no].filter(Boolean).join(" · ") || "未记录")}</div>
      <div class="modal-actions"><button id="smpd_cancel" class="ghost">取消</button><button id="smpd_save" class="primary">确认记录送达</button></div>
    </div>`;
  $("#smpd_cancel").addEventListener("click", closeModal);
  $("#modal").addEventListener("click", (e) => { if (e.target.id === "modal") closeModal(); });
  $("#smpd_save").addEventListener("click", async (ev) => {
    const deliveredAt = $("#smp_delivered_at").value.trim();
    const days = Number($("#smp_feedback_days").value || 7);
    if (!deliveredAt) { toast("请填写真实送达时间", "bad"); return; }
    ev.currentTarget.disabled = true;
    try {
      await guard(() => post(`/api/v3/samples/${encodeURIComponent(sampleId)}/delivery`, {
        delivered_at: deliveredAt.replace("T", " "),
        feedback_after_days: days,
        reason: "CRM 样品跟踪人工确认送达",
      }), "样品送达已记录，测试反馈节点已更新");
      closeModal();
      if (currentId) await selectCustomer(currentId, { keepScroll: true });
    } catch (e) { ev.currentTarget.disabled = false; }
  });
}

function openSampleFeedbackForm(sampleId) {
  const found = findOpportunitySample(sampleId);
  if (!found) { toast("样品记录不存在，请刷新后重试", "bad"); return; }
  const s = found.sample;
  $("#modal").className = "modal";
  $("#modal").innerHTML = `
    <div class="modal-card">
      <h3>完成样品反馈跟踪 · ${esc(s.product_code || s.id)}</h3>
      <div class="alert warn">这里只表示“测试反馈已被处理”，不会自动把商机标成测试成功、失败、成交或失单。</div>
      <label class="full">处理备注<textarea id="smpf_note" rows="4" placeholder="记录客户实际反馈和下一步；业务阶段仍按真实结果单独判断"></textarea></label>
      <div class="modal-actions"><button id="smpf_cancel" class="ghost">取消</button><button id="smpf_save" class="primary">标记反馈已处理</button></div>
    </div>`;
  $("#smpf_cancel").addEventListener("click", closeModal);
  $("#modal").addEventListener("click", (e) => { if (e.target.id === "modal") closeModal(); });
  $("#smpf_save").addEventListener("click", async (ev) => {
    ev.currentTarget.disabled = true;
    try {
      await guard(() => post(`/api/v3/samples/${encodeURIComponent(sampleId)}/feedback-complete`, {
        note: $("#smpf_note").value.trim() || null,
        reason: "CRM 样品反馈人工处理完成",
      }), "样品反馈已标记处理完成");
      closeModal();
      if (currentId) await selectCustomer(currentId, { keepScroll: true });
    } catch (e) { ev.currentTarget.disabled = false; }
  });
}

function opportunityCardsHtml(data) {
  if (data?.unavailable) {
    return `<div class="opportunity-empty muted">商机模块暂不可用；不影响当前客户、待办和发送流程。</div>`;
  }
  const items = data?.items || [];
  if (!items.length) {
    return `<div class="opportunity-empty">暂无独立商机。普通首轮开发仍由现有客户待办 / Auto Worker 推进；只有明确产品、应用或项目需求时才建立商机。</div>`;
  }
  return `<div class="opportunity-grid">${items.map((o) => {
    const nba = o.next_best_action || {};
    const source = o.source_candidate || null;
    const products = o.product_codes || [];
    const tasks = o.open_tasks || [];
    const samples = o.samples || [];
    const stageClass = o.is_closed ? "closed" : (nba.blocked ? "blocked" : "active");
    return `<article class="opportunity-card ${stageClass}" data-opportunity-id="${esc(o.id)}">
      <div class="opportunity-card-head">
        <div>
          <div class="opportunity-title">${esc(o.title || o.id)}</div>
          <div class="opportunity-meta">
            <span class="pill st">${esc(o.stage_label || o.stage || "—")}</span>
            <span class="pill">${esc(o.priority || "normal")}</span>
            <span class="faint">${esc(o.id)}</span>
            <button class="mini ghost" type="button" data-edit-opportunity="${esc(o.id)}">编辑</button>
            <button class="mini ghost" type="button" data-stage-opportunity="${esc(o.id)}">阶段</button>
          </div>
        </div>
        ${o.next_action_at ? `<div class="opportunity-due"><span class="faint">计划</span><b>${esc(o.next_action_at)}</b></div>` : ""}
      </div>
      <div class="opportunity-facts">
        <div><span>产品</span><b>${products.length ? products.map(esc).join(" / ") : "—"}</b></div>
        <div><span>应用</span><b>${esc(o.application || "—")}</b></div>
        ${o.demand_summary ? `<div class="wide"><span>需求</span><b>${esc(o.demand_summary)}</b></div>` : ""}
        ${o.commercial_context ? `<div class="wide"><span>商务上下文</span><b>${esc(o.commercial_context)}</b></div>` : ""}
      </div>
      <div class="opportunity-next ${nba.blocked ? "blocked" : ""}">
        <span>${nba.blocked ? "阻塞" : "下一步"}</span>
        <b>${esc(nba.label || o.next_action || "等待判断")}</b>
        ${nba.reason ? `<div class="faint">${esc(nba.reason)}</div>` : ""}
      </div>
      ${source ? `<div class="opportunity-source"><span class="faint">V2 来源</span><b>${esc(source.company_name || source.id)}</b><span class="faint">${esc(source.id)}${source.total_score != null ? ` · ${esc(source.total_score)} 分` : ""}${source.review_tier ? ` · ${esc(source.review_tier)}` : ""}${source.domain ? ` · ${esc(source.domain)}` : ""}</span></div>` : ""}
      ${opportunitySamplesHtml(samples)}
      <div class="opportunity-tasks">
        <div class="opportunity-subtitle">关联开放待办 · ${tasks.length}</div>
        ${tasks.length ? tasks.map((t) => `<div class="opportunity-task"><span class="pill ${esc(t.priority || "")}">${esc(t.priority || "—")}</span><span>${esc(t.action || t.id)}</span><span class="faint">${esc(t.due_date || "未定时间")}</span></div>`).join("") : `<div class="faint">当前没有精确关联到此商机的开放待办。</div>`}
      </div>
    </article>`;
  }).join("")}</div>`;
}

function openOpportunityCreateForm(customerId) {
  if (!customerId) return;
  $("#modal").className = "modal";
  $("#modal").innerHTML = `
    <div class="modal-card">
      <h3>新建商机 · ${esc(currentCustomer ? currentCustomer.name : customerId)}</h3>
      <div class="alert warn">商机只用于明确的产品、应用或客户项目，不代表“这个客户已经进入 CRM”。普通首轮开发继续由现有客户待办 / Auto Worker 推进；创建商机不会自动生成待办、批准或发送任何消息。</div>
      <label class="full">商机标题（可选）<input id="opp_title" placeholder="如 AO-1010 cable compound project"></label>
      <div class="grid2">
        <label>产品牌号<input id="opp_products" placeholder="多个牌号可用逗号分隔，如 AO-1010, AO-168"></label>
        <label>应用 / 项目<input id="opp_application" placeholder="如 Cable compound / PP masterbatch"></label>
        <label>优先级<select id="opp_priority"><option value="normal">普通</option><option value="high">高</option><option value="low">低</option></select></label>
        <label>下一动作时间（可选）<input id="opp_next_at" type="datetime-local"></label>
      </div>
      <div id="opp_product_check"></div>
      <label class="full">需求摘要<textarea id="opp_demand" rows="3" placeholder="客户明确要什么、规格/数量/项目背景等"></textarea></label>
      <label class="full">下一动作（可选）<input id="opp_next_action" placeholder="如确认目标牌号和预计年用量"></label>
      <div class="hint">至少填写“产品牌号 / 应用项目 / 需求摘要”中的一项，避免把普通客户跟进误建成商机。</div>
      <div class="modal-actions">
        <button id="opp_cancel" class="ghost">取消</button>
        <button id="opp_save" class="primary">创建商机</button>
      </div>
    </div>`;
  $("#opp_cancel").addEventListener("click", closeModal);
  $("#modal").addEventListener("click", (e) => { if (e.target.id === "modal") closeModal(); });
  bindProductCheck("#opp_products", "#opp_product_check");
  $("#opp_save").addEventListener("click", async (ev) => {
    const btn = ev.currentTarget;
    const productCodes = $("#opp_products").value.split(/[,;、\s]+/).map((x) => x.trim()).filter(Boolean)
      .filter((x, i, arr) => arr.indexOf(x) === i);
    const application = $("#opp_application").value.trim();
    const demandSummary = $("#opp_demand").value.trim();
    if (!productCodes.length && !application && !demandSummary) {
      toast("请至少填写产品牌号、应用项目或需求摘要中的一项", "bad");
      return;
    }
    const nextAtRaw = $("#opp_next_at").value.trim();
    const payload = {
      title: $("#opp_title").value.trim() || null,
      product_codes: productCodes,
      application: application || null,
      demand_summary: demandSummary || null,
      priority: $("#opp_priority").value || "normal",
      next_action: $("#opp_next_action").value.trim() || null,
      next_action_at: nextAtRaw ? nextAtRaw.replace("T", " ") : null,
    };
    btn.disabled = true;
    try {
      await guard(() => post(`/api/v3/customers/${encodeURIComponent(customerId)}/opportunities`, payload), "商机已创建");
      closeModal();
      if (currentId === customerId) await selectCustomer(customerId, { keepScroll: true });
    } catch (e) {
      btn.disabled = false;
    }
  });
}

async function openOpportunityEditForm(opportunityId) {
  if (!opportunityId) return;
  let o;
  try {
    o = await api(`/api/v3/opportunities/${encodeURIComponent(opportunityId)}?card=true`);
  } catch (e) {
    toast("商机加载失败：" + e.message, "bad");
    return;
  }
  const productValue = (o.product_codes || []).join(", ");
  const nextAtValue = String(o.next_action_at || "").replace(" ", "T").slice(0, 16);
  $("#modal").className = "modal";
  $("#modal").innerHTML = `
    <div class="modal-card">
      <h3>编辑商机 · ${esc(o.title || o.id)}</h3>
      <div class="alert warn">这里只修改商机资料，不修改业务阶段，不创建/修改待办，也不会触发任何发送。阶段推进与成交/失单将在独立步骤处理。</div>
      <label class="full">商机标题<input id="oppe_title" value="${esc(o.title || "")}" placeholder="如 AO-1010 cable compound project"></label>
      <div class="grid2">
        <label>产品牌号<input id="oppe_products" value="${esc(productValue)}" placeholder="多个牌号用逗号分隔"></label>
        <label>应用 / 项目<input id="oppe_application" value="${esc(o.application || "")}"></label>
        <label>优先级<select id="oppe_priority"><option value="normal"${o.priority === "normal" ? " selected" : ""}>普通</option><option value="high"${o.priority === "high" ? " selected" : ""}>高</option><option value="low"${o.priority === "low" ? " selected" : ""}>低</option></select></label>
        <label>下一动作时间（可选）<input id="oppe_next_at" type="datetime-local" value="${esc(nextAtValue)}"></label>
      </div>
      <div id="oppe_product_check"></div>
      <label class="full">需求摘要<textarea id="oppe_demand" rows="3">${esc(o.demand_summary || "")}</textarea></label>
      <label class="full">商务上下文<textarea id="oppe_commercial" rows="3" placeholder="价格、样品、规格、采购周期等已确认的商务背景">${esc(o.commercial_context || "")}</textarea></label>
      <label class="full">下一动作（可选）<input id="oppe_next_action" value="${esc(o.next_action || "")}"></label>
      <div class="modal-actions">
        <button id="oppe_cancel" class="ghost">取消</button>
        <button id="oppe_save" class="primary">保存修改</button>
      </div>
    </div>`;
  $("#oppe_cancel").addEventListener("click", closeModal);
  $("#modal").addEventListener("click", (e) => { if (e.target.id === "modal") closeModal(); });
  bindProductCheck("#oppe_products", "#oppe_product_check");
  $("#oppe_save").addEventListener("click", async (ev) => {
    const btn = ev.currentTarget;
    const productCodes = $("#oppe_products").value.split(/[,;、\s]+/).map((x) => x.trim()).filter(Boolean)
      .filter((x, i, arr) => arr.indexOf(x) === i);
    const nextAtRaw = $("#oppe_next_at").value.trim();
    const payload = {
      title: $("#oppe_title").value.trim() || null,
      product_codes: productCodes,
      application: $("#oppe_application").value.trim() || null,
      demand_summary: $("#oppe_demand").value.trim() || null,
      commercial_context: $("#oppe_commercial").value.trim() || null,
      priority: $("#oppe_priority").value || "normal",
      next_action: $("#oppe_next_action").value.trim() || null,
      next_action_at: nextAtRaw ? nextAtRaw.replace("T", " ") : null,
      reason: "客户详情编辑商机资料",
    };
    btn.disabled = true;
    try {
      await guard(() => patch(`/api/v3/opportunities/${encodeURIComponent(opportunityId)}`, payload), "商机资料已更新");
      closeModal();
      if (currentId === o.customer_id) await selectCustomer(o.customer_id, { keepScroll: true });
    } catch (e) {
      btn.disabled = false;
    }
  });
}

async function openOpportunityStageForm(opportunityId) {
  if (!opportunityId) return;
  let o, meta;
  try {
    [o, meta] = await Promise.all([
      api(`/api/v3/opportunities/${encodeURIComponent(opportunityId)}?card=true`),
      api("/api/v3/opportunity-stages"),
    ]);
  } catch (e) {
    toast("商机阶段加载失败：" + e.message, "bad");
    return;
  }
  const stages = meta.stages || [];
  const stageOptions = stages.map((s) => `<option value="${esc(s.value)}"${s.value === o.stage ? " selected" : ""}>${esc(s.label)} (${esc(s.value)})</option>`).join("");
  $("#modal").className = "modal";
  $("#modal").innerHTML = `
    <div class="modal-card">
      <h3>更新商机阶段 · ${esc(o.title || o.id)}</h3>
      <div class="alert warn">阶段是人工业务判断。这里只更新当前商机，不修改客户主状态，不会自动创建/完成待办，也不会批准或发送任何消息。</div>
      <div class="grid2">
        <label>当前阶段<input value="${esc(o.stage_label || o.stage || "—")}" readonly></label>
        <label>目标阶段<select id="opps_stage">${stageOptions}</select></label>
      </div>
      <label class="full" id="opps_reason_wrap">关闭原因 / 备注<textarea id="opps_reason" rows="3" placeholder="失单必须填写；成交可选填写订单/项目备注">${esc(o.closed_reason || "")}</textarea></label>
      <div id="opps_hint" class="hint"></div>
      <div class="modal-actions">
        <button id="opps_cancel" class="ghost">取消</button>
        <button id="opps_save" class="primary">确认更新阶段</button>
      </div>
    </div>`;
  const refreshHint = () => {
    const target = $("#opps_stage").value;
    const wrap = $("#opps_reason_wrap");
    const hint = $("#opps_hint");
    wrap.hidden = !["won", "lost"].includes(target);
    if (target === "lost") hint.textContent = "失单必须填写本次关闭原因；旧失单原因不会被复用。";
    else if (target === "won") hint.textContent = "成交会关闭该商机；关闭不会自动完成现有待办。";
    else if (o.is_closed) hint.textContent = "这是重新打开已关闭商机的人工操作；重新打开会清除原 closed_at / closed_reason。";
    else hint.textContent = "阶段更新不会触发 Worker、审批或发送。";
  };
  $("#opps_stage").addEventListener("change", refreshHint);
  refreshHint();
  $("#opps_cancel").addEventListener("click", closeModal);
  $("#modal").addEventListener("click", (e) => { if (e.target.id === "modal") closeModal(); });
  $("#opps_save").addEventListener("click", async (ev) => {
    const btn = ev.currentTarget;
    const target = $("#opps_stage").value;
    const closeReason = $("#opps_reason").value.trim();
    if (target === o.stage) {
      toast("目标阶段与当前阶段相同", "bad");
      return;
    }
    if (target === "lost" && !closeReason) {
      toast("标记失单必须填写关闭原因", "bad");
      return;
    }
    if (target === "won" && !confirm("确认将该商机标记为已成交？这只关闭商机，不会自动完成待办或修改客户主状态。")) return;
    if (target === "lost" && !confirm("确认将该商机标记为已失单？")) return;
    if (o.is_closed && !["won", "lost"].includes(target) && !confirm("确认重新打开这个已关闭商机？原关闭时间和关闭原因会被清除。")) return;
    const payload = {
      stage: target,
      reason: `客户详情人工更新商机阶段：${o.stage} -> ${target}`,
    };
    if (["won", "lost"].includes(target)) payload.closed_reason = closeReason || null;
    btn.disabled = true;
    try {
      await guard(() => patch(`/api/v3/opportunities/${encodeURIComponent(opportunityId)}`, payload), "商机阶段已更新");
      closeModal();
      if (currentId === o.customer_id) await selectCustomer(o.customer_id, { keepScroll: true });
    } catch (e) {
      btn.disabled = false;
    }
  });
}

function customerP1HistoryHtml(items) {
  if (!items || !items.length) return '';
  return `<details class="sect"><summary>P1 高风险异常历史 · ${items.length} 条</summary><div class="timeline">${items.map(x => {
    const c = x.chain || {};
    const done = x.status === 'done';
    return `<div class="notification-card ${c.phase === 'retry_failed' ? 'error' : 'warning'}"><div class="notification-top"><div><b>${esc(c.phase_label || p1ChainLabel(c.phase))}</b><div class="faint">${esc(x.id)} · ${esc(c.issue_key || '')} · ${esc(x.created_at || '')}</div></div><span class="pill ${done ? 'ok' : 'bad'}">${esc(x.status || '')}</span></div><div class="notification-body">${esc(x.action || '')}</div>${c.risk_code ? `<div class="faint"><b>风险类型：</b>${esc(p1RiskLabel(c.risk_code))}${c.risk_reason ? ` · ${esc(c.risk_reason)}` : ''}</div>` : ''}${c.provenance ? `<div class="faint">安全重排来源：${esc(c.provenance.verification_id || '')} · ${esc(c.provenance.linked_at || '')}</div>` : ''}${c.final_result ? `<div class="faint">最终结果：${esc(c.final_result.status || '')}${c.final_result.event_id ? ` · ${esc(c.final_result.event_id)}` : ''} · ${esc(c.final_result.changed_at || '')}</div>` : ''}<div class="notification-actions"><button class="mini" data-customer-p1="${esc(x.id)}">查看完整 P1 链</button></div></div>`;
  }).join('')}</div></details>`;
}

async function openCustomerFromAnywhere(id, opportunityId = null) {
  if (!id) return;
  setView("customers");
  await ensureCustomerListLoaded();
  await selectCustomer(id, { opportunityId });
  document.body.classList.add("show-detail");
}

function focusOpportunityTarget(opportunityId, { smooth = true } = {}) {
  if (!opportunityId) return false;
  const target = $$("#opportunityCardsBox [data-opportunity-id]").find((el) => el.dataset.opportunityId === opportunityId);
  if (!target) return false;
  $$("#opportunityCardsBox .opportunity-card.focused").forEach((el) => el.classList.remove("focused"));
  target.classList.add("focused");
  target.scrollIntoView({ behavior: smooth ? "smooth" : "auto", block: "center" });
  setTimeout(() => target.classList.remove("focused"), 1800);
  return true;
}

function markActiveCustomerInList(id) {
  $$("#list .item").forEach((el) => el.classList.toggle("active", el.dataset.id === id));
}

function policyShadowHtml(s) {
  if (!s || !s.projection) return "";
  const p=s.projection, v=p.projected||{}, cur=p.current||{}, a=s.migration_audit;
  const review=a?.needs_human_review ? '<span class="pill warn">需人工复核</span>' : "";
  return '<details class="policy-shadow-card"><summary><span><b>Policy V2 Shadow</b> <span class="pill">只读 · 不参与执行</span></span>'
    + '<span class="faint">'+esc(v.relationship_state||"—")+' / '+esc(v.execution_state||"—")+'</span></summary>'
    + '<div class="policy-shadow-note">观察模式：这里的判断不会修改客户状态、待办、跟进节奏或发送计划。</div>'
    + '<div class="policy-shadow-grid"><div><span>Current State</span><b>'+esc(cur.classified_state||"—")+'</b><small>'+esc(cur.classified_reason||"")+'</small></div>'
    + '<div><span>V2 Relationship</span><b>'+esc(v.relationship_state||"—")+'</b><small>'+esc(p.reason?.relationship||"")+'</small></div>'
    + '<div><span>Execution</span><b>'+esc(v.execution_state||"—")+'</b><small>'+esc(p.reason?.execution||"")+'</small></div>'
    + '<div><span>Opportunity</span><b>'+esc(v.opportunity_stage||"—")+'</b></div><div><span>Account Tier</span><b>'+esc(v.account_tier||"—")+'</b><small>'+esc(p.reason?.account_tier||"")+'</small></div>'
    + '<div><span>Disposition</span><b>'+esc(a?.suggested_disposition||"—")+'</b><small>confidence: '+esc(a?.confidence||"—")+' '+review+'</small></div></div>'
    + (a ? '<div class="policy-shadow-evidence"><b>判断依据</b> · '+esc(a.evidence_level||"—")+' · '+esc(a.reason||"—")+'</div>' : '<div class="policy-shadow-evidence faint">该客户不在 P2-03 历史迁移审计范围，Disposition 暂不推断。</div>')+'</details>';
}

function legacyCustomerKnowledgeHtml(legacy, c) {
  const link = luokeArchiveLink(c, legacy);
  if (!legacy || !legacy.has_legacy_history) return link ? '<div class="policy-shadow-note">洛可历史档案需要通过登录后的 HTTPS CRM 查看。' + link + '</div>' : "";
  const productCodes = (legacy.legacy_interests || []).slice(0, 10).map(esc).join("、") || "暂无明确产品兴趣";
  const restrictions = legacy.restrictions || [];
  const hard = restrictions.filter(r => r.severity === "hard_block");
  const holds = restrictions.filter(r => r.severity === "manual_review_hold");
  const replies = (legacy.evidence || []).filter(e =>
    e.evidence_kind === "customer_reply" || e.direction === "in"
  ).slice(0, 4);
  const warning = hard.length ? "历史存在禁发记录，澜晶不得绕过限制联系。" :
    (holds.length ? "洛可历史存在需要人工复核的联系限制。" :
     "无历史明确禁发记录，但澜晶仍须重新核实联系人。");
  let result = '<details class="policy-shadow-card legacy-customer-knowledge" open>' +
    '<summary><span><b>洛可历史客户知识（澜晶开发参考）</b> ' +
    '<span class="pill">历史只读 · 不代表澜晶开发进度</span></span></summary>' +
    '<div class="policy-shadow-note">洛可历史状态：' +
      esc(legacy.legacy_status_reference_only || "未知") +
      '；旧最近联系：' + esc(legacy.legacy_last_touch_reference_only || "无记录") +
      '；澜晶与洛可为不同业务主体，历史互动不能作为澜晶真实发送或联系许可。</div>' +
    '<div class="policy-shadow-note">' + link + '</div>' + archivedMergeLink(legacy) +
    '<div class="policy-shadow-grid"><div><span>客户历史产品兴趣</span><b>' +
      productCodes + '</b><small>仅作选品和文案依据，不证明澜晶有供货承诺。</small></div>' +
    '<div><span>澜晶商业进度</span><b>以当前 CRM 记录为准</b>' +
    '<small>旧邮件、报价、样品和客户回复绝不计入新公司进度。</small></div></div>' +
    '<div class="policy-shadow-evidence"><b>联系限制</b>：' + esc(warning) +
      '<div class="faint">历史邮箱级禁发：' + Number(legacy.legacy_restriction_summary?.email_hard_blocks || 0) +
      ' · 历史企业级禁联：' + Number(legacy.legacy_restriction_summary?.company_hard_blocks || 0) +
      ' · 待人工复核：' + Number(legacy.legacy_restriction_summary?.review_holds || 0) +
      '</div></div>';
  if (replies.length) {
    result += '<div class="policy-shadow-evidence"><b>真实历史客户沟通（最近四条）</b>';
    for (const e of replies) {
      result += '<p><span class="faint">' + esc(e.observed_at || "未知日期") +
        ' · ' + esc(e.channel || "历史渠道") + ' · ' + esc(e.legacy_record_id || "") +
        '</span><br>' + esc(String(e.summary || "").slice(0, 500)) + '</p>';
    }
    result += '</div>';
  }
  return result + '</details>';
}

function lanjingInitialOutreachHtml(state) {
  if (!state || state.company_id !== "LANJING") return "";
  const contacts = state.contacts || [];
  const ready = contacts.filter(c => c.ready);
  const products = (state.matched_products || []).map(p => esc(p.code)).join("、") || "暂无匹配";
  const suggestions = (state.historical_contact_suggestions || []).filter(s =>
    !contacts.some(c => String(c.email || "").toLowerCase() === s.email.toLowerCase()));
  return `<section class="policy-shadow-card" id="lanjingInitialOutreach">
    <div class="section-title">澜晶 AI 首次开发</div>
    <div class="policy-shadow-note">结合历史偏好与澜晶 ${Number(state.catalog_count || 0)} 个产品准备新供应商介绍。生成后进入「待审批」，由你审核正文及发送时间。</div>
    <div class="policy-shadow-evidence">候选产品：${products}<br>推荐时间：${esc(state.timing?.email_local || "待补时区")} ${esc(state.timing?.tz || "")}；北京时间 ${esc(state.timing?.email_bj || "—")}</div>
    ${state.blockers?.length ? `<div class="alert warn">${state.blockers.map(esc).join("<br>")}</div>` : ""}
    ${suggestions.length ? `<details><summary>历史联系人建议 · ${suggestions.length}</summary><div class="contacts">${suggestions.map(s => {
      const i = (state.historical_contact_suggestions || []).indexOf(s);
      return `<div class="contact"><div>${esc(s.name || "历史联系人")} · ${esc(s.role || "职责待核实")}</div><div>${esc(s.email)}</div><button class="mini" data-first-stage="${i}">加入待核验联系人</button></div>`;
    }).join("")}</div><p class="faint">加入后请在下方联系人模块核验邮箱，并检查当前任职与职责。</p></details>` : ""}
    <div class="row-flex"><select id="firstOutreachContact" aria-label="首封邮件联系人">${ready.length ? ready.map(c => `<option value="${esc(c.id)}">${esc(c.name || "联系人")} · ${esc(c.email)}</option>`).join("") : '<option value="">暂无已核验联系人</option>'}</select>
    <button class="mini primary" id="btnGenerateInitialOutreach" ${state.ready ? "" : "disabled"}>生成首封待审批邮件</button></div>
    ${state.existing_draft ? `<div class="faint">已有邮件 ${esc(state.existing_draft.id)}，请在下方邮件草稿或「待审批」查看。</div>` : ""}
  </section>`;
}

function retainedGrowthHtml(p) {
  if (!p || p.error) return "";
  const products = p.product_footprint || [];
  const coverage = p.contact_coverage || {};
  const roles = coverage.roles || [];
  const matches = p.cross_sell_review_candidates || [];
  const suggestions = p.internal_action_candidates || [];
  const kindLabels = {
    quote_sent: "报价已确认发送", quote_recorded: "报价已登记",
    customer_requested: "客户明确提及", customer_mentioned: "客户消息提及",
    opportunity_scope: "商机产品范围", sample_requested: "样品需求登记",
    sample_shipped: "样品已寄出", sample_delivered: "样品已送达"
  };
  const note = p.restricted ? "已暂停或排除，禁止增长触达"
    : p.growth_actions_deferred_reason === "active_commercial_opportunity"
      ? "当前商机优先，暂不生成交叉销售任务"
      : "以下仅为内部判断，不会自动建立外发邮件";
  const productList = products.length
    ? products.map(x => `<span class="tag" title="${esc((x.evidence || []).map(e => e.description).join("；"))}">${esc(x.code)} · ${esc(kindLabels[x.strongest_kind] || x.strongest_kind)}</span>`).join("")
    : '<span class="faint">尚无结构化产品证据，不推断客户采购的牌号</span>';
  const roleList = roles.map(x => `<span class="tag">${esc(x.label)}：${x.known_contacts ? `已知 ${x.known_contacts} / 可用 ${x.usable_contacts}` : "待核实"}</span>`).join("");
  return `<details class="sect existing-growth">
    <summary>存量客户增长 · 已知产品 ${products.length} · 角色待核 ${(coverage.missing_roles || []).length}</summary>
    <div class="who">证据口径：询价/报价/索样/送达，不等于订单或复购。<span class="faint">${esc(note)}</span></div>
    <div class="who" style="margin-top:8px"><b>客户产品覆盖</b></div>
    <div class="who tags">${productList}</div>
    <div class="who" style="margin-top:8px"><b>联系人决策链</b> · 角色未知 ${Number(coverage.role_unknown || 0)}</div>
    <div class="who tags">${roleList}</div>
    ${matches.length ? `<div class="who" style="margin-top:8px"><b>需要技术论证的关联产品</b>（不能直接推荐给客户）</div>
      <div class="who tags">${matches.map(x => `<span class="tag">${esc(x.code)} · 来自 ${esc(x.source_product)} 复配说明</span>`).join("")}</div>` : ""}
    ${suggestions.length ? `<div class="who" style="margin-top:8px"><b>内部核查建议</b>：${suggestions.map(x => esc(x.label)).join("；")}</div>` : ""}
  </details>`;
}

function intakeProgressHtml(progress) {
  if (!progress || !progress.available) return "";
  const done = Number(progress.completed || 0);
  const total = Number(progress.total || 5);
  const pct = Math.min(100, Math.max(0, Number(progress.progress_percent || 0)));
  const stages = Array.isArray(progress.stages) ? progress.stages : [];
  const missing = Array.isArray(progress.missing) ? progress.missing : [];
  const worker = progress.job_status === "done"
    ? "官网首轮研究已完成"
    : progress.job_status === "running" ? "AI Worker 正在研究"
    : progress.job_status === "retry" ? "AI Worker 待重试"
    : progress.job_status === "needs_human" ? "官网研究受阻"
    : "等待 AI Worker";
  const stepHtml = stages.map((s, i) => `<div style="display:flex;align-items:start;gap:10px;padding:8px 0;border-bottom:1px solid var(--line,#e5e7eb)">
    <span style="flex:0 0 auto;min-width:25px;font-weight:700;color:${s.done?"#228560":"#8d96a2"}">${s.done?"✓":(i+1)}</span>
    <div style="min-width:0"><b>${esc(s.label)}</b>
      <span class="faint"> · ${s.done?"已完成":s.first_touch_required?"待核验":"可在首封联系后完善 · 非首封门禁"}</span>
      <div class="faint">${esc(s.detail||"")}</div>
      ${!s.done?`<div class="faint">下一步：${esc(s.next||"")}</div>`:""}
    </div>
  </div>`).join("");
  return `<section class="card intake-progress" style="margin:12px 0;padding:16px" aria-label="新客户背调与准入进度">
    <div style="padding:0 0 12px"><b>主动筛选后建档 · 快速首封核验</b>
      <div class="faint">${esc(progress.curation_label||"主动提报客户")}。无需等深入背调 100%；只补官网类别、官方邮箱、硬禁联和邮件审批。来源说明不是采购意向的核验证据。</div>
      ${progress.intake_official_page_hint_present?
        `<div class="faint">已附带官网联系页面，Worker 优先核查；未核实前不自动采信邮箱。</div>`:""}
    </div>
    <div style="display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap">
      <div><b>客户背调进度 · 深入研究</b><div class="faint">${esc(progress.headline||"")}</div></div>
      <div style="font-size:19px;font-weight:700">${done}/${total} · ${pct}%</div>
    </div>
    <div role="progressbar" aria-label="背调核验检查项完成比例" aria-valuemin="0" aria-valuemax="100" aria-valuenow="${pct}"
      style="height:9px;overflow:hidden;border-radius:12px;background:var(--border,#e3e8eb);margin:12px 0 8px">
      <div style="height:100%;width:${pct}%;background:#2475c2;border-radius:12px"></div>
    </div>
    <div class="faint">工作状态：${esc(worker)}${progress.last_worker_at?" · 最近更新 "+esc(progress.last_worker_at):""}
      ${progress.next_retry_at?" · 下次重试 "+esc(progress.next_retry_at):""}</div>
    <div style="margin:10px 0;padding:9px 11px;border-radius:8px;background:var(--surface-muted,#f3f7fb)">
      <b>试探性首封：</b>${progress.trial_manual_draft_allowed?"已人工核准，Worker 正在准备待审核草稿":
        progress.trial_ready_for_review?"已生成待审批草稿":
        progress.state==="official_403_recovery_queued"?"正在核实官方站点地图及可访问的公开子页面":
        progress.state==="trial_policy_recovery_pending"?"正在排队使用新版 AI 文案策略重试":
        progress.trial_stage==="needs_human"?"文案或安全门禁需处理":
        progress.trial_first_touch_research_checks_passed?"基础条件已满足（官网类别 + 官方邮箱/MX），正在通过文案安全审核":
        "等待官网类别及官方邮箱/MX 核验"}
      <div class="faint">具体型号、既有采购需求和具名采购负责人都不是首封的必备条件；深入研究可在建立联系后继续进行。</div>
    </div>
    <div style="margin:8px 0"><b>下一步由谁推进：</b>${esc(progress.next_action_owner||"待安排")}</div>
    ${progress.trial_stage==="needs_human" && progress.trial_blocker_detail?
      `<div class="faint" style="padding:6px 0"><b>当前实际阻塞：</b>${esc(progress.trial_blocker_detail)}</div>`:""}
    ${progress.provider_receipt_recovery?.available ?
      `<div style="padding:9px 11px;border:1px solid var(--border);border-radius:8px">
        <b>Provider 中断回执</b> · ${esc(progress.provider_receipt_recovery.receipt_id||"")}
        <div class="faint">状态 ${progress.provider_receipt_recovery.can_confirm ? "已中断、无确认结果" : esc(progress.provider_receipt_recovery.status||"未知")}；已约 ${esc(progress.provider_receipt_recovery.age_minutes??"?")} 分钟。</div>
        <div class="faint">CRM Worker 自动恢复已确认的结果；无结果时按每日预算最多补试一次，不需要逐客户人工确认。邮件仍需人工审批。</div>
      </div>` : ""}
    ${progress.trial_decision_due_at?`<div class="faint">首轮决策截止：${esc(progress.trial_decision_due_at)}（建档后 30 分钟内转待审批或列明阻塞，不承诺发件时间）</div>`:""}
    <div style="margin-top:10px">${stepHtml}</div>
    <div class="alert warn" style="margin-top:12px">
      <b>${progress.trial_ready_for_review?"首封草稿已准备好，等待你审核。":"当前尚不可直接发送。"}</b> ${esc(progress.outreach_permission||"仍处于禁发核验")}
      <div>${progress.trial_ready_for_review?"请到「待审批」核对收件人、内容和发送时间，再决定是否批准；系统不会自动发送。":"首封不强制具名采购负责人、具体采购牌号或既有需求。必须先核实官网企业身份、官方邮箱 MX 和真正的硬禁联限制；条件满足后系统准备待审批草稿。"}</div>
      ${progress.trial_outbox_id?`<div>待审核草稿：${esc(progress.trial_outbox_id)}</div>`:""}
      ${progress.trial_stage==="needs_human" &&
        progress.trial_first_touch_research_checks_passed &&
        progress.technical_hold?
        `<div style="margin-top:9px"><button type="button" class="mini" id="btnIntakeManualRelease">由负责人核验准入，开放人工首封草稿</button><div class="faint">仅解除新接入的技术暂挂；再次核对禁联和邮箱，不会创建或发送任何邮件。</div></div>`:""}
    </div>
    ${missing.length?`<div class="faint"><b>后续深入研究： </b>${missing.map(x=>esc(x.label)).join("、")}</div>`:""}
    <div class="faint">完成时间：${esc(progress.eta||"暂无可保证的时间")}</div>
    <div class="faint" style="margin-top:6px">百分比是研究检查项覆盖率，不是采购概率、客户优先级或发送许可；官网初筛结束不等于商业背调完成。</div>
  </section>`;
}

async function selectCustomer(id, opts = {}) {
  currentId = id;
  const opportunityId = opts.opportunityId || null;
  if (opts.history !== false && !routeRestoring) updateRoute("customers", { customer: id, opportunity: opportunityId });
  // 手动刷新时保留滚动位置（避免刚看完的段落被弹回顶部）；切换客户则回到顶部
  const keepScroll = opts && opts.keepScroll ? $("#detail").scrollTop : 0;
  markActiveCustomerInList(id);
  const [t, det, qs, ems, p1h, oppCards, policyShadow, legacyKnowledge, initialOutreach, retainedGrowth, intakeProgress] = await Promise.all([
    api(`/api/customers/${id}/timeline`),
    api(`/api/customers/${id}`),
    api(`/api/quotes?customer=${id}`).catch(() => ({ items: [] })),
    api(`/api/customers/${id}/email-outbox?active_only=1`).catch(() => ({ items: [] })),
    api(`/api/customers/${id}/p1-history`).catch(() => ({ items: [] })),
    api(`/api/v3/customers/${id}/opportunity-cards`).catch((e) => ({
      items: [], total: 0, unavailable: true, error: e?.message || String(e),
    })),
    api(`/api/customers/${id}/policy-v2-shadow`).catch(() => null),
    api(`/api/lanjing/accounts/${id}/historical-context`).catch(() => null),
    api(`/api/customers/${id}/initial-outreach-readiness`).catch(() => null),
    api(`/api/v3/customers/${id}/growth`).catch(() => null),
    api(`/api/intake/customers/${id}/progress`).catch(() => null),
  ]);
  const c = det.customer; currentCustomer = c;
  const researchContacts = Array.isArray(det.prospect_research_contacts)
    ? det.prospect_research_contacts : [];
  const linkedSources = Array.isArray(det.linked_source_customers)
    ? det.linked_source_customers : [];
  currentTimelineEvents = t.events || [];
  currentEngagementByEvent = new Map();
  currentContacts = det.contacts || []; currentChanges = [];
  currentTasks = t.tasks || []; currentEmails = ems.items || [];
  currentQuotes = qs.items || []; currentOpportunities = oppCards.items || [];

  const head = `
    <div class="detail-head customer-detail-head">
      <button id="btnBack" class="ghost mobile-only">← 返回客户列表</button>
      <div class="head-row customer-detail-titlebar">
        <h1>${esc(c.name)}</h1>
        <div class="actions customer-detail-actions">
          <select id="statusSel" title="客户状态">${(c.status && !TAX.statuses.includes(c.status) ? [c.status, ...TAX.statuses] : TAX.statuses).map((s) =>
            `<option ${s === c.status ? "selected" : ""}>${esc(s)}</option>`).join("")}</select>
          <button id="btnAdd" class="primary">＋ 记录互动</button>
          <button id="btnQuote" class="ghost">报价</button>
          ${luokeArchiveLink(c, legacyKnowledge)}
          <button id="btnRefresh" class="ghost" title="重新拉取该客户最新信息（在 CRM 维护后点此刷新查看）"><span class="ico">↻</span> 刷新</button>
        </div>
      </div>
      <div class="cmeta customer-detail-meta">
        <span>${esc(c.id)}</span>
        ${c.owner ? `<span class="pill st">负责人：${esc(c.owner)}</span>` : ""}
        ${c.country ? `<span>${esc(c.country)}${c.region ? " · " + esc(c.region) : ""}</span>` : `<span class="pill warn">缺国家</span>`}
        <button class="mini" id="btnCustomerLocation" type="button">设置国家／时区</button>
        <span class="pill st">${esc(c.stage || "—")}</span>
        ${c.customer_type ? `<span>${esc(c.customer_type)}</span>` : ""}
        ${c.priority ? `<span class="pill ${esc(c.priority)}">${esc(c.priority)}</span>` : `<span class="pill warn">缺优先级</span>`}
        ${c.score ? `<span>${c.score} 分</span>` : ""}
        ${c.tz ? `<span class="faint">${esc(c.tz)}</span>` : ""}
        ${c.domain ? `<span>· ${esc(c.domain)}</span>` : ""}
        ${c.n_inbound_real > 0 ? `<span class="pill reply">有效回复 ${c.n_inbound_real}</span>` : ""}
        ${c.excluded ? (c.source_primary==="Customer Intake" && c.status==="待背调"
          ? `<span class="pill warn">已建档 · 技术核验暂挂（非客户排除）</span>`
          : c.exclude_reason === "需审查洛可历史联系限制（不代表澜晶已接触）"
          ? `<span class="pill warn">历史联系限制待审 · 当前禁止开发</span>`
          : `<span class="pill ex">已排除：${esc(c.exclude_reason || "")}</span>`) : ""}
        ${c.merged_into ? `<span class="pill ex">已合并到 ${esc(c.merged_into)}</span>` : ""}
        ${c.merged_into ? `<button class="mini" id="btnGoCanonicalCustomer" type="button">查看主客户 ${esc(c.merged_into)}</button>` : ""}
      </div>
      ${c.notes ? `<div class="notes">${esc(c.notes)}</div>` : ""}
      ${c.status === "不再开发" ? `<section class="stop-development-panel">
        <div class="stop-development-panel-head"><b>停止开发信息</b><button class="mini" id="btnEditStopDevelopment" type="button">${c.stop_reason ? "编辑" : "补充停止原因"}</button></div>
        <div class="stop-development-field"><span>停止开发原因</span><b>${esc(c.stop_reason || "尚未填写")}</b></div>
        <div class="stop-development-field"><span>停止开发备注</span><div class="stop-development-note">${esc(c.stop_note || "尚未填写人工判断依据")}</div></div>
      </section>` : ""}
      ${cadenceHtml(c)}
    </div>`;

  const openTasks = t.tasks.filter((k) => k.status === "open").length;

  $("#detail").innerHTML = `<div class="customer-detail-v2">` + head
    + intakeProgressHtml(intakeProgress)
    + lanjingInitialOutreachHtml(initialOutreach)
    + policyShadowHtml(policyShadow)
    + profileHtml(c, legacyKnowledge)
    + luokeArchivePanel(c, legacyKnowledge)
    + linkedSourceCustomersHtml(linkedSources)
    + `<div class="section-title">推荐发送时间（自动处理夏令时）</div>${sendPlanHtml(c.send)}`
    + `<div class="section-title">联系人 · ${currentContacts.length + researchContacts.length}
         ${researchContacts.length ? `<span class="faint">正式 ${currentContacts.length} · 研究 ${researchContacts.length}</span>` : ""}
         <button class="mini" id="btnAddContact">＋ 添加联系人</button>
         <button class="mini" id="btnCustomerTrackingSwitch" title="客户关闭优先于全局开启">客户邮件追踪开关</button>
         <button class="mini" id="btnVerifyAll">全部核验邮箱</button>
         <button class="mini" id="btnResearchBuyers" title="适用于所有客户及个人联系人，不要求先发送或暂停邮件">重新背调采购／供应商合作联系人</button>
         ${c.domain ? `<button class="mini ghost" id="btnHunterEnrichCustomerContacts" title="调用 Hunter Domain Search（消耗 1 Credit）拉取该域名公开联系人，自动与现有联系人去重，仅补充新联系人及缺失信息">Hunter 补联系人 (1 Credit)</button>` : ""}</div>
       ${c.manual_buyer_research ?
          `<div class="faint" style="margin:4px 0 10px">人工发起的联系人研究：
            ${esc(({budget_wait:"今日额度耗尽",queued:"排队中",running:"研究中",provider_wait:"等待 Provider 恢复",owner_wait:"研究权限待确认",deferred:"等待重试",retry:"等待重试",done:"本轮已完成",done_no_buyer:"本轮暂无合格采购联系人"})[c.manual_buyer_research.research_worker?.display_status]||c.manual_buyer_research.state||"research")} ·
            申请时间 ${esc(c.manual_buyer_research.last_requested_at||"—")}
            ${c.manual_buyer_research.research_worker?.next_due_at?" · 最早下次可执行："+esc(c.manual_buyer_research.research_worker.next_due_at):""}
            · 发起人 ${esc(c.manual_buyer_research.requested_by||"—")}
            · 原邮件不受影响
          </div>`:""}
       <div class="contacts" id="contactsBox">${qevRecoveryProgressHtml(c.contact_recovery_jobs)}${contactsHtml(c, currentContacts)}${prospectResearchContactsHtml(researchContacts)}</div>`
    + `<div class="section-title opportunity-section-title">商机 · ${oppCards.total || 0} 个 <button class="mini" id="btnAddOpportunity">＋ 新建商机</button></div><div id="opportunityCardsBox">${opportunityCardsHtml(oppCards)}</div>`
    + retainedGrowthHtml(retainedGrowth)
    + `<div class="section-title">待办 · ${openTasks} 项未完成</div><div class="timeline">${tasksHtml(t.tasks)}</div>`
    + `<div class="section-title">邮件草稿 · ${currentEmails.length}<button class="mini" id="btnEmailDraft">＋ 新建邮件草稿</button></div><div class="timeline" id="emailDraftsBox">${emailDraftsHtml(currentEmails)}</div>`
    + `<div class="section-title">报价历史 · ${(qs.items || []).length}</div><div id="quotesBox">${quotesHtml(qs.items || [])}</div>`
    + `<div class="section-title">时间线 · ${t.events.length} 条
         <select id="timelineSalesFilter" aria-label="按销售负责人筛选时间线">
           <option value="">全部员工</option>
           ${[...new Map(t.events.filter(e => e.sales_owner_user_id && e.sales_owner_name)
             .map(e => [e.sales_owner_user_id, e.sales_owner_name])).entries()]
             .map(([uid, name]) => `<option value="${esc(uid)}">${esc(name)}</option>`).join("")}
         </select></div><div class="timeline" id="customerTimelineEvents">${eventsHtml(t.events)}</div>`
    + customerP1HistoryHtml(p1h.items || [])
    + `<details class="sect customer-system-history" id="customerSystemHistory"><summary>变更历史 · 展开后加载</summary><div id="customerChangesBody"><div class="faint">仅在展开时读取系统变更日志。</div></div></details></div>`;

  bindDetail(id, c);
  $$("#detail [data-linked-source]").forEach(b => b.addEventListener(
    "click", () => selectCustomer(b.dataset.linkedSource)));
  void loadCustomerEngagement(id);
  bindLuokeArchiveInline(id);
  $$("#detail [data-legacy-merge]").forEach(b => b.addEventListener("click", () => selectCustomer(b.dataset.legacyMerge)));
  applyEmployeeCustomerPermissions(c);
  $("#btnIntakeManualRelease")?.addEventListener("click",async()=>{
    if(!confirm("仅允许你手动创建首封待审批草稿，仍需通过真实禁联检查和最终邮件人工审批。确认执行准入核验？"))return;
    const btn=$("#btnIntakeManualRelease");
    if(btn)btn.disabled=true;
    try{
      await post(`/api/intake/customers/${id}/manual-first-touch-release`,{});
      toast("已核准人工首封准备。请在客户详情的「邮件草稿」点击「＋ 新建邮件草稿」，之后仍须审批。","ok");
      await selectCustomer(id,{keepScroll:true});
    }catch(e){
      toast("准入核验未通过："+e.message,"bad");
      if(btn)btn.disabled=false;
    }
  });
  $("#timelineSalesFilter")?.addEventListener("change", (ev) => {
    const uid = ev.currentTarget.value;
    const filtered = uid ? t.events.filter(e => e.sales_owner_user_id === uid) : t.events;
    const panel = $("#customerTimelineEvents");
    if (panel) panel.innerHTML = eventsHtml(filtered);
  });
  $("#btnGoCanonicalCustomer")?.addEventListener("click", () => selectCustomer(c.merged_into));
  $$("#detail [data-first-stage]").forEach(b => b.addEventListener("click", async () => {
    const suggestion = initialOutreach.historical_contact_suggestions[Number(b.dataset.firstStage)];
    if (!suggestion) return;
    b.disabled = true;
    try {
      await guard(() => post(`/api/customers/${id}/initial-outreach-contacts`, {
        legacy_contact_id: suggestion.legacy_contact_id, email: suggestion.email,
      }), "已加入待核验联系人，请在联系人模块核验邮箱");
      await selectCustomer(id, { keepScroll: true });
    } finally { b.disabled = false; }
  }));
  $("#btnGenerateInitialOutreach")?.addEventListener("click", async ev => {
    const contactId = $("#firstOutreachContact")?.value;
    if (!contactId) return;
    const button = ev.currentTarget;
    button.disabled = true;
    button.textContent = "正在根据证据生成…";
    try {
      const result = await guard(() => post(`/api/customers/${id}/generate-initial-outreach`, { contact_id: contactId }));
      toast(`邮件 ${result.outbox_id} 已进入待审批`, "ok");
      await selectCustomer(id, { keepScroll: true });
    } finally {
      button.disabled = false;
      button.textContent = "生成首封待审批邮件";
    }
  });
  const history = $("#customerSystemHistory");
  if (history) history.addEventListener("toggle", async () => {
    if (!history.open || history.dataset.loaded) return;
    history.dataset.loaded = "1";
    const box = $("#customerChangesBody");
    if (box) box.innerHTML = `<div class="faint">正在加载变更历史…</div>`;
    try {
      const ch = await api(`/api/customers/${id}/changes`);
      currentChanges = ch.items || [];
      history.querySelector("summary").textContent = `变更历史 · ${currentChanges.length} 条`;
      if (box) box.innerHTML = changesHtml(currentChanges);
    } catch (e) {
      history.dataset.loaded = "";
      if (box) box.innerHTML = `<div class="alert bad">变更历史加载失败：${esc(e.message)}</div>`;
    }
  });
  document.body.classList.add("show-detail");
  $("#detail").scrollTop = keepScroll;
  if (opportunityId) requestAnimationFrame(() => focusOpportunityTarget(opportunityId, { smooth: opts.history !== false }));
}

// 手动刷新：重新拉取当前客户的全部数据（背调/联系人/待办/时间线…）
// 用于「先用 CRM 维护数据 → 回网页点刷新查看」的场景。
async function refreshDetail(btn) {
  const b = btn || $("#btnRefresh");
  if (b) { b.classList.add("loading"); b.disabled = true; }
  try {
    await selectCustomer(currentId, { keepScroll: true });
    toast("已刷新为最新数据", "ok");
  } catch (e) {
    toast("刷新失败：" + e.message, "bad");
    if (b) { b.classList.remove("loading"); b.disabled = false; }
  }
}

function applyEmployeeCustomerPermissions(c) {
  // Only the employee pilot sends employee_policy. The historical Alex
  // single-account CRM remains unchanged when this field is absent.
  const policy = c?.employee_policy;
  if (!policy) return;
  const detail = $("#detail");
  if (!detail) return;
  const blocked = [
    "#btnVerifyAll", "#btnIntakeManualRelease",
    "#btnGenerateInitialOutreach", "[data-first-stage]",
    "[data-vfy]", "[data-delcon]", "[data-delquote]",
    "[data-sendtoggle]", "[data-wa-unavail]", "[data-email-bounce]",
    "[data-reopen]",
    "[data-email-send]", "[data-email-schedule]", "[data-email-sync]",
    "[data-email-cancel]", "[data-email-restore-cancelled]",
    "[data-email-rebuild-cancelled]", "[data-email-recover-presend]",
    "[data-email-approve]", "[data-email-del]",
  ];
  if (!policy.can_edit_customer) blocked.push(
    "#btnAdd", "#btnEmailDraft", "#statusSel", "#btnQuote", "#btnAddContact", "#btnHunterEnrichCustomerContacts", "#btnCustomerLocation",
    "#btnCustomerTrackingSwitch",
    "#btnProfileAdd", "#btnProfileEdit", "#btnAddOpportunity",
    "[data-edelete]",
    "[data-edit-opportunity]", "[data-stage-opportunity]",
    "[data-sample-shipment]", "[data-sample-delivery]", "[data-sample-feedback]",
    "[data-edit]", "[data-pri]", "[data-fb]", "[data-dnd]",
    "[data-done]", "[data-editquote]", "[data-email-edit]", "[data-email-revoke]");
  // The draft editor and personal revoke remain available only if the user
  // owns the linked mail record, which the backend checks independently.
  if (!policy.can_manage_email) blocked.push(
    "[data-email-preview]", "[data-email-edit]", "[data-email-revoke]");
  if (!policy.can_create_email_draft) blocked.push("#btnEmailDraft");
  // Manual completion is only safe for tasks explicitly belonging to the
  // employee and with no outbound/worker execution state; server rechecks.
  if (policy.can_edit_customer) {
    $$("#detail [data-done]").forEach(button => {
      const task = currentTasks.find(t => t.id === button.dataset.done);
      if (!task || task.is_send || task.outbound_account_id ||
          ![null, undefined, "manual_only"].includes(task.worker_state)) {
        button.disabled = true;
        button.title = "自动发送任务必须走独立审批流程";
      }
    });
  }
  detail.querySelectorAll(blocked.join(",")).forEach(button => {
    button.disabled = true;
    button.title = policy.can_edit_customer
      ? "当前员工通道尚未完成此操作的正式授权验收"
      : "该客户由其他员工负责；可共享浏览但不能直接修改或发送";
  });
}

function bindDetail(id, c) {
  // 按钮在 <summary> 里，不拦一下会连带把折叠区开关掉
  $$("#detail .profile button").forEach((b) => b.addEventListener("click", (ev) => {
    ev.preventDefault(); ev.stopPropagation();
    openProfileForm(b.id === "btnProfileAdd");
  }));
  $("#btnBack").addEventListener("click", () => {
    document.body.classList.remove("show-detail");
    currentId = null; currentCustomer = null;
    clearRecordRoute("customers");
    loadList();
  });
  $("#btnAdd").addEventListener("click", openEventForm);
  $("#btnQuote").addEventListener("click", () => openQuoteForm());
  $("#btnEmailDraft").addEventListener("click", () => openEmailDraftForm(null));
  $$("#detail [data-customer-p1]").forEach((b) => b.addEventListener("click", () => openP1Verification(b.dataset.customerP1)));
  $("#btnRefresh").addEventListener("click", (ev) => refreshDetail(ev.currentTarget));
  $("#btnCustomerLocation")?.addEventListener("click", () => openCustomerLocationForm(c));
  $("#btnAddContact").addEventListener("click", () => openContactForm(null));
  $("#btnHunterEnrichCustomerContacts")?.addEventListener("click", async (ev) => {
    await runHunterDomainSearch(c.domain, { customerId: c.id }, ev.currentTarget, { reloadCustomerDetail: true });
  });
  $("#btnCustomerTrackingSwitch")?.addEventListener("click", () => openCustomerTrackingSwitch(c));
  $("#btnAddOpportunity")?.addEventListener("click", () => openOpportunityCreateForm(id));
  $$("#detail [data-edit-opportunity]").forEach((b) => b.addEventListener("click", () => openOpportunityEditForm(b.dataset.editOpportunity)));
  $$("#detail [data-stage-opportunity]").forEach((b) => b.addEventListener("click", () => openOpportunityStageForm(b.dataset.stageOpportunity)));
  $$("#detail [data-sample-shipment]").forEach((b) => b.addEventListener("click", () => openSampleShipmentForm(b.dataset.sampleShipment)));
  $$("#detail [data-sample-delivery]").forEach((b) => b.addEventListener("click", () => openSampleDeliveryForm(b.dataset.sampleDelivery)));
  $$("#detail [data-sample-feedback]").forEach((b) => b.addEventListener("click", () => openSampleFeedbackForm(b.dataset.sampleFeedback)));
  $("#btnVerifyAll").addEventListener("click", async () => {
    const r = await guard(() => post(`/api/customers/${id}/verify-emails`, { check_mx: true }));
    toast(`核验完成：${r.total} 个邮箱，通过 ${r.passed}`, r.failed ? "bad" : "ok");
    selectCustomer(id);
  });
  const startNewBuyerResearch = async (contactId) => {
    const from=contactId?(c.contacts||[]).find(x=>x.id===contactId):null;
    const accepted=await openActionConfirm({
      title:"独立重新研究采购／供应商合作联系人？",
      details:[["客户",c.name||id],
        ["研究来源",from?(from.name||from.email||contactId):"当前整家公司"],
        ["现有邮件","原挂起、审批、定时和已发送线程全部保持不变"]],
      message:"不限 info@ 或个人邮箱。将现有候选与企业真实业务板块关联，优先研究供应商合作、采购及匹配的产品线负责人。",
      hint:"只排入已有预算限制的联系人研究队列，不自动批准或发送。新联系人依然需要独立邮箱验证。",
      confirmText:"启动联系人研究",
    });
    if(!accepted)return;
    try{
      const result=await post(
        `/api/customers/${encodeURIComponent(id)}/research-buyers`+
        (contactId?`?contact_id=${encodeURIComponent(contactId)}`:""),{});
      toast(result.changed?"研究请求已保存并排队":"已存在本轮研究，不重复调用 AI","ok");
      await selectCustomer(id);
    }catch(err){toast("联系人研究请求失败："+String(err.message||err),"bad");}
  };
  $("#btnResearchBuyers")?.addEventListener("click",()=>startNewBuyerResearch(null));
  $$("#detail [data-research-contact]").forEach(b=>b.addEventListener(
    "click",()=>startNewBuyerResearch(b.dataset.researchContact)));
  $("#statusSel").addEventListener("change", async (ev) => {
    const nextStatus = ev.target.value;
    if (nextStatus === "不再开发") {
      ev.target.value = c.status || "待开发";
      openStopDevelopmentForm(c, { setStatus: true });
      return;
    }
    const closing = ["无效联系人","终止开发"].includes(nextStatus);
    if (closing && !confirm("这是人工关闭客户操作。确认停止开发并保留完整审计记录吗？")) {
      ev.target.value = c.status || "待开发";
      return;
    }
    await guard(() => patch(`/api/customers/${id}/fields`,
      { fields: { status: nextStatus }, reason: closing ? "人工在客户详情中确认关闭" : "详情页改状态",
        human_approval: closing }), "状态已更新");
    loadList(); selectCustomer(id);
  });
  $("#btnEditStopDevelopment")?.addEventListener("click", () =>
    openStopDevelopmentForm(c, { setStatus: false }));

  $$("[data-vfy]").forEach((b) => b.addEventListener("click", async () => {
    const r = await guard(() => post(`/api/contacts/${b.dataset.vfy}/verify`, { check_mx: true }));
    toast(`核验结果：${r.result.verify_result}${r.result.auto_dnd ? "（已自动禁发）" : ""}`,
      r.result.verify_result === "通过" ? "ok" : "bad");
    selectCustomer(id);
  }));
  $$("[data-pri]").forEach((b) => b.addEventListener("click", async () => {
    await guard(() => patch(`/api/contacts/${b.dataset.pri}`, { is_primary: 1, is_do_not_send: 0 }),
      "已设为推荐收件人");
    selectCustomer(id);
  }));
  $$("[data-fb]").forEach((b) => b.addEventListener("click", async () => {
    await guard(() => patch(`/api/contacts/${b.dataset.fb}`, { is_fallback: 1 }), "已设为回退收件人");
    selectCustomer(id);
  }));
  $$("[data-dnd]").forEach((b) => b.addEventListener("click", async () => {
    const on = b.dataset.on === "1";
    await guard(() => patch(`/api/contacts/${b.dataset.dnd}`, { is_do_not_send: on ? 0 : 1 }),
      on ? "已解除禁发" : "已标记禁发");
    selectCustomer(id);
  }));
  $$("[data-edit]").forEach((b) => b.addEventListener("click", () =>
    openContactForm(currentContacts.find((x) => x.id === b.dataset.edit))));
  $$("[data-delcon]").forEach((b) => b.addEventListener("click", async () => {
    if (!confirm("删除该联系人？")) return;
    await guard(() => del(`/api/contacts/${b.dataset.delcon}`), "已删除");
    selectCustomer(id);
  }));
  $$("[data-done]").forEach((b) => b.addEventListener("click", async () => {
    const task = currentTasks.find((x) => x.id === b.dataset.done);
    if (manualTaskMode(task)) { openSendCompleteForm(b.dataset.done); return; }
    // 预约发送：先确认实际发送时间，再完成（并自动记事件）
    if (b.dataset.send === "1") { openSendCompleteForm(b.dataset.done); return; }
    await guard(() => patch(`/api/tasks/${b.dataset.done}`, { status: "done" }), "待办已完成");
    selectCustomer(id); loadStats();
  }));
  $$("[data-sendtoggle]").forEach((b) => b.addEventListener("click", async () => {
    const on = b.dataset.on === "1" ? 0 : 1;
    await guard(() => patch(`/api/tasks/${b.dataset.sendtoggle}`, { is_send: on }),
                on ? "已标记为预约发送" : "已取消预约发送");
    selectCustomer(id); loadStats();
  }));
  $$("[data-wa-unavail]").forEach((b) => b.addEventListener("click", async () => {
    if (!confirm("确认该号码 WhatsApp 不可用？系统会自动记入时间线、清空联系人WA；若待办里有备用邮件，会转成备用邮件待发送。")) return;
    await guard(async () => {
      const r = await post(`/api/tasks/${b.dataset.waUnavail}/whatsapp-unavailable`, {});
      if (r.fallback_open) toast("已记录WA不可用，待办已转为备用邮件", "ok");
      return r;
    }, "已记录WA不可用");
    selectCustomer(id); loadStats();
  }));
  $$("[data-email-bounce]").forEach((b) => b.addEventListener("click", async () => {
    if (!confirm("确认该邮箱退信？系统会自动记入时间线、标记联系人禁发并完成该待办。")) return;
    await guard(() => post(`/api/tasks/${b.dataset.emailBounce}/email-bounce`, {}),
                "已记录邮箱退信");
    selectCustomer(id); loadStats();
  }));
  $$("[data-reopen]").forEach((b) => b.addEventListener("click", async () => {
    await guard(() => patch(`/api/tasks/${b.dataset.reopen}`, { status: "open" }), "已重开");
    selectCustomer(id);
  }));
  $$("[data-email-preview]").forEach((b) => b.addEventListener("click", async () => {
    try { await openEmailPreview(b.dataset.emailPreview); }
    catch (e) { toast("预览加载失败：" + (e?.message || e), "bad"); }
  }));
  $$("[data-email-send]").forEach((b) => b.addEventListener("click", async () => {
    const draft = currentEmails.find((x) => x.id === b.dataset.emailSend);
    if (!draft || !draft.content_hash) return;
    if (!confirm(`确认现在真实发送这封邮件？\n\nTo: ${draft.to_addr || ""}\nSubject: ${draft.subject || ""}\n\n这会调用本机 Email MCP 并连接企业邮箱 SMTP。`)) return;
    try {
      const r = await guard(() => post(`/api/email-outbox/${draft.id}/send-now`, {
        expected_content_hash: draft.content_hash,
        reason: "CRM 网页确认立即发送",
      }));
      const st = (r.mcp_result || {}).status || (r.item || {}).status || "unknown";
      toast(st === "sent_archive_failed" ? "邮件已发送，但 Sent 归档失败，请处理归档" : `发送结果已回写 CRM：${st}`, st === "sent_archive_failed" ? "bad" : "ok");
    } catch (e) {
      if (String(e?.message || e).includes("旧排程已取消")) {
        if (confirm("Email MCP 旧编号已取消，不能再次发送。\n\n是否重建新编号的待审批草稿？")) {
          await guard(() => post(`/api/email-outbox/${draft.id}/rebuild-cancelled`, {
            reason: "客户详情页用户选择安全重建旧取消任务",
          }), "已创建新编号待审批草稿，旧任务未发送");
        }
      }
    }
    selectCustomer(id, { keepScroll: true });
  }));
  // Employee mailbox scheduling is a signed, two-phase 4193 handoff.
  // Do not accidentally call the old global 4180 schedule endpoint from
  // customer detail: open the same workflow used by the central review page.
  $$("[data-email-manage]").forEach((b) => b.addEventListener("click", () => {
    approvalFocus = {
      channel: "email", id: b.dataset.emailManage,
      note: "员工本人邮件：先核对客户当地发送时间；过期请更新后重新批准，再单独确认定时发送。",
    };
    setView("approvals");
  }));
  $$("[data-email-schedule]").forEach((b) => b.addEventListener("click", async () => {
    const draft = currentEmails.find((x) => x.id === b.dataset.emailSchedule);
    if (!draft || !draft.content_hash) return;
    if (!confirm(`确认创建真实定时发送任务？\n\nTo: ${draft.to_addr || ""}\n时间（北京）: ${draft.send_at_beijing || ""}\nSubject: ${draft.subject || ""}\n\n确认后任务会进入 Email MCP 持久队列。`)) return;
    try {
      const r = await guard(() => post(`/api/email-outbox/${draft.id}/schedule`, {
        expected_content_hash: draft.content_hash,
        reason: "CRM 网页确认定时发送",
      }));
      toast(`定时任务已创建：${((r.mcp_result || {}).msgid || "").slice(0, 18)}`, "ok");
    } catch (e) {
      // 确定失败会落库 failed；不确定调用则锁为 sending。两种情况都刷新展示真实 CRM 状态。
    }
    selectCustomer(id, { keepScroll: true });
  }));
  $$("[data-email-sync]").forEach((b) => b.addEventListener("click", async () => {
    const r = await guard(() => post(`/api/email-outbox/${b.dataset.emailSync}/sync-result`, {}));
    toast(r.found === false ? "暂未确认这封邮件的发送状态，已暂停重复发送" : `发送状态已更新：${(r.item || {}).status || r.status || "待核实"}`, r.found === false ? "bad" : "ok");
    selectCustomer(id, { keepScroll: true }); loadStats();
  }));
  $$("[data-email-cancel]").forEach((b) => b.addEventListener("click", async () => {
    if (!confirm("确认取消定时并退回待审核？\n\n保留原稿，不调用 AI 重新生成。旧任务编号封存，新审核稿需再次人工批准，不会自动发送。")) return;
    b.disabled = true;
    const result = await cancelEmailScheduleToReview(
      b.dataset.emailCancel, "客户详情页取消定时并恢复原稿",
    );
    if (result?.new_id) {
      approvalFocus = {
        channel: "email", id: result.new_id,
        note: "原定时已取消，保留原稿的新审核版本已准备；没有发送，也没有继承原来的批准。",
      };
      setView("approvals");
    } else {
      selectCustomer(id, { keepScroll: true });
    }
    b.disabled = false;
  }));
  $$("[data-email-restore-cancelled]").forEach((b) => b.addEventListener("click", async () => {
    b.disabled = true;
    try {
      const r = await guard(() => post(
        `/api/email-outbox/${encodeURIComponent(b.dataset.emailRestoreCancelled)}/restore-cancelled-review`,
        { reason: "手动恢复已取消定时的原始邮件，待审核且不发送" },
      ), "原稿已恢复为未批准的新审核版本");
      if (r?.new_id && !r.sent && r.status === "awaiting_approval") {
        approvalFocus = {
          channel: "email", id: r.new_id,
          note: "原定时已取消，原邮件内容已恢复到待审核；请重新批准后再安排发送。",
        };
        setView("approvals");
      } else selectCustomer(id, { keepScroll: true });
    } catch (e) { selectCustomer(id, { keepScroll: true }); }
    finally { b.disabled = false; }
  }));
  $$("[data-email-rebuild-cancelled]").forEach((b) => b.addEventListener("click", async () => {
    const oldId = b.dataset.emailRebuildCancelled;
    if (!confirm("确认核验并重建 " + oldId + "？\\n\\n只有邮件服务证明旧任务已取消且从未尝试 SMTP，才会创建全新编号的待审批邮件。不会自动发送。")) return;
    const result = await guard(() => post("/api/email-outbox/" + encodeURIComponent(oldId) + "/rebuild-cancelled", {
      reason: "用户在客户邮件记录中要求安全重建已取消定时任务",
    }), "已核对旧排程与新邮件编号");
    if (result?.already_exists && result.sent) {
      toast("新邮件 " + result.new_id + " 已经发送成功，无须再次创建或发送", "ok");
    } else if (result?.new_id) {
      toast("新邮件 " + result.new_id + "：请检查当前状态并根据需要审批", "ok");
    }
    selectCustomer(id, { keepScroll: true });
  }));
  $$("[data-email-recover-presend]").forEach((b) => b.addEventListener("click", async () => {
    const oldId=b.dataset.emailRecoverPresend;
    if (!confirm("确认只读核验并重建 " + oldId + "？\n\n仅当原任务经邮件服务证实没有进入 SMTP 发送，且已发送夹无匹配记录，才创建新编号待审批版本。本操作不会发送或继承旧审批。")) return;
    const result=await guard(() => post("/api/email-outbox/" + encodeURIComponent(oldId) + "/recover-presend-failure",{
      reason:"从客户邮件记录安全恢复 SMTP 发送前失败；新编号需重新人工审批",
    }),"新邮件等待人工审批（未发送）");
    if (result?.new_id) toast("新待审批邮件 "+result.new_id+" 已准备", "ok");
    selectCustomer(id,{keepScroll:true});
  }));
  $$("[data-email-approve]").forEach((b) => b.addEventListener("click", async () => {
    const draft = currentEmails.find((x) => x.id === b.dataset.emailApprove);
    if (!draft || !draft.content_hash) { toast("邮件缺少 content_hash，请刷新后重试", "bad"); return; }
    // Customer detail used to hardcode approved_by="user". The personal
    // employee writer correctly rejected that actor even when the user was
    // signed in as the actual owner; the centralized approval page does not.
    const personal = Boolean(draft.mailbox_account_id);
    let session = null;
    if (personal) {
      try {
        session = await api("/api/session/me", { cache: "no-store" });
        personalApprovalPayload(draft, session, "客户详情页本人批准邮件版本");
      } catch (err) {
        toast("当前账号核验失败，拒绝审批：" + String(err?.message || err), "bad");
        return;
      }
    }
    b.disabled = true;
    try {
      const confirmed = await openActionConfirm({
        title: personal ? "确认批准并按当前时间定时发送？" : "确认批准当前邮件版本？",
        details: [
          ["To", draft.to_addr || ""],
          ["Subject", draft.subject || ""],
          ["计划发送（北京时间）", draft.send_at_beijing || "待设定"],
        ],
        message: personal
          ? "一次确认：系统准备追踪 HTML（如已启用）、批准最终邮件版本，并立即按当前北京时间交接4193定时队列。"
          : "批准会绑定当前 To / CC / Subject / 正文 / 附件 / 计划发送时间。之后修改这些内容会自动使批准失效。",
        hint: personal ? "只会在原计划时间到点后实际发送；入队失败会显示明确状态，不能重复提交。" :
          "未绑定本人4193邮箱的旧草稿不可使用旧4192发信；请先完成安全迁移。",
        confirmText: personal ? "批准并定时发送" : "确认批准",
      });
      if (!confirmed) return;
      if (personal) {
        const result = await approveConfirmedPersonalVersion(
          draft, session, "客户详情页本人一次确认批准最终邮件版本");
        toast(result.scheduled ?
          (result.trackingPrepared ? "追踪已准备、已批准并进入定时队列" :
            "已批准并进入定时队列") :
          "邮件已批准，但排程未确认："+(result.approved.reason||
            result.scheduleState||"待核查"),result.scheduled?"ok":"bad");
      } else {
        const payload = {
          expected_content_hash: draft.content_hash,
          approved_by: "user",
          confirm_country_policy_exception: false,
          reason: "CRM 客户详情页人工批准当前邮件版本",
        };
        await guard(() => post(`/api/email-outbox/${encodeURIComponent(draft.id)}/approve`, payload),
          "当前邮件版本已批准；尚未发送");
      }
      selectCustomer(id, { keepScroll: true });
    } catch (err) {
      toast("审批失败，未发送邮件：" + String(err?.message || err), "bad");
      if (personal) {
        try { selectCustomer(id, { keepScroll: true }); } catch (_) {}
      }
    } finally {
      b.disabled = false;
    }
  }));
  $$("[data-email-revoke]").forEach((b) => b.addEventListener("click", async () => {
    if (!confirm("撤销这封邮件当前版本的批准？")) return;
    await guard(() => post(`/api/email-outbox/${b.dataset.emailRevoke}/revoke-approval`, {
      reason: "CRM 网页人工撤销批准",
    }), "已撤销批准");
    selectCustomer(id, { keepScroll: true });
  }));
  $$("[data-email-ai-rewrite]").forEach(b => b.addEventListener("click", () => {
    const draft=currentEmails.find(x => x.id===b.dataset.emailAiRewrite);
    if(draft)openAIRewriteModal(draft);
  }));
  $$("[data-email-edit]").forEach((b) => b.addEventListener("click", () =>
    openEmailDraftForm(currentEmails.find((x) => x.id === b.dataset.emailEdit) || null)));
  $$("[data-email-del]").forEach((b) => b.addEventListener("click", async () => {
    if (!confirm("删除这封 CRM 邮件草稿？这不会影响邮箱服务器。")) return;
    await guard(() => del(`/api/email-outbox/${b.dataset.emailDel}`), "邮件草稿已删除");
    selectCustomer(id, { keepScroll: true });
  }));
  // Delegate to the original timeline parent so sales-filter rerenders do
  // not break these controls. Only author-owned manual notes have buttons.
  $("#customerTimelineEvents")?.addEventListener("click", async (event) => {
    const toggle = event.target.closest("[data-engagement-toggle]");
    if (toggle) {
      const details = Array.from(toggle.closest(".tl-item")?.querySelectorAll("[data-engagement-detail]") || [])
        .find((el) => el.dataset.engagementDetail === toggle.dataset.engagementToggle);
      if (details) {
        const expanded = details.style.display === "none";
        details.style.display = expanded ? "" : "none";
        toggle.setAttribute("aria-expanded", String(expanded));
      }
      return;
    }
    const engagement = event.target.closest("[data-engagement-email]");
    if (engagement) {
      try { await openEmailPreview(engagement.dataset.engagementEmail); }
      catch (error) { toast("无法打开邮件详情：" + String(error.message || error), "bad"); }
      return;
    }
    const edit = event.target.closest("[data-eedit]");
    if (edit) {
      const item = currentTimelineEvents.find(x => x.id === edit.dataset.eedit);
      if (item) openCommunicationMaintenance(item);
      return;
    }
    const remove = event.target.closest("[data-edelete]");
    if (!remove) return;
    if (!confirm("确认删除本人未核验的人工记录？系统已核验的收发历史不可在此删除。")) return;
    const result = await guard(
      () => del(`/api/events/${encodeURIComponent(remove.dataset.edelete)}`),
      "人工笔记已删除，不影响邮件和 WhatsApp 历史");
    if (result) {
      selectCustomer(id, { keepScroll: true });
      loadStats();
    }
  });
  $$("[data-editquote]").forEach((b) => b.addEventListener("click", () => {
    const q = currentQuotes.find((x) => x.id === b.dataset.editquote);
    if (q) openQuoteForm(q);
  }));
  $$("[data-delquote]").forEach((b) => b.addEventListener("click", async () => {
    if (!confirm("删除该报价？")) return;
    await guard(() => del(`/api/quotes/${b.dataset.delquote}`), "已删除");
    selectCustomer(id);
  }));
  $$("[data-copy]").forEach((b) => b.addEventListener("click", () => copy(b.dataset.copy)));
  $$("[data-file]").forEach((b) => b.addEventListener("click", () => {
    location.hash = "#tools";
    setView("tools"); currentTool = "dossier"; renderTool("dossier");
    $("#tool-filter").value = b.dataset.file;
    loadToolDossier();
  }));
}

function copy(text) {
  if (!text) return;
  const done = () => toast("已复制：" + text, "ok");
  if (navigator.clipboard && window.isSecureContext) {
    navigator.clipboard.writeText(text).then(done).catch(() => fallbackCopy(text, done));
  } else fallbackCopy(text, done);
}
function fallbackCopy(text, done) {
  const ta = document.createElement("textarea");
  ta.value = text; ta.style.position = "fixed"; ta.style.opacity = "0";
  document.body.appendChild(ta); ta.select();
  try { document.execCommand("copy"); done(); } catch (e) { toast("复制失败，请手动选择", "bad"); }
  document.body.removeChild(ta);
}

/* ---------- CRM Email Outbox：草稿 + 审批/hash + Email MCP + 结果回写 + external_id（步骤 1-5） ---------- */
function draftTimeInput(v) {
  return v ? String(v).slice(0, 16).replace(" ", "T") : "";
}

function beijingDateTimeInput(date) {
  const parts = new Intl.DateTimeFormat("en-CA", {
    timeZone: "Asia/Shanghai", year: "numeric", month: "2-digit", day: "2-digit",
    hour: "2-digit", minute: "2-digit", hourCycle: "h23",
  }).formatToParts(date);
  const part = (type) => (parts.find((x) => x.type === type) || {}).value || "";
  return `${part("year")}-${part("month")}-${part("day")}T${part("hour")}:${part("minute")}`;
}

function openBeijingTimePicker({ title = "设定发送时间", subtitle = "", current = "", confirmText = "使用这个时间", quickPresets = true, onConfirm, onCancel }) {
  const modal = $("#modal");
  const initial = draftTimeInput(current) || beijingDateTimeInput(new Date(Date.now() + 15 * 60 * 1000));
  modal.className = "modal";
  modal.innerHTML = `
    <div class="modal-card time-picker-card">
      <div class="time-picker-head">
        <div><h3>${esc(title)}</h3>${subtitle ? `<div class="faint">${esc(subtitle)}</div>` : ""}</div>
        <span class="pill info">北京时间</span>
      </div>
      <label class="time-picker-field">日期和时间
        <input id="timePickerValue" class="time-picker-input" type="datetime-local" step="300" value="${esc(initial)}">
      </label>
      ${quickPresets ? `<div class="time-picker-quick">
        <button class="ghost" type="button" data-time-offset="30">30 分钟后</button>
        <button class="ghost" type="button" data-time-offset="60">1 小时后</button>
        <button class="ghost" type="button" data-time-offset="1440">明天此时</button>
      </div>` : ""}
      <div class="hint">直接点日期或时间即可选择，不需要手输 YYYY-MM-DD HH:MM。</div>
      <div class="modal-actions"><button id="timePickerCancel" class="ghost">取消</button><button id="timePickerConfirm" class="primary">${esc(confirmText)}</button></div>
    </div>`;
  const input = $("#timePickerValue");
  $$("[data-time-offset]", modal).forEach((b) => b.addEventListener("click", () => {
    input.value = beijingDateTimeInput(new Date(Date.now() + Number(b.dataset.timeOffset || 0) * 60 * 1000));
    input.focus();
  }));
  $("#timePickerCancel").addEventListener("click", () => { closeModal(); if (onCancel) onCancel(); });
  $("#timePickerConfirm").addEventListener("click", async () => {
    const normalized = toTS(input.value)?.slice(0, 16) || "";
    if (!/^\d{4}-\d{2}-\d{2} \d{2}:\d{2}$/.test(normalized)) {
      toast("请选择完整的日期和时间", "bad");
      return;
    }
    closeModal();
    if (onConfirm) await onConfirm(normalized);
  });
  requestAnimationFrame(() => input.focus());
}

function openEmailDraftForm(draft) {
  const d = draft || {};
  const isEmployeeDraft = Boolean(currentCustomer?.employee_policy);
  const primary = currentContacts.find((x) => x.is_primary) || currentContacts.find((x) => x.email) || null;
  const selectedContact = draft ? (d.contact_id || "") : (primary ? primary.id : "");
  const selectedTask = draft ? (d.task_id || "") : (isEmployeeDraft ? "" : ((currentTasks.find((x) => x.status === "open") || {}).id || ""));
  const contactOpts = [`<option value="">（不指定）</option>`]
    .concat(currentContacts.map((x) => `<option value="${esc(x.id)}"${x.id === selectedContact ? " selected" : ""}>${esc(x.name || x.email || x.id)}${x.email ? " · " + esc(x.email) : ""}${x.is_do_not_send ? " ⛔禁发" : ""}</option>`)).join("");
  const taskOpts = [`<option value="">（不关联待办）</option>`]
    .concat(currentTasks.map((x) => `<option value="${esc(x.id)}"${x.id === selectedTask ? " selected" : ""}>${esc(x.action || x.id)} · ${esc(x.status || "")}</option>`))
    .concat(selectedTask && !currentTasks.some(x => x.id === selectedTask)
      ? [`<option value="${esc(selectedTask)}" selected>原关联待办 ${esc(selectedTask)}（保留，不修改）</option>`]
      : []).join("");
  const selected = currentContacts.find((x) => x.id === selectedContact);
  const initialTo = d.to_addr || (selected && selected.email) || "";
  const suggestAt = d.send_at_beijing || ((currentCustomer && currentCustomer.send && currentCustomer.send.email_bj) || "");
  const files = parseList(d.attachments).map((path) =>
    d.attachment_audit?.details?.find((detail) => detail.path === path) || path);

  $("#modal").className = "modal";
  $("#modal").innerHTML = `
    <div class="modal-card detail-card">
      <h3>${draft ? "编辑" : "新建"}邮件草稿 · ${esc(currentCustomer ? currentCustomer.name : "")}</h3>
      <div class="alert ${d.approval_valid ? "bad" : "warn"}">${d.approval_valid
        ? "当前版本已批准。若修改 To / CC / Subject / 正文 / 附件 / 计划发送时间，系统会重新计算 content_hash 并自动使批准失效。"
        : isEmployeeDraft
          ? "此草稿归属本人独立邮箱。保存后进入本人待审批；点击“批准并定时发送”后，系统核验通过即按当前设置的北京时间入队。请先设置本人邮箱签名，安全检查不会被跳过。"
          : "保存后系统会计算 content_hash，并进入待批准状态。编辑/保存本身不会发送；只有批准后再次点击「立即发送/定时发送」并确认，才会调用本机 Email MCP。"}</div>
      <div class="grid2">
        <label>关联联系人<select id="m_contact">${contactOpts}</select></label>
        <label>关联待办<select id="m_task">${taskOpts}</select></label>
        <label>To<input id="m_to" value="${esc(initialTo)}" placeholder="buyer@customer.com"></label>
        <label>CC${ccEditorMarkup("m_cc_editor")}</label>
      </div>
      <label class="full">主题<input id="m_subject" value="${esc(d.subject || "")}" placeholder="邮件主题"></label>
      <label class="full">正文<textarea id="m_body" rows="11" placeholder="仅编辑本次邮件正文">${esc(d.in_reply_to || d.reply_to_inbound_id ? editableReplyBodyForEditor(d.body_text || "") : d.body_text || "")}</textarea></label>
      ${d.in_reply_to || d.reply_to_inbound_id ? `<div class="hint">当前为回复邮件：原邮件引用由 CRM 维护，编辑正文不会修改 In-Reply-To、References 或历史邮件内容。完整引用可在邮件预览中查看。</div>` : ""}
      <label>计划发送时间（北京，可留空）<input id="m_send_at" type="datetime-local" value="${draftTimeInput(suggestAt)}"></label>
      <div class="mail-attachment-label">邮件附件</div>
      ${emailAttachmentPickerMarkup("m_files")}
      ${d.body_html ? `<div class="hint">该记录另含 HTML 正文；本页面暂不修改 HTML 内容。</div>` : ""}
      ${d.content_hash ? `<div class="hint">当前 content_hash：<code>${esc(String(d.content_hash).slice(0, 20))}…</code>${d.approval_valid ? " · 已批准" : " · 未批准"}</div>` : ""}
      <div class="modal-actions">
        <button id="m_cancel" class="ghost">取消</button>
        <button id="m_save" class="primary">保存 CRM 草稿</button>
      </div>
    </div>`;

  $("#m_cancel").addEventListener("click", closeModal);
  const customerCcEditor = bindCcEditor("m_cc_editor", d.cc || "");
  const customerFiles = bindEmailAttachmentPicker("m_files", files, "m_save");
  $("#modal").addEventListener("click", (e) => { if (e.target.id === "modal") closeModal(); });
  $("#m_contact").addEventListener("change", (e) => {
    const next = currentContacts.find((x) => x.id === e.target.value);
    const input = $("#m_to");
    const knownEmails = currentContacts.map((x) => x.email).filter(Boolean);
    if (next && next.email && (!input.value.trim() || knownEmails.includes(input.value.trim()))) input.value = next.email;
  });
  $("#m_save").addEventListener("click", async () => {
    if (customerFiles.isBusy()) return;
    const btn = $("#m_save"); btn.disabled = true;
    try {
      const payload = {
        contact_id: $("#m_contact").value || null,
        task_id: $("#m_task").value || null,
        to_addr: $("#m_to").value.trim() || null,
        cc: customerCcEditor.value(),
        subject: $("#m_subject").value.trim() || null,
        ...authoredBodyChangeForDraft(d, $("#m_body").value),
        attachments: customerFiles.values(),
        send_at_beijing: toTS($("#m_send_at").value),
        reason: draft ? "网页编辑邮件草稿" : "网页创建邮件草稿",
      };
      if (draft) await patch(`/api/email-outbox/${draft.id}`, payload);
      else await post(`/api/customers/${currentId}/email-outbox`, payload);
      closeModal();
      toast(draft ? "邮件草稿已更新" : "邮件草稿已保存到 CRM", "ok");
      await selectCustomer(currentId, { keepScroll: true });
    } catch (e) {
      toast("保存失败：" + e.message, "bad"); btn.disabled = false;
    }
  });
}

/* ---------- 预约发送：完成时确认实际发送时间并自动记事件 ---------- */
function manualTaskMode(task) {
  const type = String(task?.task_type || task?.inferred_task_type || "").toLowerCase();
  const text = `${task?.action || ""}\n${task?.note || ""}`;
  if (/【LinkedIn连接邀请等待】/.test(text)) return "manual_linkedin_check";
  if (type === "linkedin_manual") return "manual_linkedin";
  if (type === "phone_manual") return "manual_phone";
  if (type === "web_form_manual") return "manual_web_form";
  if (/linkedin|领英/i.test(text)) return "manual_linkedin";
  if (/官网.{0,8}表单|contact\s*form|web\s*form/i.test(text)) return "manual_web_form";
  if (/电话|\bcall\b/i.test(text)) return "manual_phone";
  return null;
}

const MANUAL_RESULT_OPTIONS = {
  manual_linkedin: [
    ["linkedin_connection_request_sent", "已发送连接邀请"],
    ["linkedin_message_sent", "已连接，并已发送通过后消息"],
    ["linkedin_unable_to_contact", "当前无法有效联系"],
  ],
  manual_linkedin_check: [
    ["linkedin_message_sent", "已接受连接，并已发送通过后消息"],
    ["linkedin_connection_not_accepted", "仍未接受连接（不重复邀请）"],
    ["linkedin_unable_to_contact", "当前无法有效联系"],
  ],
  manual_phone: [
    ["phone_reached_right_person", "已接通正确/相关联系人"],
    ["phone_referral_received", "获得新联系人 / 部门转介"],
    ["phone_no_answer", "无人接听 / 未接通"],
    ["phone_explicit_rejection", "明确拒绝继续开发"],
    ["phone_invalid_number", "号码无效"],
  ],
  manual_web_form: [
    ["web_form_submitted", "表单提交成功"],
    ["web_form_unavailable", "表单不可用"],
    ["web_form_failed", "提交 / 验证失败"],
  ],
};

function manualModeLabel(mode) {
  return {
    manual_linkedin: "LinkedIn 执行结果",
    manual_linkedin_check: "LinkedIn 连接状态",
    manual_phone: "电话执行结果",
    manual_web_form: "官网表单执行结果",
  }[mode] || "人工执行结果";
}

function openSendCompleteForm(tid) {
  const k = currentTasks.find((x) => x.id === tid);
  if (!k) return;
  const taskNote = k.note || "";
  const taskText = `${k.action || ""}\n${taskNote}`;
  const manualMode = manualTaskMode(k);
  const isManual = !!manualMode;
  const isLinkedIn = manualMode === "manual_linkedin" || manualMode === "manual_linkedin_check";
  const manualOptions = MANUAL_RESULT_OPTIONS[manualMode] || [];
  const connectionNoteMatch = taskNote.match(/连接邀请备注\s*[：:]\s*([^\n]+)/i);
  const postAcceptMatch = taskNote.match(/通过后消息\s*[：:]\s*([^\n]+)/i);
  const connectionNote = connectionNoteMatch ? connectionNoteMatch[1].trim() : "";
  const postAcceptMessage = postAcceptMatch ? postAcceptMatch[1].trim() : "";
  const subjectMatch = taskNote.match(/【拟主题】\s*([^\n]+)/);
  const bodyMatch = taskNote.match(/【完整邮件正文】\s*\n([\s\S]*?)(?=\n\n【[^】]+】|$)/);
  const draftSubject = subjectMatch ? subjectMatch[1].trim() : (k.action || "");
  const draftBody = bodyMatch ? bodyMatch[1].trim() : "";
  const hasNextNode = /(?:下一节点|下一动作)\s*[:：]\s*20\d{2}-\d{2}-\d{2}\s+\d{2}:\d{2}\s*北京时间/.test(taskNote);
  const noFollowup = /【无需后续】/.test(taskNote);
  const opts = (arr, sel) => arr.map((o) => `<option ${o === sel ? "selected" : ""}>${esc(o)}</option>`).join("");
  let matchedContactId = "";
  if (isLinkedIn) {
    let best = -1;
    currentContacts.forEach((x) => {
      const name = String(x.name || "").trim();
      let score = name && String(k.action || "").toLowerCase().includes(name.toLowerCase()) ? 100 : 0;
      const notes = String(x.notes || "").toLowerCase();
      if (notes.includes("linkedin.com/")) score += 10;
      if (score > best) { best = score; matchedContactId = x.id; }
    });
  }
  const contactOpts = [`<option value="">（不指定）</option>`]
    .concat(currentContacts.map((x) => {
      const selected = isLinkedIn ? x.id === matchedContactId : !!x.is_primary;
      return `<option value="${esc(x.id)}"${selected ? " selected" : ""}>${esc(x.name || x.email || x.id)}${x.email ? " · " + esc(x.email) : ""}</option>`;
    })).join("");
  const manualChannel = manualMode === "manual_phone" ? "phone" : (manualMode === "manual_web_form" ? "web_form" : (isLinkedIn ? "linkedin" : "email"));
  const defaultChannelLabel = CH[manualChannel] || CH.email;
  const sug = suggestStatus(manualChannel, "out", "跟进");
  const statusOpts = [`<option value="">（不改）</option>`]
    .concat(TAX.statuses.map((s) => `<option ${s === sug ? "selected" : ""}>${esc(s)}</option>`)).join("");
  $("#modal").className = "modal";
  $("#modal").innerHTML = `
    <div class="modal-card">
      <h3>${isManual ? `记录 ${esc(manualModeLabel(manualMode))}` : "记录实际发送"} · ${esc(currentCustomer ? currentCustomer.name : "")}</h3>
      <div class="alert ok">${isManual ? "只记录你已经完成的真实人工动作；系统会按结果自动更新时间线、联系人证据和下一步。不会自动发送 Email / WhatsApp。" : "确认后会：① 把待办标记完成；② 在时间线登记一条我方发出事件；③ 把客户「最后触达」推到该时间。"}</div>
      ${isManual ? `<div class="alert warn">这是人工外部动作。请按真实结果选择，不要用“仅标记完成”绕过结果记录。</div>` : ""}
      ${(!isManual && !hasNextNode && !noFollowup) ? `<div class="alert bad">该待办没有可解析的绝对下一节点。发送可以登记，但系统不会自动生成后续计划；请先在备注末尾补“【无回复后续分支】+ 下一节点：YYYY-MM-DD HH:MM 北京时间 + 动作”，或明确写“【无需后续】”。</div>` : ""}
      <label class="full">待办内容<input id="s_action" value="${esc(k.action || "")}" readonly></label>
      <div class="grid2">
        <label>${isManual ? "实际执行时间（北京）" : "实际发送时间（北京）"}<input id="s_time" type="datetime-local" value="${nowLocalInput()}"></label>
        <label>渠道<select id="s_channel"${isManual ? " disabled" : ""}>${opts(CH_OPTS.map((c) => CH[c]), defaultChannelLabel)}</select></label>
        ${isManual ? `<label>${esc(manualModeLabel(manualMode))}<select id="s_manual_result">${manualOptions.map(([value,label]) => `<option value="${esc(value)}">${esc(label)}</option>`).join("")}</select></label>` : `<label>事件类型<select id="s_type">${opts(TAX.event_types, "跟进")}</select></label>`}
        <label>关联联系人<select id="s_contact">${contactOpts}</select></label>
      </div>
      ${!isManual ? `<label class="full">主题<input id="s_subject" value="${esc(draftSubject)}"></label>` : ""}
      <label class="full">${isManual ? "实际内容 / 备注（可选）" : "正文 / 备注（可选）"}<textarea id="s_body" rows="4" placeholder="${isLinkedIn ? "可记录实际发送的连接备注或通过后消息" : (manualMode === "manual_phone" ? "可记录通话重点" : (manualMode === "manual_web_form" ? "可记录实际提交内容" : "可粘贴实际发出的邮件/消息；留空会自动使用待办备注里的正文"))}">${esc(isLinkedIn ? (connectionNote || draftBody) : draftBody)}</textarea></label>
      ${isManual ? `<label class="full">执行事实 / 转介信息<textarea id="s_result_note" rows="3" placeholder="电话转介时请填写新联系人姓名、职位/部门、邮箱/电话等；其他结果可补充事实。"></textarea></label>` : ""}
      ${isManual ? "" : `<div class="boxline">
        <label class="chk"><input id="s_updstatus" type="checkbox"> 同步更新客户状态</label>
        <select id="s_status">${statusOpts}</select>
      </div>`}
      <div class="modal-actions">
        <button id="s_cancel" class="ghost">取消</button>
        ${isManual ? "" : `<button id="s_doneonly" class="ghost" title="只把待办标记完成，不登记事件">仅标记完成</button>`}
        <button id="s_save" class="primary">${isManual ? "记录真实结果并完成" : "确认已发送并完成"}</button>
      </div>
    </div>`;
  if (isLinkedIn && $("#s_manual_result")) {
    $("#s_manual_result").addEventListener("change", (e) => {
      if (e.target.value === "linkedin_message_sent") $("#s_body").value = postAcceptMessage || $("#s_body").value;
      else if (e.target.value === "linkedin_connection_request_sent") $("#s_body").value = connectionNote || $("#s_body").value;
    });
  }
  if (manualMode === "manual_phone" && $("#s_manual_result")) {
    $("#s_manual_result").addEventListener("change", (e) => {
      const note = $("#s_result_note");
      if (note) note.placeholder = e.target.value === "phone_referral_received"
        ? "必填：新联系人姓名、职位/部门，以及已获得的邮箱/电话/LinkedIn 等信息。"
        : "可补充实际通话事实。";
    });
  }
  $("#s_cancel").addEventListener("click", closeModal);
  $("#modal").addEventListener("click", (e) => { if (e.target.id === "modal") closeModal(); });
  if ($("#s_doneonly")) $("#s_doneonly").addEventListener("click", () => submitSendComplete(tid, false));
  $("#s_save").addEventListener("click", () => submitSendComplete(tid, true, manualMode));
}

async function submitSendComplete(tid, createEvent, manualMode = null) {
  const btn = createEvent ? $("#s_save") : $("#s_doneonly");
  if (btn) btn.disabled = true;
  try {
    let payload = { create_event: !!createEvent };
    if (manualMode) {
      const manualResult = $("#s_manual_result")?.value || "";
      const resultNote = $("#s_result_note")?.value.trim() || null;
      if (!manualResult) throw new Error("请选择真实执行结果");
      if (manualResult === "phone_referral_received" && !resultNote) {
        throw new Error("电话获得转介时必须填写新联系人/部门信息");
      }
      payload = {
        create_event: false,
        manual_result: manualResult,
        result_note: resultNote,
        sent_at: toTS($("#s_time").value),
        contact_id: $("#s_contact").value || null,
        body: $("#s_body").value || null,
      };
    } else if (createEvent) {
      const chLabel = $("#s_channel").value;
      payload = Object.assign(payload, {
        sent_at: toTS($("#s_time").value),
        channel: CH_OPTS.find((k) => CH[k] === chLabel) || "other",
        event_type: $("#s_type").value,
        subject: $("#s_subject").value || null,
        body: $("#s_body").value || null,
        contact_id: $("#s_contact").value || null,
        update_status: $("#s_updstatus").checked ? ($("#s_status").value || null) : null,
      });
    }
    const r = await post(`/api/tasks/${tid}/complete`, payload);
    closeModal();
    if (r.next_task_id) {
      toast(`${manualMode ? "已记录人工执行结果" : "已记录发送"}；已自动创建下一步待办 ${r.next_task_id}`, "ok");
    } else if (createEvent && r.event_id) {
      toast(manualMode ? "已记录人工执行结果并完成" : "已记录发送，但没有生成后续待办；请检查绝对下一节点或是否已有其他 open 待办", manualMode ? "ok" : "bad");
    } else {
      toast("待办已完成", "ok");
    }
    await selectCustomer(currentId, { keepScroll: true });
    loadStats();
  } catch (e) {
    toast("完成失败：" + e.message, "bad");
    if (btn) btn.disabled = false;
  }
}

/* ---------- 记录互动 ---------- */
function suggestStatus(channel, direction, type) {
  if (type && (type.includes("报价") || type.includes("寄样"))) return "样品/报价中";
  if (direction === "in") return "已回复";
  if (channel === "email") return "已发邮件";
  if (channel === "whatsapp") return "已发WhatsApp";
  return "";
}

let productCheckTimer;
function bindProductCheck(inputSel, boxSel) {
  const run = async () => {
    // The quote/contact modal can close before the debounced grade check
    // runs or before its async API returns. Never dereference a removed form.
    const input = $(inputSel);
    const box = $(boxSel);
    if (!input || !box) return;
    const v = input.value.trim();
    if (!v) { box.innerHTML = ""; return; }
    const codes = v.split(/[,;、\s]+/).filter(Boolean);
    try {
      const r = await api("/api/products/check?codes=" + encodeURIComponent(codes.join(",")));
      if (!box.isConnected || $(inputSel) !== input) return;
      if (!r.unknown.length) { box.innerHTML = `<div class="alert ok">✓ ${codes.length} 个牌号已收录在澜晶产品库（报价前仍需核实可供货规格及价格）</div>`; return; }
      box.innerHTML = `<div class="alert bad">⚠️ 以下牌号不在澜晶产品库内，请先确认可供货及资料：<b>` +
        r.unknown.map((u) => esc(u.input)).join("、") + `</b></div>`;
    } catch (e) { box.innerHTML = ""; }
  };
  $(inputSel).addEventListener("input", () => {
    clearTimeout(productCheckTimer); productCheckTimer = setTimeout(run, 350);
  });
}

function openCommunicationMaintenance(e) {
  const names = items => parseList(items).map(String).join("; ");
  const source = String(e.source || "");
  const signed = source.startsWith("signed_manual_private:") || source.startsWith("signed_manual_public:");
  const ownSigned = signed && source.split(":")[1] === currentSignedActorId;
  const canMaintain = Boolean(currentSignedActorId && currentCustomer?.owner_user_id === currentSignedActorId
    && currentCustomer?.employee_policy?.can_edit_customer !== false);
  const editableOriginal = canMaintain && ownSigned;
  const legacyManual = source === "手工登记" && canMaintain;
  const canEditMetadata = editableOriginal || legacyManual;
  const channel = signed ? source.split(":")[2] : e.channel;
  const channelName = CH[channel] || channel || "其他";
  const bjTime = String(e.occurred_at_bj || "").replace(" ", "T").slice(0, 16);
  const localTime = String(e.occurred_at_local || "").replace(" ", "T").slice(0, 16);
  const notes = Array.isArray(e.communication_notes) ? e.communication_notes : [];
  const contactOpts = [`<option value="">（未关联联系人）</option>`]
    .concat(currentContacts.map(c => `<option value="${esc(c.id)}" ${c.id === e.contact_id ? "selected" : ""}>${esc(c.name || c.email || c.id)}</option>`)).join("");
  $("#modal").className = "modal";
  $("#modal").innerHTML = `
    <div class="modal-card">
      <h3>沟通记录详情与维护 · ${esc(currentCustomer?.name || "")}</h3>
      <div class="faint">记录 ${esc(e.id)} · ${esc(channelName)} · ${e.direction === "in" ? "客户发来" : "我方发出"} · ${esc(e.event_type || "沟通")}</div>
      ${editableOriginal ? `<div class="alert warn">人工记录可以修订，但不代表邮件或 WhatsApp 平台已核验收发。所有修改保留审计记录。</div>`
        : `<div class="alert warn">原始消息及发送/接收时间是历史证据，不能在此覆盖。可添加有记录时间和操作者的补充说明或更正。</div>`}
      ${editableOriginal ? `
        <label>主题<input id="me_subject" maxlength="500" value="${esc(e.subject || "")}"></label>
        <label>消息正文（仅填写真实记录）
          <textarea id="me_body" rows="7" maxlength="20000" placeholder="粘贴实际发送或收到的内容">${esc(e.body || "")}</textarea></label>
        <div class="grid2">
          <label>实际发生时间 · 北京（可留空）<input id="me_time" type="datetime-local" value="${esc(bjTime)}"></label>
          <label>客户当地时间（可留空）<input id="me_time_local" type="datetime-local" value="${esc(localTime)}"></label>
        </div>
        <label>沟通摘要<textarea id="me_summary" rows="3" maxlength="4000">${esc(e.summary || "")}</textarea></label>
        <label>关联联系人<select id="me_contact">${contactOpts}</select></label>`
        : `<label>原始主题<input readonly value="${esc(e.subject || "")}"></label>
           <label>原始消息正文<textarea readonly rows="6">${esc(e.body || "未保存原始正文")}</textarea></label>
           <div class="faint">原始发生时间：${esc(e.occurred_at_bj || "未提供")} · 联系人：${esc(e.contact_name || e.contact_email || "未关联")} · 记录来源：${esc(source || "未注明")}</div>
           ${e.summary ? `<div class="who">原有摘要：${esc(e.summary)}</div>` : ""}`}
      ${canEditMetadata ? `<div class="grid2">
        <label>批次<input id="me_batch" maxlength="120" value="${esc(e.batch || "")}"></label>
        <label>意图<input id="me_intent" maxlength="120" value="${esc(e.intent || "")}"></label>
      </div>
      <label>互动结果<textarea id="me_outcome" rows="2" maxlength="1000">${esc(e.outcome || "")}</textarea></label>
      <label>附件文件名（分号隔开）<textarea id="me_files" rows="2">${esc(names(e.attachments))}</textarea></label>
      <label>关联产品<input id="me_products" value="${esc(names(e.related_products))}"></label>` : ""}
      <details ${notes.length ? "open" : ""}><summary>已保存的补充说明 · ${notes.length} 条</summary>
        ${notes.length ? notes.map(n => `<div class="who">${esc(String(n.created_at || "").slice(0, 19))} · ${esc(n.body)}</div>`).join("") : '<div class="faint">暂无补充说明</div>'}
      </details>
      ${canMaintain ? `<label>新增沟通备注 / 更正说明（追加保存，不覆盖历史）
        <textarea id="me_note" rows="3" maxlength="4000" placeholder="如：实际邮件内容无误，客户要求转交采购部；或记录人工更正原因"></textarea>
      </label>` : ""}
      <div class="row">
        <button id="me_cancel" class="ghost">关闭</button>
        ${canMaintain ? '<button id="me_save" class="primary">保存维护记录</button>' : ""}
      </div>
    </div>`;
  $("#me_cancel").addEventListener("click", closeModal);
  $("#modal").addEventListener("click", event => {
    if (event.target.id === "modal") closeModal();
  });
  if (!canMaintain) return;
  $("#me_save").addEventListener("click", async () => {
    const split = value => value.split(/[;；,，、]/).map(x => x.trim()).filter(Boolean);
    const data = {};
    if (canEditMetadata) {
      Object.assign(data, {
        batch: $("#me_batch").value.trim() || null,
        intent: $("#me_intent").value.trim() || null,
        outcome: $("#me_outcome").value.trim() || null,
        attachments: split($("#me_files").value),
        related_products: split($("#me_products").value),
      });
    }
    if (editableOriginal) {
      Object.assign(data, {
        subject: $("#me_subject").value || null,
        body: $("#me_body").value || null,
        summary: $("#me_summary").value || null,
        contact_id: $("#me_contact").value || null,
        occurred_at_bj: $("#me_time").value || null,
        occurred_at_local: $("#me_time_local").value || null,
      });
    }
    const btn = $("#me_save");
    btn.disabled = true;
    try {
      await patch(`/api/events/${encodeURIComponent(e.id)}/maintenance`, {
        data, note: $("#me_note").value.trim() || null,
        reason: "人工维护统一沟通记录；原始通道证据保留",
      });
      toast("沟通记录已保存", "ok");
      closeModal();
      await selectCustomer(currentId, { keepScroll: true });
    } catch (err) {
      toast("沟通记录保存失败：" + (err?.message || err), "bad");
      btn.disabled = false;
    }
  });
}


function openEventForm() {
  const opts = (arr, sel) => arr.map((o) => `<option ${o === sel ? "selected" : ""}>${esc(o)}</option>`).join("");
  const contactOpts = [`<option value="">（不指定）</option>`]
    .concat(currentContacts.map((k) =>
      `<option value="${esc(k.id)}">${esc(k.name || k.email || k.id)}${k.is_do_not_send ? " ⛔" : ""} ${k.email ? "· " + esc(k.email) : ""}</option>`)).join("");
  $("#modal").className = "modal";
  $("#modal").innerHTML = `
    <div class="modal-card">
      <h3>记录互动 · ${esc(currentCustomer ? currentCustomer.name : "")}</h3>
      <div class="alert warn">人工记录是工作笔记，不是已核验的邮件、WhatsApp、官网询盘或 SMTP 发送回执。可以保存内容和创建人工下一步，但不会自动标记客户已回复、已发送，也不会取消跟进或自动发信。真实邮件仍通过原来的收件链路核验。</div>
      <div class="grid2">
        <label>渠道<select id="f_channel">${opts(CH_OPTS.map((c) => CH[c]), "邮件")}</select></label>
        <label>方向<select id="f_direction"><option value="out">我方发出</option><option value="in">客户回复</option></select></label>
        <label>事件类型<select id="f_type">${opts(TAX.event_types, "跟进")}</select></label>
        <label>关联联系人<select id="f_contact">${contactOpts}</select></label>
        <label>时间（北京）<input id="f_time" type="datetime-local" value="${nowLocalInput()}"></label>
        <label>客户当地时间<input id="f_time_local" type="datetime-local" placeholder="可留空↓自动推算"></label>
        <label>批次<input id="f_batch" placeholder="如：第九批"></label>
        <label>客户意图（仅回复时）<select id="f_intent"><option value="">（不适用）</option>${opts(TAX.intents, "")}</select></label>
      </div>
      <label class="full">主题<input id="f_subject" placeholder="如：Quotation for AO-1010/AO-168 (CIF …)"></label>
      <label class="full">正文 / 内容<textarea id="f_body" rows="6" placeholder="粘贴邮件或对话内容、报价明细…"></textarea></label>
      <div class="grid2">
        <label>关联产品<input id="f_products" placeholder="逗号分隔，如 AO-1010, AO-168"></label>
        <label>附件名<input id="f_attach" placeholder="逗号分隔，如 quote-26LK06041.pdf"></label>
      </div>
      <div id="f_prodcheck"></div>
      <label class="full">结果 / 下一步说明<input id="f_outcome" placeholder="如：等待客户确认单价"></label>
      <div class="boxline">
        <label class="chk"><input id="f_updstatus" type="checkbox" disabled> 同步更新客户状态（人工笔记不可自动更新）</label>
        <select id="f_status" disabled>${opts(TAX.statuses, "")}</select>
      </div>
      <div class="boxline">
        <label class="chk"><input id="f_task" type="checkbox"> 同时创建待办</label>
        <input id="f_task_action" placeholder="下一步动作">
        <input id="f_task_due" type="date">
        <label class="chk" title="预约发送请在待审批邮件里操作。人工笔记只允许添加普通人工待办。"><input id="f_task_send" type="checkbox" disabled> 预约发送（需使用邮件审批流程）</label>
      </div>
      <div class="modal-actions">
        <button id="f_cancel" class="ghost">取消</button>
        <button id="f_save" class="primary">保存到时间线</button>
      </div>
    </div>`;
  const syncSuggest = () => {
    const ch = CH_OPTS.find((k) => CH[k] === $("#f_channel").value) || "other";
    const dir = $("#f_direction").value, ty = $("#f_type").value;
    if ($("#f_updstatus").checked) $("#f_status").value = suggestStatus(ch, dir, ty) || $("#f_status").value;
    // 客户回复才填意图；我方发出时禁用，避免把意图记到外发事件上
    $("#f_intent").disabled = dir !== "in";
    if (dir !== "in") $("#f_intent").value = "";
  };
  ["f_channel", "f_direction", "f_type"].forEach((i) => $("#" + i).addEventListener("change", syncSuggest));
  $("#f_updstatus").addEventListener("change", syncSuggest);
  syncSuggest();
  bindProductCheck("#f_products", "#f_prodcheck");
  $("#f_cancel").addEventListener("click", closeModal);
  $("#modal").addEventListener("click", (e) => { if (e.target.id === "modal") closeModal(); });
  $("#f_save").addEventListener("click", submitEvent);
}

async function submitEvent() {
  const chLabel = $("#f_channel").value;
  const channel = CH_OPTS.find((k) => CH[k] === chLabel) || "other";
  const split = (v) => v.split(/[,;、]/).map((s) => s.trim()).filter(Boolean);
  const payload = {
    channel, direction: $("#f_direction").value, event_type: $("#f_type").value,
    occurred_at_bj: toTS($("#f_time").value), occurred_at_local: toTS($("#f_time_local").value),
    subject: $("#f_subject").value || null, body: $("#f_body").value || null,
    attachments: split($("#f_attach").value), related_products: split($("#f_products").value),
    outcome: $("#f_outcome").value || null,
    contact_id: $("#f_contact").value || null,
    update_status: null,
    create_task: $("#f_task").checked, task_action: $("#f_task_action").value || null,
    task_due: $("#f_task_due").value ? $("#f_task_due").value + " 00:00" : null,
    task_is_send: false,
  };
  const bid = $("#f_batch").value.trim(), intent = $("#f_intent").value;
  payload.batch = bid || null;
  payload.intent = intent || null;
  try {
    // One atomic POST; do not create an event and then falsely report
    // "save failed" if a second metadata PATCH encounters a stale version.
    await post(`/api/customers/${currentId}/events`, payload);
    toast("人工互动记录已保存（不作为已核验收发证据）", "ok");
    closeModal(); selectCustomer(currentId); loadStats();
  } catch (e) { toast("保存失败：" + e.message, "bad"); }
}

/* ---------- 报价 ---------- */
function openQuoteForm(q = null) {
  const edit = !!q;
  const opportunities = [...currentOpportunities];
  if (q?.opportunity_id && !opportunities.some((o) => o.id === q.opportunity_id)) {
    opportunities.unshift({ id: q.opportunity_id, title: q.opportunity_title || q.opportunity_id, stage: q.opportunity_stage });
  }
  const option = (value, current) => value === current ? " selected" : "";
  $("#modal").className = "modal";
  $("#modal").innerHTML = `
    <div class="modal-card">
      <h3>${edit ? "编辑报价" : "登记报价"} · ${esc(currentCustomer ? currentCustomer.name : "")}</h3>
      <div class="alert warn">报价可明确归属到一个商机；历史或无法可靠判断的报价可保持“客户级 / 未归属”。系统不会按牌号自动猜商机。</div>
      <div class="grid2">
        <label>牌号<input id="q_code" placeholder="如 AO-1010" value="${esc(q?.product_code || "")}"></label>
        <label>产品名（可选）<input id="q_name" value="${esc(q?.product_name || "")}"></label>
        <label>商机归属<select id="q_opp"><option value="">客户级 / 未归属</option>${opportunities.map((o) => `<option value="${esc(o.id)}"${option(o.id, q?.opportunity_id)}>${esc(o.title || o.id)} · ${esc(o.stage || "")}</option>`).join("")}</select></label>
        <label>价格<input id="q_price" type="number" step="0.001" value="${q?.price == null ? "" : esc(q.price)}"></label>
        <label>币种<select id="q_cur">${["USD","EUR","CNY"].map((v) => `<option${option(v, q?.currency || "USD")}>${v}</option>`).join("")}</select></label>
        <label>单位<select id="q_unit">${["kg","mt","ton","pc"].map((v) => `<option${option(v, q?.unit || "kg")}>${v}</option>`).join("")}</select></label>
        <label>数量<input id="q_qty" placeholder="如 1MT / 500kg" value="${esc(q?.qty || "")}"></label>
        <label>MOQ<input id="q_moq" placeholder="如 500kg" value="${esc(q?.moq || "")}"></label>
        <label>包装<input id="q_pack" placeholder="如 25kg 牛皮纸袋" value="${esc(q?.packing || "")}"></label>
        <label>贸易条款<select id="q_inco">${["","EXW","FOB","CIF","CFR","DDP"].map((v) => `<option value="${v}"${option(v, q?.incoterm || "")}>${v}</option>`).join("")}</select></label>
        <label>目的港<input id="q_dest" placeholder="如 Nhava Sheva" value="${esc(q?.destination || "")}"></label>
        <label>有效期至<input id="q_valid" type="date" value="${esc(q?.valid_until ? String(q.valid_until).slice(0,10) : "")}"></label>
      </div>
      <div id="q_prodcheck"></div>
      <label class="full">备注<input id="q_note" value="${esc(q?.note || "")}"></label>
      <div class="modal-actions">
        <button id="q_cancel" class="ghost">取消</button>
        <button id="q_save" class="primary">${edit ? "保存修改" : "保存报价"}</button>
      </div>
    </div>`;
  bindProductCheck("#q_code", "#q_prodcheck");
  $("#q_cancel").addEventListener("click", closeModal);
  $("#modal").addEventListener("click", (e) => { if (e.target.id === "modal") closeModal(); });
  $("#q_save").addEventListener("click", async () => {
    const body = {
      opportunity_id: $("#q_opp").value || null,
      product_code: $("#q_code").value.trim() || null,
      product_name: $("#q_name").value.trim() || null,
      price: $("#q_price").value === "" ? null : Number($("#q_price").value),
      currency: $("#q_cur").value, unit: $("#q_unit").value,
      qty: $("#q_qty").value.trim() || null, moq: $("#q_moq").value.trim() || null,
      packing: $("#q_pack").value.trim() || null,
      incoterm: $("#q_inco").value || null,
      destination: $("#q_dest").value.trim() || null,
      valid_until: $("#q_valid").value || null,
      note: $("#q_note").value.trim() || null,
    };
    if (!body.product_code && !body.product_name) { toast("至少要填牌号", "bad"); return; }
    try {
      if (edit) await patch(`/api/quotes/${encodeURIComponent(q.id)}`, body);
      else await post(`/api/customers/${currentId}/quotes`, body);
      toast(edit ? "报价已更新" : "报价已登记", "ok"); closeModal(); selectCustomer(currentId, { keepScroll: true });
    } catch (e) { toast("保存失败：" + e.message, "bad"); }
  });
}

/* ---------- 联系人 ---------- */
async function openCustomerTrackingSwitch(customer) {
  if (!customer?.id) return;
  const url = "/api/employee-workspace/engagement/v1/customers/" +
    encodeURIComponent(customer.id) + "/switch";
  let state;
  try { state = await api(url, { cache: "no-store" }); }
  catch (e) { toast("查询客户追踪开关失败：" + e.message, "bad"); return; }
  const next = !state.customer_enabled;
  $("#modal").className = "modal";
  $("#modal").innerHTML = `<div class="modal-card" style="max-width:590px">
    <h3>客户邮件追踪 · ${esc(customer.name || customer.id)}</h3>
    <div class="boxline" style="display:block">
      <b>全局：${state.global_enabled ? "开启" : "关闭"}</b>
      <div>本客户：<b>${state.customer_enabled ? "开启" : "关闭"}</b>
        ${state.customer_override === null ? "（默认）" : "（单独设置）"}</div>
      <div>实际结果：<b>${state.tracking_mode === "live" && state.effective_enabled ? "正式追踪开启" : "当前未追踪"}</b></div>
    </div>
    <p class="faint">优先级：全局关闭则所有客户关闭；全局开启时，本客户关闭仍然生效。此开关控制技术追踪，不更改邮件审批及发送。</p>
    ${state.tracking_mode !== "live" ? `<p class="faint">全局正式追踪尚未开启；本客户设置将在全局开启后按优先级生效。</p>` : ""}
    <p class="faint">关闭会撤销本客户已经创建的追踪令牌，原邮件中的链接仍可跳转；重新开启仅影响后续准备的追踪邮件，不恢复被撤销的旧令牌。</p>
    <div class="modal-actions">
      <button class="ghost" id="ctCancel">取消</button>
      <button class="primary" id="ctToggle">${next ? "开启本客户追踪" : "关闭本客户追踪"}</button>
    </div>
  </div>`;
  $("#ctCancel").addEventListener("click", closeModal);
  $("#modal").addEventListener("click", (e) => { if (e.target.id === "modal") closeModal(); });
  $("#ctToggle").addEventListener("click", async () => {
    if (!confirm(next ? "确认开启本客户后续邮件追踪开关？" :
      "确认关闭本客户追踪并撤销已创建的追踪令牌？")) return;
    const button = $("#ctToggle");
    button.disabled = true;
    try {
      const result = await post(url, { enabled: next });
      closeModal();
      toast(`客户追踪已${next ? "开启" : "关闭"}；撤销旧令牌 ${result.revoked_existing || 0} 封`, "ok");
      selectCustomer(currentId, { keepScroll: true });
    } catch (e) {
      toast("切换失败：" + e.message, "bad");
      button.disabled = false;
    }
  });
}

async function openContactTrackingPermission(k) {
  if (!k?.id) return;
  const url = `/api/employee-workspace/engagement/v1/contacts/${encodeURIComponent(k.id)}/permission`;
  let state, global;
  try {
    [state, global] = await Promise.all([
      api(url), api("/api/employee-workspace/engagement/v1/status")
    ]);
  } catch (e) {
    toast("读取追踪授权失败：" + e.message, "bad");
    return;
  }
  const saved = state.permission;
  const active = saved?.allowed === 1 && !saved.revoked_at_utc &&
    (!saved.expires_at_utc || new Date(saved.expires_at_utc) > new Date());
  const mode = global.tracking_mode || "off";
  const canGrant = !!(state.schema_ready && global.enabled && state.can_grant_now);
  const scopeNote = mode === "owner_test"
    ? "当前仅自测邮箱可记录授权，真实客户追踪尚未开放；服务器会拒绝非自测联系人。"
    : mode === "live"
      ? "仅对具备真实、已留存依据的联系人记录授权。此操作不发送邮件。"
      : "正式追踪尚未启用，暂时不能新增授权；已有授权仍可查看或撤销。";
  $("#modal").className = "modal";
  $("#modal").innerHTML = `
    <div class="modal-card" style="max-width:640px">
      <h3>邮件追踪授权 · ${esc(k.name || k.email || k.id)}</h3>
      <div class="faint" style="margin-bottom:10px">${esc(k.email || "")} · ${esc(k.id)}</div>
      <p class="faint">${esc(scopeNote)}</p>
      <div class="boxline" style="display:block">
        <b>当前状态：${active ? "已记录有效授权" : saved ? "未授权／已撤销或过期" : "尚未记录"}</b>
        ${saved ? `<div class="faint">依据：${esc(saved.legal_basis || "—")} · 版本：${esc(saved.policy_version || "—")}</div>
        <div class="faint">证据：${esc(saved.evidence_ref || "—")}</div>
        <div class="faint">登记：${esc(saved.recorded_at_utc || "—")} · 到期：${esc(saved.expires_at_utc || "未设置")}</div>` : ""}
      </div>
      <label class="full">授权依据
        <select id="etLegalBasis">
          <option value="explicit_consent">明确同意（explicit consent）</option>
          <option value="documented_legitimate_interest">已评估并记录的合法利益（legitimate interest）</option>
        </select>
      </label>
      <label class="full">证据记录 / 撤销原因（至少 8 字符）
        <textarea id="etEvidence" rows="3" placeholder="记录同意的时间、渠道及可核验出处；撤销时填写原因"></textarea>
      </label>
      <label class="full">授权到期日期（可选）
        <input id="etExpiry" type="date">
      </label>
      <div class="faint">邮件打开与点击追踪涉及个人数据。必须先完成适用地区的隐私告知和合法性判断；选择依据不会自动使其合法。</div>
      <div class="modal-actions">
        <button id="etCancel" class="ghost">关闭</button>
        <button id="etRevoke" class="ghost" ${active ? "" : "disabled"}>撤销追踪</button>
        <button id="etGrant" class="primary" ${canGrant ? "" : "disabled"}>记录授权</button>
      </div>
    </div>`;
  $("#etLegalBasis").value = saved?.legal_basis || "explicit_consent";
  $("#etCancel").addEventListener("click", closeModal);
  $("#modal").addEventListener("click", (e) => { if (e.target.id === "modal") closeModal(); });
  const submit = async (allowed) => {
    const evidence_ref = $("#etEvidence").value.trim();
    if (evidence_ref.length < 8) {
      toast("请填写至少 8 字符的可核验证据或撤销原因", "bad");
      return;
    }
    const date = $("#etExpiry").value;
    const expires_at_utc = allowed && date
      ? new Date(date + "T23:59:59+08:00").toISOString() : null;
    if (allowed && date && new Date(expires_at_utc) <= new Date()) {
      toast("到期日期必须晚于当前时间", "bad");
      return;
    }
    if (!confirm(allowed
      ? "确认已经具备可核验的合法依据，并为此联系人记录追踪授权？不会发送邮件。"
      : "确认撤销此联系人所有邮件追踪令牌？已发送邮件中的链接仍可正常跳转。")) return;
    const button = $(allowed ? "#etGrant" : "#etRevoke");
    button.disabled = true;
    try {
      await post(url, { allowed, legal_basis: $("#etLegalBasis").value,
        evidence_ref, expires_at_utc });
      closeModal();
      toast(allowed ? "已记录追踪授权（不发信）" : "已撤销追踪授权", "ok");
      selectCustomer(currentId, { keepScroll: true });
    } catch (e) {
      toast("更新追踪授权失败：" + e.message, "bad");
      button.disabled = false;
    }
  };
  $("#etGrant").addEventListener("click", () => submit(true));
  $("#etRevoke").addEventListener("click", () => submit(false));
}

function openContactForm(k) {
  const edit = !!k;
  $("#modal").className = "modal";
  $("#modal").innerHTML = `
    <div class="modal-card">
      <h3>${edit ? "编辑联系人" : "新增联系人"} · ${esc(currentCustomer ? currentCustomer.name : "")}</h3>
      <div class="grid2">
        <label>姓名<input id="c_name" value="${esc(edit ? k.name : "")}"></label>
        <label>职位<input id="c_role" value="${esc(edit ? k.role : "")}"></label>
        <label>邮箱<input id="c_email" value="${esc(edit ? k.email : "")}"></label>
        <label>级别<input id="c_level" value="${esc(edit ? k.level : "")}" placeholder="A / A- / B / C"></label>
        <label>电话<input id="c_phone" value="${esc(edit ? k.phone : "")}"></label>
        <label>WhatsApp<input id="c_wa" value="${esc(edit ? k.whatsapp : "")}"></label>
        <label>微信号（WeChat ID）<input id="c_wechat" value="${esc(edit ? k.wechat : "")}" placeholder="微信账号，不是 WhatsApp"></label>
      </div>
      <label class="full">备注<input id="c_notes" value="${esc(edit ? k.notes : "")}"></label>
      <div class="boxline">
        <label class="chk"><input id="c_pri" type="checkbox" ${edit && k.is_primary ? "checked" : ""}> 推荐收件人</label>
        <label class="chk"><input id="c_fb" type="checkbox" ${edit && k.is_fallback ? "checked" : ""}> 回退收件人</label>
        <label class="chk"><input id="c_dnd" type="checkbox" ${edit && k.is_do_not_send ? "checked" : ""}> 禁止发送</label>
      </div>
      <div class="modal-actions">
        <button id="c_cancel" class="ghost">取消</button>
        <button id="c_save" class="primary">保存</button>
      </div>
    </div>`;
  $("#c_cancel").addEventListener("click", closeModal);
  $("#modal").addEventListener("click", (e) => { if (e.target.id === "modal") closeModal(); });
  $("#c_save").addEventListener("click", async () => {
    const body = {
      name: $("#c_name").value.trim() || null, role: $("#c_role").value.trim() || null,
      email: $("#c_email").value.trim() || null, level: $("#c_level").value.trim() || null,
      phone: $("#c_phone").value.trim() || null, whatsapp: $("#c_wa").value.trim() || null,
      wechat: $("#c_wechat").value.trim() || null,
      notes: $("#c_notes").value.trim() || null,
      is_primary: $("#c_pri").checked ? 1 : 0, is_fallback: $("#c_fb").checked ? 1 : 0,
      is_do_not_send: $("#c_dnd").checked ? 1 : 0,
    };
    try {
      if (edit) await patch(`/api/contacts/${k.id}`, body);
      else await post(`/api/customers/${currentId}/contacts`, body);
      toast("已保存", "ok"); closeModal(); selectCustomer(currentId);
    } catch (e) { toast("保存失败：" + e.message, "bad"); }
  });
}

/* ============================================================
 * 二、今日工作台
 * ============================================================ */
function taskRows(rows, fmt, emptyText) {
  if (!rows.length) return `<div class="faint">${emptyText}</div>`;
  return rows.slice(0, 40).map(fmt).join("") +
    (rows.length > 40 ? `<div class="faint">…另有 ${rows.length - 40} 项</div>` : "");
}
const openCust = (id) => `class="who" data-open="${id}"`;

// 「现在可发 WhatsApp」块的过滤状态（跨重渲染保留）
let waFilter = { inHours: true, waWindow: true };

async function openReplyReview(taskId) {
  const r = await guard(() => api(`/api/reply-review/tasks/${encodeURIComponent(taskId)}`));
  if (!r) return;
  const t = r.task || {}, e = r.reply_event || {};
  const recent = r.recent_events || [], openTasks = r.open_tasks || [];
  const inbound = r.email_inbound || null, analysis = r.email_analysis || null;
  const waAssist = r.whatsapp_assist || null;
  const waIdentity = r.whatsapp_identity || null, aiProvider = r.ai_provider || null;
  const opportunities = r.opportunities || [];
  const currentOpportunityId = t.opportunity_id || "";
  const opportunityOptions = `<option value="">客户级 / 未归属</option>${opportunities.map((o) => `<option value="${esc(o.id)}" ${o.id === currentOpportunityId ? "selected" : ""}>${esc(o.title || o.id)} · ${esc(o.stage || "")}${o.product_codes?.length ? ` · ${esc(o.product_codes.join(" / "))}` : ""}</option>`).join("")}`;
  const eventLabel = `${CH[e.channel] || e.channel || "消息"} · ${esc(e.occurred_at_bj || e.occurred_at_local || "时间未标准化")}`;
  const replyText = String(e.body || e.summary || e.subject || "（无文本正文）");
  const recentHtml = recent.map(x => `<div style="padding:7px 0;border-bottom:1px solid var(--line)">
      <div class="faint">${esc(x.occurred_at_bj || x.occurred_at_local || "")} · ${esc(CH[x.channel] || x.channel || "")} · ${x.direction === "in" ? "客户" : "我方"}</div>
      <div>${esc((x.subject ? x.subject + " · " : "") + String(x.body || x.summary || "").slice(0,180))}</div>
    </div>`).join("") || '<div class="faint">暂无近期往来</div>';
  const tasksHtml = openTasks.map(x => `<div style="padding:6px 0;border-bottom:1px solid var(--line)">
      <span class="pill">${esc(x.kind || "action")}</span> ${esc(x.action || "")}
      ${x.due_date ? `<span class="faint"> · ${esc(x.due_date)}</span>` : ""}
    </div>`).join("") || '<div class="faint">当前没有其他 open 待办</div>';
  const aiHtml = inbound ? `<div class="faint">Email inbound：${esc(inbound.id)}${analysis ? ` · AI ${esc(analysis.status || "")}${analysis.reply_outbox_id ? ` · 草稿 ${esc(analysis.reply_outbox_id)}` : ""}` : " · 尚未分析"}</div>` : "";
  const canEmailDraft = !!(r.capabilities && r.capabilities.can_generate_email_draft);
  const canWaSuggest = !!(r.capabilities && r.capabilities.can_generate_whatsapp_suggestion);
  const waRisks = waAssist ? parseList(waAssist.risk_flags || waAssist.risk_flags_json) : [];
  const waSafe = !!(waAssist && waAssist.status === "analyzed" && !waRisks.length && waAssist.suggested_message);
  const waAssistHtml = canWaSuggest ? `<div style="margin-top:12px;padding:12px;border:1px solid var(--line);border-radius:8px">
    <div class="row-flex"><h4 style="margin:0">WhatsApp 回复辅助</h4><span class="spacer"></span>
      <button id="rrWaSuggest" class="ghost" ${aiProvider && !aiProvider.configured ? "disabled" : ""}>${waAssist ? "刷新 WA 回复建议" : "生成 WA 回复建议"}</button></div>
    ${waIdentity ? `<div class="faint" style="margin-top:6px">身份：${waIdentity.identity_verified ? "已核验" : "未通过"} · 联系人 ${esc(waIdentity.contact_name || "—")} · 入站 ${esc(waIdentity.inbound_phone_e164 || "—")} · CRM ${esc(waIdentity.verified_phone_e164 || "—")}</div>
      ${waIdentity.blocking_reasons?.length ? `<div class="faint" style="margin-top:4px">阻止原因：${esc(waIdentity.blocking_reasons.join("；"))}</div>` : ""}` : ""}
    ${aiProvider && !aiProvider.configured ? `<div class="faint" style="margin-top:6px">AI Provider 当前未启用；请用“启动客户跟进系统.command”启动 CRM，或配置 EMAIL_AI_MODE。未启用时不会生成假建议。</div>` : ""}
    ${waAssist ? `<div class="faint" style="margin-top:6px">状态：${esc(waAssist.status || "")} · 置信度 ${waAssist.confidence == null ? "—" : esc(waAssist.confidence)}</div>
      ${waAssist.summary ? `<div style="margin-top:7px"><b>判断：</b>${esc(waAssist.summary)}</div>` : ""}
      ${waAssist.suggested_next_step ? `<div style="margin-top:5px"><b>建议下一步：</b>${esc(waAssist.suggested_next_step)}</div>` : ""}
      ${waRisks.length ? `<div class="faint" style="margin-top:6px">风险：${esc(waRisks.join("；"))}。存在风险时不能直接转为待审批草稿。</div>` : ""}
      ${waAssist.suggested_message ? `<textarea id="rrWaMessage" rows="5" style="margin-top:8px">${esc(waAssist.suggested_message)}</textarea>` : ""}
      ${waAssist.reply_outbox_id ? `<div class="faint" style="margin-top:6px">已创建 WhatsApp 待审批草稿：${esc(waAssist.reply_outbox_id)}</div>` : ""}
      ${waSafe && waIdentity?.identity_verified && !waAssist.reply_outbox_id ? `<div class="row-flex" style="margin-top:8px;gap:8px;flex-wrap:wrap">
        <label class="faint">计划发送时间（北京时间）</label><input id="rrWaSendAt" type="datetime-local" />
        <button id="rrWaDraft" class="primary">创建 WA 待审批草稿</button></div>` : ""}` : '<div class="faint" style="margin-top:6px">先生成建议；这里只做辅助，不会自动发送。</div>'}
  </div>` : "";

  $("#modal").className = "modal";
  $("#modal").innerHTML = `<div class="modal-card" style="max-width:920px">
    <div class="row-flex"><div><h3 style="margin-bottom:3px">处理客户新回复 · ${esc(t.customer_name || t.customer_id || "")}</h3>
      <div class="faint">${eventLabel} · 状态 ${esc(t.customer_status || "")}</div></div><span class="spacer"></span><button id="rrClose" class="ghost">关闭</button></div>
    <div style="margin-top:12px;padding:12px;border:1px solid var(--line);border-radius:8px">
      ${e.subject ? `<div><b>主题：</b>${esc(e.subject)}</div>` : ""}
      <div class="faint" style="margin-top:4px">${esc([e.contact_name,e.contact_email,e.contact_whatsapp,e.contact_phone].filter(Boolean).join(" · "))}</div>
      <div style="white-space:pre-wrap;margin-top:8px;max-height:220px;overflow:auto">${esc(replyText)}</div>
      ${aiHtml}
    </div>
    <div class="row-flex" style="align-items:flex-start;margin-top:12px;gap:12px">
    <div style="margin-top:12px;padding:12px;border:1px solid var(--line);border-radius:8px">
      <div class="row-flex" style="gap:8px;align-items:end;flex-wrap:wrap"><label style="flex:1;min-width:280px">商机归属<select id="rrOpportunity">${opportunityOptions}</select></label><button id="rrSaveOpportunity" class="ghost" ${t.status !== "open" ? "disabled" : ""}>保存归属</button></div>
      <div class="faint" style="margin-top:5px">没有可靠 Task/线程证据的 WhatsApp 回复默认保持客户级；这里只接受人工明确选择，不按产品关键词自动猜商机。</div>
    </div>
      <div style="flex:1;min-width:0"><h4>最近往来</h4><div style="max-height:250px;overflow:auto">${recentHtml}</div></div>
      <div style="flex:1;min-width:0"><h4>现有 open 待办</h4><div style="max-height:250px;overflow:auto">${tasksHtml}</div></div>
    </div>
    ${waAssistHtml}
    <div style="margin-top:14px;padding:12px;border:1px solid var(--line);border-radius:8px">
      <h4 style="margin-top:0">创建下一步</h4>
      <div class="row-flex" style="gap:8px;align-items:center;flex-wrap:wrap">
        <select id="rrKind"><option value="action">action</option><option value="follow_up">follow_up</option><option value="waiting">waiting</option></select>
        <input id="rrDue" type="datetime-local" />
        <input id="rrAction" style="flex:1;min-width:280px" placeholder="下一步，例如：准备并发送客户要求的 TDS" />
        <button id="rrCreateNext" class="primary">创建下一步</button>
      </div>
      <textarea id="rrNote" rows="2" style="margin-top:8px" placeholder="备注（可选）"></textarea>
    </div>
    <div class="modal-actions" style="justify-content:space-between;flex-wrap:wrap">
      <div class="row-flex" style="gap:8px;flex-wrap:wrap">
        <button id="rrOpenCustomer" class="ghost">打开客户详情</button>
        ${canEmailDraft ? '<button id="rrEmailDraft" class="ghost">生成 Email 回复草稿</button>' : ''}
      </div>
      <button id="rrNoReply" class="ghost">无需回复 · 完成</button>
    </div>
    <div class="faint">Email/WhatsApp 辅助都不会自动批准或发送。WhatsApp 建议只有在你明确选择发送时间并点击“创建 WA 待审批草稿”后，才进入原有审批链。</div>
  </div>`;

  $("#rrClose").addEventListener("click", closeModal);
  $("#rrOpenCustomer").addEventListener("click", () => { closeModal(); openCustomerFromAnywhere(t.customer_id, t.opportunity_id || null); });
  $("#rrSaveOpportunity")?.addEventListener("click", async () => {
    const opportunityId = $("#rrOpportunity").value || null;
    await guard(() => patch(`/api/reply-review/tasks/${encodeURIComponent(taskId)}/opportunity`, { opportunity_id: opportunityId }), opportunityId ? "回复已归属商机" : "回复已保留为客户级");
    await openReplyReview(taskId);
  });
  $("#rrNoReply").addEventListener("click", async () => {
    if (!confirm("确认这条客户回复无需继续回复，并完成该处理事项？")) return;
    await guard(() => post(`/api/reply-review/tasks/${encodeURIComponent(taskId)}/no-reply-needed`, {}), "已标记无需回复");
    closeModal(); await renderToday(); await loadStats();
  });
  $("#rrCreateNext").addEventListener("click", async () => {
    const action = $("#rrAction").value.trim();
    if (!action) { toast("请填写下一步 action", "bad"); return; }
    const rawDue = $("#rrDue").value.trim();
    const payload = {
      action,
      due_date: rawDue ? rawDue.replace("T", " ") : null,
      kind: $("#rrKind").value,
      priority: "A",
      note: $("#rrNote").value.trim() || null,
    };
    await guard(() => post(`/api/reply-review/tasks/${encodeURIComponent(taskId)}/next-task`, payload), "已创建下一步并完成回复处理");
    closeModal(); await renderToday(); await loadStats();
  });
  const waSuggestBtn = $("#rrWaSuggest");
  if (waSuggestBtn) waSuggestBtn.addEventListener("click", async () => {
    await guard(() => post(`/api/reply-review/tasks/${encodeURIComponent(taskId)}/whatsapp-suggest`, {}), "WhatsApp 回复建议已生成");
    await openReplyReview(taskId);
  });
  const waDraftBtn = $("#rrWaDraft");
  if (waDraftBtn) waDraftBtn.addEventListener("click", async () => {
    const message = $("#rrWaMessage")?.value.trim() || "";
    const rawTime = $("#rrWaSendAt")?.value.trim() || "";
    if (!message) { toast("WhatsApp 回复内容不能为空", "bad"); return; }
    if (!rawTime) { toast("请先选择北京时间发送时间", "bad"); return; }
    if (!confirm("确认把当前 WhatsApp 文本创建为待审批草稿？这一步不会发送。")) return;
    const out = await guard(() => post(`/api/reply-review/tasks/${encodeURIComponent(taskId)}/whatsapp-draft`, {
      message,
      send_at_beijing: rawTime.replace("T", " "),
      mode: "auto_send",
    }));
    toast(`已进入 WhatsApp 待审批：${out.outbox_id}`, "ok");
    await openReplyReview(taskId);
    await loadStats();
  });
  const emailBtn = $("#rrEmailDraft");
  if (emailBtn && inbound) emailBtn.addEventListener("click", async () => {
    const res = await guard(() => post(`/api/email-inbound/${encodeURIComponent(inbound.id)}/analyze`, { create_draft: true }));
    const a = res.analysis || {};
    if (a.reply_outbox_id) {
      toast(`已生成待审批草稿 ${a.reply_outbox_id}`, "ok");
    } else if (a.status === "needs_review" || a.status === "needs_human") {
      toast("AI 分析发现风险项，未自动生成草稿", "bad");
    } else {
      toast("分析完成，但未生成草稿；请查看分析结果", "ok");
    }
    await openReplyReview(taskId);
    await loadStats();
  });
}

function agentHumanWorkPresentation(x) {
  const text = String(x.next_action || "");
  if (/缺少.*时区|客户时区/.test(text)) return {
    work_type: "missing_timezone",
    work_title: "需要补充客户时区",
    work_instruction: "打开客户资料，补充国家/地区或明确时区，让系统可以计算当地工作时间。",
    stop_reason: "没有可靠时区时，系统不能安全计算发送窗口。",
    action_label: "打开客户补充",
  };
  if (/MX|邮箱|WhatsApp|联系方式|渠道/.test(text)) return {
    work_type: "verify_contact_channel",
    work_title: "需要人工确认可用联系方式",
    work_instruction: "核对官网/LinkedIn/名片等公开来源，确认一个真实可用的联系人或人工渠道。",
    stop_reason: "当前没有通过安全校验的自动触达渠道，系统不会猜邮箱或号码。",
    action_label: "打开客户核对",
  };
  if (/身份|归属|联系人|负责人/.test(text)) return {
    work_type: "verify_identity",
    work_title: "需要人工确认联系人 / 身份",
    work_instruction: "核对联系人是否属于该公司、角色是否正确，确认后再继续。",
    stop_reason: "联系人身份或角色无法唯一确认。",
    action_label: "打开客户核对",
  };
  return {
    work_type: "business_judgment",
    work_title: "需要人工判断",
    work_instruction: text || "打开客户查看资料并决定下一步。",
    stop_reason: "Agent 已推进到自动化安全边界。",
    action_label: "打开客户处理",
  };
}

function opportunityContextHtml(x) {
  const o = x && x.opportunity_context;
  if (!o) return "";
  const products = (o.product_codes || []).join(" / ");
  const productApp = [products, o.application || ""].filter(Boolean).join(" · ");
  const customerId = x.customer_id || "";
  const openAttrs = customerId && o.opportunity_id
    ? ` role="button" tabindex="0" data-open-opportunity="${esc(o.opportunity_id)}" data-opportunity-customer="${esc(customerId)}" title="打开并定位此商机"`
    : "";
  return `<span class="task-opportunity-context faint${openAttrs ? " clickable" : ""}"${openAttrs}><b>商机：</b>${esc(o.title || o.opportunity_id || "—")} · ${esc(o.stage_label || o.stage || "—")}${productApp ? ` · ${esc(productApp)}` : ""}</span>`;
}

function isInternalBusinessId(value) {
  return /^(?:FUP|TSK|PRO|PCO|EML|WAO|EVT|OPP|CON|CUS|GAT)-[A-Z0-9_-]+$/i.test(String(value || "").trim());
}

function agentActivityTitle(x) {
  const candidates = [x?.customer_name, x?.entity_label, x?.company_name];
  const readable = candidates.find((v) => v && !isInternalBusinessId(v));
  if (readable) return String(readable).trim();
  const entity = String(x?.entity || "").trim();
  const fallback = {
    email_followup_generation: "客户跟进分析",
    email_outbox: "待审批邮件",
    whatsapp_outbox: "WhatsApp 跟进",
    tasks: "客户跟进任务",
    task_gates: "客户开发门禁",
    email_reply_analysis: "客户回复分析",
    prospect_candidates: "潜客研究",
    prospect_contacts: "联系人研究",
    events: "客户时间线",
    quotes: "报价动作",
  }[entity];
  return fallback || "后台业务动作";
}

function agentActivitySubtitle(x) {
  const entity = String(x?.entity || "").trim();
  if (entity === "email_followup_generation") return "客户跟进分析";
  if (entity === "email_outbox") return "邮件草稿";
  const subtitle = String(x?.entity_subtitle || "").trim();
  return isInternalBusinessId(subtitle) ? "" : subtitle.replace(/\s*·?\s*来源待办\s+TSK-[A-Z0-9_-]+/ig, "").trim();
}

function agentActivitySummary(x) {
  const entity = String(x?.entity || "").trim();
  const summary = String(x?.summary || "").trim();
  if (entity === "email_followup_generation" && /^半自动跟进待办\s+TSK-/i.test(summary)) {
    return "已生成半自动跟进分析，等待形成待审批草稿";
  }
  return summary || "已完成后台业务处理";
}

function humanWorkCardHtml(x, source = "task") {
  const p = source === "agent" ? agentHumanWorkPresentation(x) : x;
  const customer = x.customer_name || x.company_name || x.customer_id || x.source_ref || x.task_id || "—";
  const workType = p.work_type || "business_judgment";
  const isAiQuestion = source === "task" && x.task_id && (x.action === "回答 AI 邮件起草所需业务问题" || String(x.note || "").includes("【AI人工澄清】"));
  const title = isAiQuestion ? "AI 起草等待回答" : (p.work_title || "需要人工处理");
  const instruction = isAiQuestion ? "点击「回答 AI」，确认客户报价与认证等业务事实。无需返回客户页寻找输入框。" : (p.work_instruction || x.action || x.next_action || "打开客户查看并处理。");
  const stopReason = isAiQuestion ? "AI 已暂停该邮件编写；收到明确回答后将自动续写，仍需人工审批。" : (p.stop_reason || "历史任务未保存具体停止原因，请查看任务记录。");
  const channels = (p.channel_options || []).map(v => `<span class="pill">${esc(v)}</span>`).join("");
  const linkedinUrl = p.linkedin_url || x.linkedin_url || "";
  const websiteUrl = p.website_url || x.website_url || "";
  const suggestedMessage = p.suggested_message || x.suggested_message || "";
  const connectionNote = p.connection_note || x.connection_note || "";
  const postAcceptMessage = p.post_accept_message || x.post_accept_message || suggestedMessage;
  const messageSource = p.message_source || x.message_source || "";
  const resources = [
    linkedinUrl ? `<div class="human-work-resource"><a class="mini external" href="${esc(linkedinUrl)}" target="_blank" rel="noopener noreferrer">打开 LinkedIn 主页 ↗</a><span class="human-work-url">${esc(linkedinUrl)}</span></div>` : "",
    websiteUrl ? `<div class="human-work-resource"><a class="mini external" href="${esc(websiteUrl)}" target="_blank" rel="noopener noreferrer">打开客户官网 ↗</a><span class="human-work-url">${esc(websiteUrl)}</span></div>` : "",
  ].filter(Boolean).join("");
  let action = "";
  if (isAiQuestion) {
    action = '<button type="button" class="mini primary" data-ai-clarification-task="' + esc(x.task_id) + '">回答 AI</button>';
  } else   if (source === "task" && p.action_kind === "p1_verify" && x.task_id) {
    action = `<button class="mini primary" data-p1verify="${esc(x.task_id)}">${esc(p.action_label || "核验发送结果")}</button>`;
  } else if (source === "task" && x.customer_id) {
    action = `<button class="mini primary" data-task-worker-open="${esc(x.customer_id)}"${x.opportunity_context?.opportunity_id ? ` data-task-worker-opportunity="${esc(x.opportunity_context.opportunity_id)}"` : ""}>${esc(x.opportunity_context?.opportunity_id ? "打开商机" : (p.action_label || "打开客户处理"))}</button>`;
  } else if (source === "agent" && x.customer_id) {
    action = `<button class="mini primary" data-agent-open="${esc(x.customer_id)}"${x.opportunity_context?.opportunity_id ? ` data-agent-opportunity="${esc(x.opportunity_context.opportunity_id)}"` : ""}>${esc(x.opportunity_context?.opportunity_id ? "打开商机" : (p.action_label || "打开客户处理"))}</button>`;
  }
  const technical = source === "task"
    ? `${x.task_id || x.id || ""} · ${x.category || ""} · ${x.action || ""}`
    : `${x.source_ref || ""} · ${x.next_action || ""}`;
  return `<div class="human-work-card ${esc(isAiQuestion ? "ai_clarification" : workType)}">
    <div class="human-work-top"><span class="human-work-type">${esc(title)}</span><b>${esc(customer)}</b><span class="spacer"></span>${action}</div>
    ${opportunityContextHtml(x)}
    <div class="human-work-now"><b>现在做：</b>${esc(instruction)}</div>
    <div class="human-work-why"><b>为什么停下：</b>${esc(stopReason)}</div>
    ${p.stop_details ? `<div class="human-work-why">
      ${p.stop_details.ai_reason ? '<div><b>AI 判断理由：</b>'+esc(p.stop_details.ai_reason)+'</div>' : ""}
      ${p.stop_details.reviewed_at ? '<div class="faint">研究时间：'+esc(p.stop_details.reviewed_at)+'</div>' : ""}
      ${p.stop_details.legacy_record && !p.stop_details.ai_reason ? '<div class="faint">历史记录未完整保存 AI 理由，以下为已保存证据。</div>' : ""}
      <details class="human-work-tech"><summary>查看停止依据</summary>
        ${[["AI 引用证据",p.stop_details.ai_evidence],["官网研究记录",p.stop_details.official_evidence]].map(([label,rows])=>(rows||[]).map(e=>'<div><b>'+esc(label)+'</b> · '+esc(e.source_url)+'<div>'+esc(e.excerpt)+'</div></div>').join("")).join("") || '<div class="faint">没有保存可展示的完整证据。</div>'}
      </details>
    </div>` : ""}

    ${resources ? `<div class="human-work-resources">${resources}</div>` : ""}
    ${workType === "manual_linkedin" && connectionNote ? `<div class="human-work-message"><div class="human-work-message-head"><b>未连接：连接邀请备注：</b>${messageSource ? `<span class="human-work-ai-source">AI · ${esc(messageSource)}</span>` : ""}</div><span>${esc(connectionNote)}</span></div>` : ""}
    ${workType === "manual_linkedin_check" && postAcceptMessage ? `<div class="human-work-message"><div class="human-work-message-head"><b>若已接受：发送此消息：</b>${messageSource ? `<span class="human-work-ai-source">AI · ${esc(messageSource)}</span>` : ""}</div><span>${esc(postAcceptMessage)}</span></div>` : ""}
    ${workType === "manual_linkedin" && postAcceptMessage ? `<div class="human-work-message"><div class="human-work-message-head"><b>通过好友后消息：</b>${messageSource ? `<span class="human-work-ai-source">AI · ${esc(messageSource)}</span>` : ""}</div><span>${esc(postAcceptMessage)}</span></div>` : ((!['manual_linkedin','manual_linkedin_check'].includes(workType) && suggestedMessage) ? `<div class="human-work-message"><div class="human-work-message-head"><b>建议发送：</b>${messageSource ? `<span class="human-work-ai-source">AI · ${esc(messageSource)}</span>` : ""}</div><span>${esc(suggestedMessage)}</span></div>` : "")}
    ${channels ? `<div class="human-work-channels">${channels}</div>` : ""}
    <details class="human-work-tech"><summary>技术详情</summary><div>${esc(technical)}</div></details>
  </div>`;
}


function supplySloSuggestedLane(slo) {
  const planner = slo?.recovery_plan || {};
  const execution = slo?.recovery_execution || {};
  const effective = execution.overlay || {};
  const blockedReasons = {
    research_cap_or_backlog_blocked: "Research 已达到 hard cap 或没有可执行 Research backlog",
    research_quality_cap_blocks_discovery: "今日研究 hard cap 已到，禁止继续 Discovery；等待下个容量窗口",
    research_quality_cap_blocks_research: "今日研究 hard cap 已到，等待下个容量窗口",
    research_quality_cap_waiting: "今日研究 hard cap 已到，等待下个容量窗口；不继续 Discovery",
    discovery_backlog_hard_cap: "Discovery backlog 已达到 hard cap",
    protected_closest_to_value_lane: "当前优先处理更接近成交的 Promotion / First Touch",
    daily_acquisition_policy_disabled: "Daily Acquisition Policy 已关闭",
    system_unhealthy: "Worker / Orchestrator 当前不健康",
    research_lane_kept_closer_to_value: "当前 Research 比新增 Discovery 更接近业务价值",
  };
  const nextActionLabels = {
    wait_until_next_capacity_window: "等待下个容量窗口",
    wait_for_research_inventory: "等待可执行的研究库存",
    wait_for_discovery_buffer_capacity: "等待现有候选库存被消化",
    research: "研究现有候选",
    discovery: "发现新潜客",
    promotion: "晋升合格潜客",
    first_touch_draft: "准备首触达草稿",
  };
  if (execution.enabled && effective.next_action === "wait_until_next_capacity_window") {
    const blocked = blockedReasons[String(effective.reason || "")] || "今日研究容量已用尽";
    return {
      key: "research_quality_cap_waiting",
      label: "等待下个容量窗口",
      detail: "当前没有可安全执行的 Recovery Lane；" + blocked + "。不继续堆 raw prospect，也不突破每日研究上限。",
      stage: "HOLD",
      advisoryOnly: false,
    };
  }
  if (planner.action_label) {
    if (
      execution.enabled
      && ["research","discovery"].includes(String(planner.recommended_lane || ""))
      && !effective.selected_lane
    ) {
      const blocked = blockedReasons[String(effective.reason || "")] || String(effective.reason || "当前安全边界阻止执行");
      return {
        key: String(planner.recommended_action || planner.recovery_stage || "planner"),
        label: "暂不执行 · " + String(planner.action_label),
        detail: String(planner.reason || "") + "；执行边界：" + blocked
          + (effective.next_action && effective.next_action !== "none"
            ? "；下一步：" + String(nextActionLabels[String(effective.next_action)] || effective.next_action)
            : ""),
        stage: String(planner.recovery_stage || ""),
        advisoryOnly: false,
      };
    }
    return {
      key: String(planner.recommended_action || planner.recovery_stage || "planner"),
      label: String(planner.action_label),
      detail: String(planner.reason || ""),
      stage: String(planner.recovery_stage || ""),
      advisoryOnly: planner.mode === "advisory_only",
    };
  }
  const key = String(slo?.primary_deficit || "");
  const map = {
    development_ready: ["Research / Contact Evidence", "优先把现有 Buyer ICP 补到真正可开发，而不是继续堆 raw candidate。"],
    buyer_icp: ["Research", "Buyer ICP 供给落后，先消化现有 Research backlog。"],
    application_ready: ["HQ-03 Evidence", "优先补产品 / 应用证据。"],
    development_ready_buffer: ["Research / Contact Evidence", "可开发库存低于安全线，优先补证据和联系人。"],
    buyer_evidence_buffer: ["Research / HQ-03", "Buyer Evidence 库存不足，优先研究已有候选。"],
    research_ready_buffer: ["Discovery", "Research-ready 库存低于安全线，需要补充可研究候选。"],
    discovery_backlog_buffer: ["Discovery", "Discovery Buffer 低于安全线，需要补充候选。"],
    researched: ["Research", "今日研究进度落后。"],
    discovered: ["Discovery", "今日发现进度落后且库存不足。"],
  };
  if (map[key]) return { key, label: map[key][0], detail: map[key][1] };
  const buyerEvidence = Number(slo?.inventory?.buyer_evidence || 0);
  const buyerTarget = Number(slo?.buffer_status?.buyer_evidence?.target || 0);
  if (buyerEvidence > buyerTarget) {
    return { key: "inventory", label: "Research / Evidence", detail: "当前原始潜客库存充足，优先消化 Buyer Evidence backlog。" };
  }
  return { key: "maintain", label: "维持当前节奏", detail: "当前没有 Supply 缺口，继续按现有 Daily Acquisition 节奏运行。" };
}

function sourceRoiMaturationHtml(model) {
  if (!model || model.available === false) {
    return "<div class='source-roi-section unavailable'><div class='source-roi-head'><div><b>Source Portfolio / ROI Maturation</b><small>Production Observation 尚未可用</small></div></div></div>";
  }
  const summary = model.summary || {};
  const sources = Array.isArray(model.sources) ? model.sources : [];
  const active = sources.filter(row => String(row.portfolio_tier || "") !== "P4_DEPRIORITIZE");
  const deprioritized = sources.filter(row => String(row.portfolio_tier || "") === "P4_DEPRIORITIZE");
  const maxObservedDays = sources.reduce((max,row) => Math.max(max,Number(row.observed_days || 0)),0);
  const ds07Unlocked = Boolean(summary.ds07_scaled_allocation_unlocked_by_observation);
  const tierLabel = tier => ({
    P0_SCALE_GATE: "P0 · Scale Gate",
    P1_BOUNDED_PRIORITY: "P1 · 优先",
    P2_BOUNDED_STANDARD: "P2 · 标准",
    P3_LOW_EFFICIENCY: "P3 · 低效率",
    P3_RESEARCH_CONTACTS: "P3 · 补联系人",
    P3_OBSERVE: "P3 · 观察",
    P4_DEPRIORITIZE: "P4 · 降优先",
  }[String(tier || "")] || String(tier || "未分层"));
  const maturityLabel = stage => ({
    insufficient_data: "样本不足",
    early_comparison: "Early Comparison",
    mature_roi: "Mature ROI",
  }[String(stage || "")] || String(stage || "样本不足"));
  const deltaText = row => {
    if (row.baseline_only) return "Baseline · 等待第 2 个真实观测日";
    const delta = row.change_from_previous_observed_day || {};
    const items = [
      ["D",delta.discovered],["Buyer",delta.buyer_icp],["App",delta.application_ready],
      ["Contact",delta.contactable],["Promoted",delta.promoted],["Reply",delta.replied],
    ].filter(([,value]) => value !== null && value !== undefined && Number(value) !== 0)
      .map(([label,value]) => label + " " + (Number(value) > 0 ? "+" : "") + Number(value));
    return items.length ? "最近观测 Δ " + items.join(" · ") : "最近观测无变化";
  };
  const gate = (row,key,label) => {
    const item = (row.maturity_threshold_progress || {})[key] || {};
    const actual = Number(item.actual || 0);
    const required = Number(item.required || 0);
    const percent = Math.max(0,Math.min(100,Math.round(Number(item.progress || 0) * 100)));
    return "<div class='source-roi-gate " + (item.met ? "done" : "") + "'>"
      + "<span>" + esc(label) + "</span><b>" + actual + "<em>/ " + required + "</em></b>"
      + "<div class='source-roi-gate-bar'><i style='width:" + percent + "%'></i></div></div>";
  };
  const sourceRow = row => {
    const latest = row.latest || {};
    const tier = String(row.portfolio_tier || "");
    const tierClass = (tier.split("_")[0] || "p3").toLowerCase();
    const sourceName = String(row.source_name || row.source_id || "Source");
    const funnel = [
      ["D",latest.discovered],["Buyer",latest.buyer_icp],["App",latest.application_ready],
      ["Contact",latest.contactable],["Q",latest.qualified],["Promoted",latest.promoted],["Reply",latest.replied],
    ].map(([label,value]) => "<span><b>" + Number(value || 0) + "</b><em>" + esc(label) + "</em></span>").join("");
    return "<div class='source-roi-row'>"
      + "<div class='source-roi-source'><b title='" + esc(sourceName) + "'>" + esc(sourceName) + "</b>"
      + "<small>" + esc(row.source_id || "") + " · " + Number(row.observed_days || 0) + " 个观测日</small>"
      + "<small class='source-roi-delta'>" + esc(deltaText(row)) + "</small></div>"
      + "<div class='source-roi-tier'><span class='" + tierClass + "'>" + esc(tierLabel(tier)) + "</span><small>" + esc(maturityLabel(row.maturity_stage)) + "</small></div>"
      + "<div class='source-roi-funnel'>" + funnel + "</div>"
      + "<div class='source-roi-gates'>"
      + gate(row,"discovered","D") + gate(row,"qualified","Q") + gate(row,"promoted","Promoted") + gate(row,"real_replies","Reply")
      + "</div></div>";
  };
  const activeHtml = active.length
    ? active.map(sourceRow).join("")
    : "<div class='source-roi-empty'>暂无 P1–P3 Source。</div>";
  const p4Html = deprioritized.length
    ? "<details class='source-roi-p4'><summary>P4 · 暂不参与 Runtime 推荐 <b>" + deprioritized.length + "</b> 个</summary><div class='source-roi-list'>" + deprioritized.map(sourceRow).join("") + "</div></details>"
    : "";
  return "<div class='source-roi-section'>"
    + "<div class='source-roi-head'><div><b>Source Portfolio / ROI Maturation</b><small>30-Day Production Observation · 当前最大 " + maxObservedDays + " 个真实观测日</small></div>"
    + "<span>成熟门槛：100 D / 30 Q / 15 Promoted / 1 Reply</span></div>"
    + "<div class='source-roi-summary'>"
    + "<div><span>已观察 Source</span><b>" + Number(summary.observed_sources || sources.length) + "</b><small>enabled portfolio</small></div>"
    + "<div><span>Early Comparison</span><b>" + Number(summary.early_comparison_sources || 0) + "</b><small>≥10 discovered</small></div>"
    + "<div><span>Mature ROI</span><b>" + Number(summary.mature_sources || 0) + "</b><small>达到全部成熟门槛</small></div>"
    + "<div class='" + (ds07Unlocked ? "unlocked" : "locked") + "'><span>DS-07</span><b>" + (ds07Unlocked ? "可进入下一 Gate" : "锁定") + "</b><small>" + (ds07Unlocked ? "继续检查 3-window stability" : "等待 Mature ROI") + "</small></div>"
    + "</div>"
    + "<div class='source-roi-table-head'><span>Source</span><span>Tier</span><span>生产漏斗</span><span>Mature ROI Gate</span></div>"
    + "<div class='source-roi-list'>" + activeHtml + "</div>"
    + p4Html
    + "<div class='source-roi-note'>首次观测只记 baseline，不计作“今日新增”；达到 Mature ROI 后仍需通过 3-window Outcome Stability，才可能进入 scaled allocation。</div>"
    + "</div>";
}

function supplySloCardHtml(slo) {
  if (!slo) return "<section class='today-supply-card unavailable' id='todaySupplySloCard'><div class='today-supply-head'><div><div class='today-focus-eyebrow'>SUPPLY SLO</div><h3>自动获客供给 SLO</h3></div><span class='pill warn'>暂不可用</span></div><div class='faint'>SLO-01 Read Model 尚未由当前常驻服务加载；不会影响现有 Daily Acquisition。</div></section>";
  const state = String(slo.state || "UNKNOWN").toUpperCase();
  const stateLabels = { HEALTHY: "健康", AT_RISK: "有风险", DEFICIT: "供给缺口", DEGRADED: "降级", PAUSED: "已暂停", RECOVERED: "已恢复" };
  const stateReasonLabels = {
    quality_conversion_stalled: "研究容量已用尽，但合格潜客、晋升和首触达产出仍为零",
    final_target_miss: "今日最终目标未完成",
    buffer_below_floor: "供给库存低于安全线",
    pacing_below_target: "当前进度低于目标",
    supply_on_track: "供给按计划运行",
  };
  const stateClass = { HEALTHY: "healthy", AT_RISK: "risk", DEFICIT: "deficit", DEGRADED: "degraded", PAUSED: "paused", RECOVERED: "healthy" }[state] || "paused";
  const daily = slo.metrics?.daily_acquisition || {};
  const quality = slo.metrics?.quality_supply || {};
  const dailyTargets = slo.targets?.daily_acquisition || {};
  const qualityTargets = slo.targets?.quality_supply || {};
  const forecastMetrics = slo.forecast?.metrics || {};
  const metricRows = [
    ["新候选", "discovered", Number(daily.discovered || 0), Number(dailyTargets.discovered || 0)],
    ["完成研究", "researched", Number(daily.researched || 0), Number(dailyTargets.researched || 0)],
    ["Buyer ICP", "buyer_icp", Number(quality.buyer_icp || 0), Number(qualityTargets.buyer_icp || 0)],
    ["Application Ready", "application_ready", Number(quality.application_ready || 0), Number(qualityTargets.application_ready || 0)],
    ["可开发", "development_ready", Number(quality.development_ready || 0), Number(qualityTargets.development_ready || 0)],
  ];
  const metricHtml = metricRows.map(([label,key,actual,target]) => {
    const row = forecastMetrics[key] || {};
    const ratio = target > 0 ? Math.min(100, Math.round(actual / target * 100)) : 100;
    const inventorySatisfied = Boolean(row.satisfied_by_inventory);
    const done = actual >= target || inventorySatisfied;
    const note = inventorySatisfied
      ? "库存 " + Number(row.inventory_current || 0) + " / target " + Number(row.inventory_target || 0) + "，无需为凑数继续发现"
      : (done ? "目标已达" : "缺口 " + Math.max(0,target-actual));
    return "<div class='today-supply-metric " + (done ? "done" : "") + "'><span>" + esc(label) + "</span><b>" + actual + "<em>/ " + target + "</em></b><div class='today-supply-progress'><i style='width:" + ratio + "%'></i></div><small>" + esc(note) + "</small></div>";
  }).join("");
  const inv = slo.inventory || {};
  const buffers = slo.buffer_status || {};
  const bufferRows = [["候选库存","discovery_backlog"],["Research 库存","research_ready"],["Buyer 证据池","buyer_evidence"],["可开发库存","development_ready"]];
  const bufferHtml = bufferRows.map(([label,key]) => {
    const row = buffers[key] || {};
    const current = Number(inv[key] || 0);
    const floor = Number(row.floor || 0);
    const target = Number(row.target || 0);
    return "<div class='today-supply-buffer " + (row.below_floor ? "low" : "") + "'><span>" + esc(label) + "</span><b>" + current + "</b><small>floor " + floor + " · target " + target + "</small></div>";
  }).join("");
  const gapLabels = {
    development_ready: "可开发潜客", buyer_icp: "Buyer ICP", application_ready: "Application Ready",
    development_ready_buffer: "可开发库存", buyer_evidence_buffer: "Buyer 证据池",
    research_ready_buffer: "Research 库存", discovery_backlog_buffer: "候选库存",
    researched: "今日 Research", discovered: "今日 Discovery",
  };
  const primary = String(slo.primary_deficit || "");
  const gapText = primary ? (gapLabels[primary] || primary) : "当前无 Supply 缺口";
  const suggestion = supplySloSuggestedLane(slo);
  const cp = slo.checkpoint || {};
  const nextCp = cp.next || {};
  const health = slo.system_health || {};
  const paths = slo.source_paths || {};
  const recovery = slo.recovery_plan || {};
  const recoveryExecution = slo.recovery_execution || {};
  const supplyAlerts = slo.alerts || {};
  const supplyAlertCounts = supplyAlerts.counts || {};
  const history = slo.history || {};
  const discovery7 = history.discovery_slo || {};
  const research7 = history.research_slo || {};
  const buyer7 = history.buyer_icp_supply || {};
  const development7 = history.development_ready || {};
  const autoRecovery7 = history.auto_recovery || {};
  const historyCoverage = Number(history.observed_days || 0) + "/" + Number(history.window_days || 7) + " 天";
  const autoRecoveryText = autoRecovery7.available
    ? Math.round(Number(autoRecovery7.rate || 0) * 100) + "% (" + Number(autoRecovery7.automatic || 0) + "/" + Number(autoRecovery7.completed || 0) + ")"
    : "暂无已完成恢复事件";
  const historyComplete = Boolean(history.coverage_complete);
  const historyStatus = historyComplete ? "完整 7 天窗口" : "样本积累中";
  const historyCell = (label, value, detail, achieved, available = true) =>
    "<div class='today-supply-history-cell " + (!available ? "pending" : (achieved ? "done" : (historyComplete ? "miss" : "pending"))) + "'><span>" + esc(label) + "</span><b>" + esc(value) + "</b><small>" + esc(detail) + "</small></div>";
  const historyHtml = "<div class='today-supply-history'>"
    + "<div class='today-supply-history-head'><span><b>7-Day SLO</b> · " + esc(historyStatus) + " · 已观测 " + esc(historyCoverage) + "</span><small>只统计 SLO-06 上线后真实持久化数据，不补造过去历史。</small></div>"
    + "<div class='today-supply-history-grid'>"
    + historyCell("Discovery SLO", Number(discovery7.met_days || 0) + "/" + Number(discovery7.required_days || 6) + " 天", "目标 ≥6/7", Boolean(discovery7.achieved), Number(history.observed_days || 0) > 0)
    + historyCell("Research SLO", Number(research7.met_days || 0) + "/" + Number(research7.required_days || 6) + " 天", "目标 ≥6/7", Boolean(research7.achieved), Number(history.observed_days || 0) > 0)
    + historyCell("Buyer ICP", Number(buyer7.actual || 0) + "/" + Number(buyer7.target || 15), "7 天目标 ≥15", Boolean(buyer7.achieved), Number(history.observed_days || 0) > 0)
    + historyCell("Development Ready", Number(development7.actual || 0) + "/" + Number(development7.target || 5), "7 天目标 ≥5", Boolean(development7.achieved), Number(history.observed_days || 0) > 0)
    + historyCell("Auto Recovery", autoRecovery7.available ? Math.round(Number(autoRecovery7.rate || 0) * 100) + "%" : "—", autoRecovery7.available ? Number(autoRecovery7.automatic || 0) + "/" + Number(autoRecovery7.completed || 0) + " deficit episode 无需人工" : "等待真实恢复事件", Boolean(autoRecovery7.achieved), Boolean(autoRecovery7.available))
    + historyCell("Supply Incidents", String(Number(history.supply_incident_count || 0)), "需人工 " + Number(history.manual_intervention_count || 0) + " 次", Number(history.manual_intervention_count || 0) === 0, Number(history.observed_days || 0) > 0)
    + "</div></div>";
  const trendReview = slo.trend_review || {};
  const persistent = trendReview.persistent_deficit || {};
  const policyReview = trendReview.policy_review || {};
  const policyGate = slo.policy_gate || {};
  const gateLabels = {locked:"策略锁定",human_review:"等待人工复核",hold:"维持当前策略"};
  const trendLabels = {insufficient_history:"样本积累中",improving:"改善中",stable:"稳定",worsening:"恶化"};
  const persistentText = persistent.available && persistent.primary ? (gapLabels[persistent.primary] || persistent.primary) + " · " + Number(persistent.days || 0) + "/" + Number(trendReview.observed_days || 0) + " 天" : "尚无结构性缺口结论";
  const trendHtml = "<div class='today-supply-trend'><div><span>Supply Trend</span><b>" + esc(trendLabels[trendReview.trend] || "样本积累中") + "</b><small>至少 3 个真实观测日才判断趋势</small></div>" + "<div><span>Persistent Deficit</span><b>" + esc(persistentText) + "</b><small>不会因单日缺口自动调整策略</small></div>" + "<div><span>Policy Decision Gate</span><b>" + esc(gateLabels[policyGate.gate] || "策略锁定") + "</b><small>" + esc(policyGate.reason || policyReview.recommendation || "继续积累真实观测数据。") + "</small></div></div>";
  const sourceRoiHtml = sourceRoiMaturationHtml(slo.source_roi_maturation || {});
  const recoveryExecutable = Boolean(recoveryExecution.enabled && recoveryExecution.overlay?.selected_lane);
  const recoveryStatusLabel = !recoveryExecution.enabled
    ? (recovery.mode === "advisory_only" ? "Advisory Only" : "未启用")
    : (recoveryExecutable ? "Enabled · Lane Ready" : "Enabled · Guarded / Waiting");
  const sourceRecovery = recovery.source_recovery || {};
  const sourceText = recovery.version
    ? Number(sourceRecovery.eligible_count || 0) + "/" + Number(sourceRecovery.enabled_count || 0) + " Source 当前可用"
      + (Number(sourceRecovery.cooldown_count || 0) ? " · cooldown " + Number(sourceRecovery.cooldown_count || 0) : "")
      + (sourceRecovery.selected_source_id ? " · next " + String(sourceRecovery.selected_source_id) : "")
    : Number(paths.healthy_source_count || 0) + "/" + Number(paths.enabled_source_count || 0) + " Source 可用";
  const checkpointText = nextCp.time ? String(nextCp.time) + " · 目标进度 " + Math.round(Number(nextCp.ratio || 0) * 100) + "%" : (cp.final_checkpoint_reached ? "今日最终 Checkpoint 已到" : "暂无下一 Checkpoint");
  const forecastLag = (slo.forecast?.lagging || []).map(x => gapLabels[x] || x);
  const healthText = health.healthy === false ? "异常：" + ((health.reasons || []).join("；") || "系统健康状态异常") : "Worker / Orchestrator 健康";
  return "<section class='today-supply-card " + stateClass + "' id='todaySupplySloCard'>"
    + "<div class='today-supply-head'><div><div class='today-focus-eyebrow'>SUPPLY SLO · SLO-09</div><h3>自动获客供给 SLO</h3><div class='faint'>" + esc(slo.business_date || "") + " · 北京时间 · SLO-09 增加 Quality Transition Ledger；旧候选只做 baseline，之后 Buyer ICP / Application Ready / Development Ready 按真实状态转移计入每日产出。</div></div><span class='today-supply-state " + stateClass + "'>" + esc(stateLabels[state] || state) + "</span></div>"
    + "<div class='today-supply-metrics'>" + metricHtml + "</div>"
    + "<div class='today-supply-buffer-grid'>" + bufferHtml + "</div>"
    + "<div class='today-supply-decision-grid'>"
    + "<div class='today-supply-decision'><span>当前缺口</span><b>" + esc(gapText) + "</b><small>" + (forecastLag.length ? "当前落后：" + esc(forecastLag.join(" / ")) : esc(stateReasonLabels[String(slo.state_reason || "")] || slo.state_reason || "供给按计划运行")) + "</small></div>"
    + "<div class='today-supply-decision'><span>下一个 Recovery Lane</span><b>" + esc((suggestion.stage ? suggestion.stage + " · " : "") + suggestion.label) + "</b><small>" + esc(suggestion.detail) + (recoveryExecutable ? " · 将由现有 Daily Acquisition 在安全边界内执行。" : (recoveryExecution.enabled ? " · 当前不会执行，等待安全边界解除或下一周期重算。" : " · 当前只读。")) + "</small></div>"
    + "<div class='today-supply-decision'><span>下次 Checkpoint</span><b>" + esc(checkpointText) + "</b><small>" + esc(cp.current_time || "") + "</small></div>"
    + "<div class='today-supply-decision'><span>Worker / Source</span><b>" + esc(healthText) + "</b><small>" + esc(sourceText) + " · Web Search fallback " + (paths.web_search_fallback_available ? "保留" : "不可用") + "</small></div>"
    + "</div>"
    + historyHtml
    + trendHtml
    + sourceRoiHtml
    + "<div class='today-supply-foot'><span><b>Supply Alerts</b> · P1 <b>" + Number(supplyAlertCounts.P1 || 0) + "</b> · P2 <b>" + Number(supplyAlertCounts.P2 || 0) + "</b> · 需人工 <b>" + Number(supplyAlertCounts.requires_human || 0) + "</b> · iPhone <b>" + Number(supplyAlertCounts.iphone_push || 0) + "</b></span><span>Purchase Verified 今日 <b>" + Number(quality.purchase_verified || 0) + "</b></span><span>Recovery Controller：<b>" + esc(recoveryStatusLabel) + "</b></span></div>"
    + "</section>";
}

function dailyAcquisitionCardHtml(da) {
  if (!da) return `<section class="today-acquisition-card unavailable"><div class="today-acquisition-head"><div><div class="today-focus-eyebrow">ACQUISITION</div><h3>主动获客漏斗</h3></div><span class="pill warn">暂不可用</span></div><div class="faint">主动获客状态暂时无法读取；不影响 Today 里的客户回复、待办和审批工作。</div></section>`;
  const policy = da.policy || {};
  const metrics = da.metrics || {};
  const systemActivity = da.system_activity_metrics || {};
  const deficits = da.deficits || {};
  const decision = da.decision || {};
  const inventory = da.inventory || {};
  const capacity = da.acquisition_capacity || {};
  const slots = capacity.usable_slots || {};
  const budget = da.approval_budget || {};
  const budgetCounts = budget.counts || {};
  const budgetCaps = budget.caps || {};
  const steps = [
    ["发现", "discovered", "daily_discovered_target"],
    ["研究", "researched", "daily_researched_target"],
    ["合格", "qualified", "daily_qualified_target"],
    ["入 CRM", "promoted", "daily_promoted_target"],
    ["首触达草稿", "first_touch_drafts", null],
  ];
  const stopLabels = {
    high_priority_business_backlog: "优先处理现有客户 / 商机",
    approval_cap_reached: "待审批容量已满",
    approval_capacity_reserved: "审批容量已为现有业务预留",
    discovery_backlog_full: "潜客库存已达上限",
    research_backlog_full: "研究库存已达上限",
    research_quality_cap_reached: "今日研究安全上限已达",
    promotion_backlog_full: "可入库候选库存已达上限",
    quality_below_threshold: "当前候选质量不足",
    source_exhausted: "当前来源暂时没有可补充对象",
    outside_acquisition_policy: "主动获客策略已暂停",
    system_health_degraded: "系统健康状态阻止主动获客",
  };
  const actionLabels = {
    discover: "继续发现潜客",
    research: "继续研究候选",
    promote: "推进合格候选入 CRM",
    prepare_first_touch: "准备首触达待审批草稿",
    none: "当前不执行新客动作",
  };
  const enabled = da.execution_enabled !== false;
  const mode = String(decision.mode || "unknown");
  const stateClass = !enabled ? "disabled" : (mode === "paused" ? "paused" : (mode === "completed" ? "done" : "active"));
  const stateLabel = !enabled ? "已关闭" : (mode === "paused" ? "已暂停" : (mode === "completed" ? "今日完成" : "运行中"));
  const stopCode = String(decision.stop_reason || "");
  const reasonText = stopCode ? (stopLabels[stopCode] || stopCode) : (mode === "completed" ? "今日目标已完成" : (actionLabels[decision.would_action] || "按当前缺口继续"));
  const nextText = actionLabels[decision.would_action] || decision.would_action || "—";
  return `<section class="today-acquisition-card ${stateClass}" id="todayAcquisitionCard">
    <div class="today-acquisition-head">
      <div><div class="today-focus-eyebrow">ACQUISITION</div><h3>自动获客漏斗</h3><div class="faint">${esc(da.business_date || "")} · 主漏斗只统计 Daily Acquisition Agent 自己完成的动作，不混入手工/API活动。</div></div>
      <span class="pill ${stateClass === "active" ? "ok" : (stateClass === "paused" ? "warn" : "info")}">${esc(stateLabel)}</span>
    </div>
    <div class="today-acquisition-funnel">
      ${steps.map(([label, actualKey, targetKey]) => {
        const actual = Number(metrics[actualKey] || 0);
        if (actualKey === "first_touch_drafts") {
          const executable = Number(inventory.first_touch_executable_backlog || 0);
          const note = `无每日上限 · 当前可执行 ${executable}`;
          return `<div class="today-acquisition-step"><span>${esc(label)}</span><b>${actual}</b><small>${esc(note)}</small></div>`;
        }
        const target = Number(policy[targetKey] || 0);
        const deficit = Number(deficits[actualKey] || 0);
        const researchHardCap = Number(policy.daily_research_hard_cap ?? target);
        const researchBudgetLeft = Number(da.research_budget_continuity?.remaining_slots ?? Math.max(0,researchHardCap-actual));
        const researchContinuing = actualKey === "researched" && deficit <= 0 && Number(deficits.qualified || 0) > 0 && researchBudgetLeft > 0;
        const note = researchContinuing ? `基础目标已达 · 为合格继续，研究剩余 ${researchBudgetLeft}` : (deficit > 0 ? `当前缺口 ${deficit}` : "目标已达");
        return `<div class="today-acquisition-step ${deficit <= 0 && !researchContinuing ? "done" : ""}"><span>${esc(label)}</span><b>${actual}<em>/ ${target}</em></b><small>${esc(note)}</small></div>`;
      }).join("")}
    </div>
    <div class="today-acquisition-bottom">
      <div class="today-acquisition-reason">
        <span>当前状态</span><b>${esc(reasonText)}</b>
        <small>${esc(nextText)}${stopCode ? ` · ${esc(stopCode)}` : ""}</small>
      </div>
      <div class="today-acquisition-outcomes">
        <span><b>${Number(metrics.replies_received || 0)}</b><small>今日客户回复</small></span>
        <span><b>${Number(metrics.opportunities_created || 0)}</b><small>今日新商机</small></span>
        <span><b>${Number(slots.total || 0)}</b><small>Approval 可用</small></span>
        <span><b>${Number(slots.email || 0)}</b><small>Email 可用</small></span>
      </div>
    </div>
    <div class="today-acquisition-foot faint">Agent 自动贡献口径 · 全系统今日活动：发现 ${Number(systemActivity.discovered || 0)} / 研究 ${Number(systemActivity.researched || 0)} / 入 CRM ${Number(systemActivity.promoted || 0)} · 审批占用 ${Number(budgetCounts.total || 0)}${budget.scope==="accounts_aggregate"&&budgetCaps.total==null?"（公司总量不限额，员工各自计量）":`/${budgetCaps.total ?? "—"}`} · Email 当前待审可用 ${Number(slots.email || 0)}（无每日草稿上限） · 库存：已发现 ${Number(inventory.discovery_backlog || 0)}（可执行 ${Number(inventory.discovery_executable_backlog ?? inventory.discovery_backlog ?? 0)} / 待复核 ${Number(inventory.discovery_waiting_review_backlog || 0)}）/ 研究 ${Number(inventory.research_backlog || 0)} / 可入库 ${Number(inventory.promotable_backlog || 0)} / 首触达 ${Number(inventory.first_touch_backlog || 0)}</div>
  </section>`;
}
let todayRenderBusy = false;
let todayRenderPending = false;
let agentAuditDate = beijingNowParts().date;
let agentAuditSource = "all";
let agentAuditRows = [];
let agentAuditHasMore = false;
let agentAuditBusy = false;
let agentAuditPage = 1;
let agentAuditPages = 1;
let agentAuditTotal = 0;
let agentAuditBound = false;
const AGENT_AUDIT_PAGE_SIZE = 25;

function agentAuditVisibleWindow() {
  const latest = beijingNowParts().date;
  const utcDay = new Date(latest + "T00:00:00Z");
  utcDay.setUTCDate(utcDay.getUTCDate() - 6);
  return { earliest: utcDay.toISOString().slice(0, 10), latest };
}

function renderAgentLog() {
  if (currentSignedActorId !== "usr_alex") return;
  const dateInput = $("#agentAuditDate");
  const sourceInput = $("#agentAuditSource");
  if (!dateInput || !sourceInput) return;
  const window = agentAuditVisibleWindow();
  dateInput.min = window.earliest;
  dateInput.max = window.latest;
  if (agentAuditDate < window.earliest || agentAuditDate > window.latest) {
    agentAuditDate = window.latest;
    agentAuditPage = 1;
  }
  dateInput.value = agentAuditDate;
  sourceInput.value = agentAuditSource;
  if (!agentAuditBound) {
    agentAuditBound = true;
    $("#agentAuditApply")?.addEventListener("click", () => {
      const chosen = dateInput.value || beijingNowParts().date;
      const validWindow = agentAuditVisibleWindow();
      if (chosen < validWindow.earliest || chosen > validWindow.latest) {
        toast("Agent 日志只支持查看最近 7 天", "bad");
        return;
      }
      agentAuditDate = chosen;
      agentAuditSource = sourceInput.value || "all";
      agentAuditPage = 1;
      loadAgentAudit();
    });
    $("#agentAuditRefresh")?.addEventListener("click", () => loadAgentAudit());
    $("#agentAuditPrev")?.addEventListener("click", () => {
      if (agentAuditPage > 1) { agentAuditPage--; loadAgentAudit(); }
    });
    $("#agentAuditNext")?.addEventListener("click", () => {
      if (agentAuditPage < agentAuditPages) { agentAuditPage++; loadAgentAudit(); }
    });
    const jump = () => {
      const raw = $("#agentAuditPageNumber")?.value || "";
      const page = Number(raw);
      const maxPage = Math.min(agentAuditPages, 40001); // API safeguard: <= 1m offset
      if (!Number.isSafeInteger(page) || page < 1 || page > maxPage) {
        toast(`请输入 1～${maxPage} 的有效页码`, "bad");
        return;
      }
      agentAuditPage = page;
      loadAgentAudit();
    };
    $("#agentAuditJump")?.addEventListener("click", jump);
    $("#agentAuditPageNumber")?.addEventListener("keydown", event => {
      if (event.key === "Enter") { event.preventDefault(); jump(); }
    });
    $("#agentAuditRows")?.addEventListener("click", event => {
      const button = event.target.closest("[data-agent-audit-detail]");
      if (button) openAgentAuditDetail(button);
    });
  }
  loadAgentAudit();
}

function agentAuditRowHtml(row) {
  const source = String(row.source || "");
  const id = String(row.id || "");
  const failed = ["failed", "error", "blocked"].includes(String(row.status).toLowerCase());
  const meaningfulObject = !["orchestrator", "discovery", "research", "acquisition"].includes(source)
    ? String(row.subject || "") : "";
  return '<article class="agent-audit-row">' +
    '<div class="agent-audit-main">' +
    '<span class="agent-audit-time">' + esc(String(row.at || "").slice(11,16)) + '</span>' +
    '<b>' + esc(row.source_label || source) + '</b>' +
    '<span class="pill ' + (failed ? 'bad' : 'info') + '">' +
    esc(row.status_label || row.status || "已记录") + '</span>' +
    '<span class="faint agent-audit-id" title="原始记录编号">' + esc(id) + '</span>' +
    '<button class="mini ghost" type="button" data-agent-audit-detail="' + esc(id) +
    '" data-agent-audit-source="' + esc(source) + '">查看具体处理</button>' +
    '</div><div class="agent-audit-sentence"><b>做了什么：</b>' +
    esc(row.action || "检查后台任务") +
    (meaningfulObject ? ' <span class="faint">（' + esc(meaningfulObject) + '）</span>' : '') +
    '</div><div class="agent-audit-sentence"><b>实际结果：</b>' +
    esc(row.result || row.outcome || "详见具体处理记录") + '</div>' +
    (row.reason ? '<div class="agent-audit-sentence agent-audit-reason"><b>' +
      (failed ? '受阻原因：' : '为什么没有推进：') + '</b>' + esc(row.reason) +
      '</div>' : '') +
    '<div class="agent-audit-detail-host"></div></article>';
}

function agentAuditTechnicalHtml(value) {
  return '<details class="agent-audit-technical">' +
    '<summary>查看原始技术字段（敏感内容已隐藏）</summary><pre>' +
    esc(JSON.stringify(value ?? {}, null, 2)) + '</pre></details>';
}

function agentAuditStatusLabel(status) {
  return ({completed:"已完成",success:"已完成",succeeded:"已完成",
    failed:"失败",error:"失败",running:"进行中",checked:"已核对",
    blocked:"受阻",skipped:"已跳过",pending:"等待中",
    recorded:"有变更"}[String(status || "").toLowerCase()]) || "已记录";
}

function agentAuditDetailHtml(data) {
  const run = data.run || {};
  if (data.source === "orchestrator") {
    const steps = Array.isArray(data.steps) ? data.steps : [];
    const changes = Array.isArray(data.changes) ? data.changes : [];
    return '<div class="agent-audit-detail-content">' +
      '<div class="faint">开始 ' + esc(run.started_at || "") + ' · 结束 ' +
      esc(run.finished_at || "尚未结束") + ' · 来源 ' + esc(run.requested_by || "") +
      ' · 数据字段变更 ' + changes.length + (data.changes_truncated ? '+' : '') + ' 条</div>' +
      steps.map(s => '<div class="agent-audit-step"><div><b>' +
        Number(s.step_index || 0) + '. ' + esc(s.label || s.step_name) + '</b>' +
        ' <span class="faint">· ' + esc(agentAuditStatusLabel(s.status)) + ' · 耗时 ' +
        Number(s.duration_ms || 0) + ' ms</span></div>' +
        '<div class="agent-audit-step-summary"><b>处理结果：</b>' + esc(s.summary || "无进一步结果") + '</div>' +
        agentAuditTechnicalHtml(s.details) + '</div>').join('') +
      '<details class="agent-audit-technical"><summary>本周期实际客户/任务变更（' +
      changes.length + ' 条）</summary>' + (changes.length
        ? changes.map(c => '<div class="faint">' + esc(c.changed_at) + ' · ' +
          esc(c.entity) + '/' + esc(c.entity_id) + ' · ' + esc(c.field) +
          ' · ' + esc(c.reason) + '</div>').join('')
        : '<div class="faint">没有记录到业务字段更新。检查完成不等于新增开发成果。</div>') +
      '</details></div>';
  }
  if (data.source === "discovery") {
    return '<div class="agent-audit-detail-content"><b>搜索命中 ' +
      Number(run.found_companies || 0) + ' 家 · 实际新增候选 ' +
      Number(run.new_candidates || 0) + ' 家 · 达到合格条件 ' +
      Number(run.qualified_candidates || 0) + ' 家</b><div class="faint">' +
      esc(run.created_by || "") + ' · ' + esc(run.started_at || "") +
      (run.error ? ' · ' + esc(run.error) : '') + '</div>' +
      agentAuditTechnicalHtml({progress:run.progress,funnel:run.funnel}) + '</div>';
  }
  if (data.source === "research") {
    return '<div class="agent-audit-detail-content"><b>批次已记录，完成研究不等于准入或发信。</b><div class="faint">执行者 ' +
      esc(run.actor || "") + ' · ' + esc(run.started_at || "") + ' · ' +
      esc(agentAuditStatusLabel(run.status)) + '</div>' +
      '<div class="faint">详细研究结果请核查本批次记录。</div>' +
      agentAuditTechnicalHtml(run.result) + '</div>';
  }
  if (data.source === "source_research" || data.source === "held_research" ||
      data.source === "category_research" || data.source === "intake") {
    const result = data.source === "source_research"
      ? `查询 ${Number(run.query_count || 0)} 次，检索到 ${Number(run.lead_count || 0)} 条线索，其中新增 ${Number(run.new_lead_count || 0)} 条。`
      : data.source === "held_research"
      ? `复核 ${Number(run.query_count || 0)} 次，新增 ${Number(run.new_hints || 0)} 条待验证证据。`
      : data.source === "category_research"
      ? `核对官网页面 ${Number(run.inspected_urls || 0)} 个，新增官方页面证据 ${Number(run.official_new_pages || 0)} 条。`
      : `客户入库背景研究尝试 ${Number(run.attempts || 0)} 次。`;
    return '<div class="agent-audit-detail-content"><b>' + esc(result) + '</b>' +
      '<div class="faint">相关对象：' + esc(run.customer_id || run.candidate_id || "见记录编号") +
      ' · ' + esc(agentAuditStatusLabel(run.status)) + '</div>' +
      (run.error || run.last_error ? '<div>受阻或失败原因：' +
        esc(run.error || run.last_error) + '</div>' : '') +
      agentAuditTechnicalHtml(run) + '</div>';
  }
  if (data.source === "first_touch") {
    return '<div class="agent-audit-detail-content"><b>首封开发准备检查</b>' +
      '<div>未满足条件：' + esc(run.last_block || "暂无明确阻断") + '</div>' +
      '<div class="faint">下次计划重试：' + esc(run.retry_after || "未指定") +
      ' · 最后检查：' + esc(run.attempted_at || "") + '</div>' +
      '<div class="faint">仅核对准备条件，不代表已生成或发送邮件。</div>' +
      agentAuditTechnicalHtml(run) + '</div>';
  }
  if (data.source === "acquisition") {
    return '<div class="agent-audit-detail-content"><b>该日期累计：发现 ' +
      Number(run.actual_discovered || 0) + '、研究 ' +
      Number(run.actual_researched || 0) + '、合格 ' +
      Number(run.actual_qualified || 0) + '、入 CRM ' +
      Number(run.actual_promoted || 0) + '、待审草稿 ' +
      Number(run.actual_first_touch_drafts || 0) + '</b>' +
      '<div class="faint">这些是今日累计值，不能当作当前步骤的新增结果。</div>' +
      (run.stop_reason || run.last_error ? '<div>中断或受阻原因：' +
        esc(run.last_error || run.stop_reason) + '</div>' : '') +
      agentAuditTechnicalHtml(run) + '</div>';
  }
  if (data.source === "provider") {
    return '<div class="agent-audit-detail-content"><b>AI 服务调用：' +
      esc(agentAuditStatusLabel(run.status)) + '</b>' +
      '<div>任务：' + esc(run.task_name || "AI 研究或写信") + '</div>' +
      '<div class="faint">关联客户／潜客：' +
      esc(run.customer_id || run.prospect_candidate_id || "未绑定") +
      ' · 模型：' + esc(run.model || "未记录") + '</div>' +
      (run.error ? '<div>调用失败原因：' + esc(run.error) + '</div>' : '') +
      '<div class="faint">模型调用记录不代表邮件已完成审批或发送。</div>' +
      '<div>研究模式：' + esc(run.observed_research?.mode || "unknown") +
      ' · 观察到的网页工具：' + esc(run.observed_research?.web_calls ?? "未知") +
      ' · 预取原文：' + esc(run.observed_research?.opened_originals ?? "未知") +
      ' · 实际费用：未知</div>' +
      agentAuditTechnicalHtml(run) + '</div>';
  }
  if (data.source === "agent_runtime") {
    const s = run.summary || {};
    const trace = Array.isArray(run.trace) ? run.trace : [];
    return '<div class="agent-audit-detail-content"><b>隔离 Agent 执行链</b>' +
      '<div>模型：' + esc(run.model) + ' · 协议：' + esc(run.protocol) + '</div>' +
      '<div>模型子收据：' + esc(s.model_receipts_received ?? "未知") +
      ' · 工具完成：' + esc(s.tool_completed_unique ?? "未知") +
      ' · 缓存复用：' + esc(s.tool_cache_reuse ?? "未知") + '</div>' +
      '<div>已打开原文：' + esc(s.opened_originals ?? "未知") +
      ' · 已绑定官方原文：' + esc(s.bound_official_originals ?? "未知") +
      ' · 确认事实：' + esc(s.claims_confirmed ?? "未知") + '</div>' +
      '<div>模拟报告 Token：' + esc(s.provider_tokens_reported ?? "未知") +
      ' · 实际费用及业务成果：未验证</div>' +
      trace.map(e => '<div class="agent-audit-step">轮次 ' + esc(e.round) +
        ' · ' + esc(e.phase) + ' ' + esc(e.tool || "") +
        ' · ' + esc(e.execution_source || e.status || "") +
        ' · ' + esc(e.outcome || e.reason || e.error_code || "") +
        ' · ' + esc(e.duration_ms ?? "—") + ' ms</div>').join("") +
      agentAuditTechnicalHtml(run) + '</div>';
  }
  if (data.source !== "change") {
    return '<div class="agent-audit-detail-content"><b>' +
      esc(run.task_name || run.customer_id || run.candidate_id ||
          run.business_date || run.id || "后台独立任务") + '</b>' +
      '<div class="faint">状态 ' + esc(run.status || "已记录") +
      (run.last_error || run.error ? ' · 原因：' +
        esc(run.last_error || run.error) : '') + '</div>' +
      agentAuditTechnicalHtml(run) + '</div>';
  }
  return '<div class="agent-audit-detail-content"><div class="faint">来源 ' +
    esc(run.worker_run_id || "") + ' · ' + esc(run.actor || "") + ' · ' +
    esc(run.reason || "") + '</div>' + (data.changes || []).map(c =>
      '<div class="agent-audit-step"><b>' + esc(c.changed_at) + ' · ' +
      esc(c.entity) + '/' + esc(c.entity_id) + ' · ' + esc(c.field) + '</b>' +
      '<div class="agent-audit-step-summary">原值：' + esc(c.old_value ?? "空") +
      ' → 新值：' + esc(c.new_value ?? "空") + '</div></div>').join('') + '</div>';
}

function syncAgentAuditPager() {
  const pageText = $("#agentAuditPageStatus");
  if (pageText) pageText.textContent = '第 ' + agentAuditPage + ' / ' +
    agentAuditPages + ' 页 · 共 ' + agentAuditTotal + ' 条';
  const prev = $("#agentAuditPrev"), next = $("#agentAuditNext");
  if (prev) prev.disabled = agentAuditBusy || agentAuditPage <= 1;
  if (next) next.disabled = agentAuditBusy || agentAuditPage >= agentAuditPages;
  const jump = $("#agentAuditJump");
  if (jump) jump.disabled = agentAuditBusy;
  const number = $("#agentAuditPageNumber");
  if (number) {
    number.max = String(Math.min(agentAuditPages, 40001));
    number.value = String(agentAuditPage);
  }
}

async function loadAgentAudit() {
  const host = $("#agentAuditRows");
  if (!host || agentAuditBusy || currentSignedActorId !== "usr_alex") return;
  agentAuditBusy = true;
  host.innerHTML = '<div class="faint">正在查询全公司第 ' + agentAuditPage + ' 页…</div>';
  syncAgentAuditPager();
  try {
    const path = '/api/agent-execution-log?date=' + encodeURIComponent(agentAuditDate) +
      '&source=' + encodeURIComponent(agentAuditSource) + '&limit=' +
      AGENT_AUDIT_PAGE_SIZE + '&offset=' + ((agentAuditPage - 1) * AGENT_AUDIT_PAGE_SIZE);
    const result = await api(path);
    if (!$("#agentAuditRows")) return;
    agentAuditRows = result.items || [];
    agentAuditHasMore = !!result.has_more;
    agentAuditPages = Math.max(1, Number(result.total_pages || 1));
    agentAuditTotal = Math.max(0, Number(result.total || 0));
    agentAuditPage = Number(result.page || agentAuditPage);
    host.innerHTML = agentAuditRows.length
      ? agentAuditRows.map(agentAuditRowHtml).join('')
      : '<div class="empty">所选日期与类别没有记录。可以调整日期或查看全部类别。</div>';
    const count = $("#agentAuditLoaded");
    if (count) count.textContent = '显示第 ' +
      (agentAuditRows.length ? (agentAuditPage - 1) * AGENT_AUDIT_PAGE_SIZE + 1 : 0) +
      '～' + ((agentAuditPage - 1) * AGENT_AUDIT_PAGE_SIZE + agentAuditRows.length) +
      ' 条 / 共 ' + agentAuditTotal + ' 条 · 最近 7 天可查 · 所有员工 · 北京时间';
  } catch (e) {
    host.innerHTML = '<div class="alert warn">日志读取失败：' +
      esc(e.message || e) + '</div>';
  } finally {
    agentAuditBusy = false;
    syncAgentAuditPager();
  }
}

async function openAgentAuditDetail(button) {
  const host = button.closest(".agent-audit-row")?.querySelector(".agent-audit-detail-host");
  if (!host) return;
  if (host.dataset.loaded === "1") {
    host.innerHTML = "";
    host.dataset.loaded = "0";
    button.textContent = "查看明细";
    return;
  }
  button.disabled = true;
  host.innerHTML = '<div class="faint">正在读取逐项执行结果…</div>';
  try {
    const path = '/api/agent-execution-log/' +
      encodeURIComponent(button.dataset.agentAuditSource) + '/' +
      encodeURIComponent(button.dataset.agentAuditDetail);
    host.innerHTML = agentAuditDetailHtml(await api(path));
    host.dataset.loaded = "1";
    button.textContent = "收起明细";
  } catch (e) {
    host.innerHTML = '<div class="alert warn">明细读取失败：' +
      esc(e.message || e) + '</div>';
  } finally {
    button.disabled = false;
  }
}

// Expensive engineering diagnostics are loaded only when explicitly opened.
// The sales funnel itself is always available and has its own read-only API.

async function renderWebsiteInquiryMonitor() {
  const target = $("#websiteInquiryStatus");
  if (!target) return;
  const put = (parent, tag, text, klass) => {
    const item = document.createElement(tag);
    item.textContent = String(text ?? "");
    if (klass) item.className = klass;
    parent.appendChild(item);
    return item;
  };
  let status;
  try {
    status = await api("/api/website-inquiries/status");
  } catch (error) {
    target.replaceChildren();
    put(target, "strong", "澜晶官网询盘监控读取失败", "faint");
    put(target, "p", error.message, "faint");
    return;
  }
  const state = status.state || {};
  const counts = status.counts || {};
  const pipeline = status.pipeline || {};
  const recent = (status.recent || []).slice(0, 8);
  const connected = status.enabled && status.thread_alive &&
    status.website_domain === "lanjingchemical.com";
  target.replaceChildren();
  const heading = put(target, "div", "", "row-flex");
  heading.style.flexWrap = "wrap";
  heading.style.justifyContent = "space-between";
  const headingTitle = put(heading, "div", "");
  put(headingTitle, "strong", "澜晶官网询盘监控");
  put(headingTitle, "span", connected ? "自动监控中" : "监控未运行",
      connected ? "pill ok" : "pill bad");
  const maySync = status.can_trigger_sync !== false;
  const check = put(heading, "button", maySync ? "立即检查" : "刷新状态", "mini");
  check.type = "button";
  put(target, "p", "每 " + Math.round(Number(status.interval_seconds || 120) / 60) +
    " 分钟检查官网 · 上次检查：" + (state.last_sync_at || "尚未检查") +
    " · 自动生成站内消息；iPhone 推送另行启用", "faint");
  const row = put(target, "div", "", "row-flex");
  row.style.flexWrap = "wrap";
  const values = [
    ["收到", Number(counts.applied || 0) + Number(counts.needs_review || 0)],
    ["需人工核对", Number(counts.needs_review || 0)],
    ["待 AI 分析", Number(pipeline.ai_pending || 0)],
    ["待审批回复", Number(pipeline.awaiting_approval || 0)]
  ];
  values.forEach(pair => {
    const item = put(row, "span", "", "pill");
    put(item, "strong", pair[1] + " ");
    put(item, "small", pair[0]);
  });
  if (state.last_error) {
    put(target, "p", "最近同步错误：" + state.last_error, "faint");
  }
  if (recent.length) {
    const details = put(target, "details", "");
    put(details, "summary", "查看最近 " + recent.length + " 条官网询盘");
    recent.forEach(item => {
      const line = put(details, "p", "", "faint");
      put(line, "strong", (item.company || "未填写公司") + " ");
      put(line, "span", (item.remote_created_at || "") + " · " +
          (item.status || "待处理") + " · " + (item.ai_status || "待分析"));
      if (item.customer_id) {
        const customerButton = put(line, "button", "打开客户", "mini");
        customerButton.type = "button";
        customerButton.addEventListener("click", () => {
          setView("customers");
          selectCustomer(item.customer_id).catch(err =>
            toast("打开客户失败：" + err.message, "bad"));
        });
      }
      if (item.has_attachment && Number(item.remote_message_id) > 0) {
        const attachmentButton = put(line, "button", "下载附件 · " + (item.attachment_name || "规格文件"), "mini");
        attachmentButton.type = "button";
        attachmentButton.addEventListener("click", async () => {
          attachmentButton.disabled = true;
          try {
            const path = "/api/employee-workspace/website-inquiries/" + Number(item.remote_message_id) + "/attachment";
            const response = await fetch(path, {credentials: "same-origin"});
            if (!response.ok) throw Error("HTTP " + response.status);
            const blob = await response.blob();
            const url = URL.createObjectURL(blob);
            const a = document.createElement("a");
            a.href = url;
            a.download = String(item.attachment_name || "website-attachment");
            document.body.appendChild(a);
            a.click();
            a.remove();
            setTimeout(() => URL.revokeObjectURL(url), 30000);
          } catch (err) {
            toast("附件获取失败：" + err.message, "bad");
          } finally { attachmentButton.disabled = false; }
        });
      }
    });
  } else {
    put(target, "p", "暂无已同步询盘。客户提交后将进入原 CRM 客户记录、今日待办和消息模块。", "faint");
  }
  check.addEventListener("click", async () => {
    check.disabled = true;
    check.textContent = maySync ? "检查中…" : "刷新中…";
    try {
      if (maySync) {
        const result = await api("/api/website-inquiries/sync", {method:"POST"});
        toast("官网询盘：新增 " + Number(result.applied || 0) +
          " 条，需要核对 " + Number(result.needs_review || 0) + " 条");
        if (result.applied || result.needs_review) await loadStats();
      }
      await renderWebsiteInquiryMonitor();
    } catch (error) {
      toast("官网同步失败：" + error.message, "bad");
      check.disabled = false;
      check.textContent = maySync ? "立即检查" : "刷新状态";
    }
  });
}

let lastOrdinaryTodayCount=0;
function updateAiAnswerIndicator(pendingCount, ordinaryCount = 0) {
  const pending=Math.max(0,Number(pendingCount||0));
  const regular=Math.max(0,Number(ordinaryCount||0));
  lastOrdinaryTodayCount=regular;
  const dot=$("#tabDot");
  if(dot) {
    dot.className="dot"+(pending+regular?" on":"");
    dot.title=pending
      ? "有 "+pending+" 条 AI 回复正在等待人工确认"+(regular?"；其他待办 "+regular+" 条":"")
      : (regular?regular+" 项新回复/到期/逾期待处理":"暂无需处理项目");
  }
  const count=$("#todayAiAnswerCount");
  if(count) {
    count.textContent=pending>99?"99+":String(pending||"");
    count.className="tab-count"+(pending?" on":"");
    count.title=pending?"AI 需要回答："+pending:"暂无 AI 待答";
  }
}
// Private browser-only drafts for AI questions. They are never sent to CRM
// unless the human explicitly submits the actual answer form.
const AI_ANSWER_DRAFT_PREFIX = "lanjing-crm:ai-answer-draft:v1:";
const aiAnswerDraftMemory = new Map();

function aiAnswerDraftIdentity(item) {
  const id = String(item.id || "");
  const round = Number(item.round || 1);
  const signature = JSON.stringify((item.questions || []).map(q => [
    String(q.id || ""), String(q.question || ""),
    String(q.why_required || ""), String(q.answer_type || "")
  ]));
  return {key: AI_ANSWER_DRAFT_PREFIX + encodeURIComponent(id) + ":r" + round, signature};
}

function aiAnswerDraftRead(item) {
  const {key, signature} = aiAnswerDraftIdentity(item);
  let value = aiAnswerDraftMemory.get(key) ?? null;
  if (value == null) {
    try { value = localStorage.getItem(key); } catch (_) {}
  }
  if (!value) return null;
  try {
    const stored = JSON.parse(value);
    if (stored?.version !== 1 || stored.signature !== signature ||
        !stored.answers || typeof stored.answers !== "object" ||
        Array.isArray(stored.answers)) return null;
    return stored.answers;
  } catch (_) { return null; }
}

function aiAnswerDraftWrite(item, answers) {
  const {key, signature} = aiAnswerDraftIdentity(item);
  const allowed = new Set(["yes", "no", "unknown", "text", ""]);
  const saved = {};
  for (const q of item.questions || []) {
    const answer = answers[String(q.id || "")] || {};
    const value = String(answer.answer || "");
    saved[String(q.id || "")] = {
      answer: allowed.has(value) ? value : "",
      note: String(answer.note || "").slice(0, 2000),
    };
  }
  const raw = JSON.stringify({version: 1, signature, answers: saved, updatedAt: Date.now()});
  aiAnswerDraftMemory.set(key, raw);
  try {
    localStorage.setItem(key, raw);
    return true;
  } catch (_) { return false; } // Safari private mode/storage unavailable
}

function aiAnswerDraftClear(item) {
  const {key} = aiAnswerDraftIdentity(item);
  aiAnswerDraftMemory.delete(key);
  try { localStorage.removeItem(key); } catch (_) {}
}

async function openAiClarificationDialog({id="", taskId="", customerId=""}={}) {
  const data=await api("/api/ai-reply/clarifications");
  const items=Array.isArray(data.items)?data.items:[];
  const item=items.find(q=>(id&&q.id===id)||(taskId&&q.task_id===taskId)||
    (customerId&&q.customer_id===customerId));
  if(!item) {
    toast("待答问题已处理或不在当前列表，请刷新工作台","bad");
    await loadStats();
    return;
  }
  const modal=$("#modal");
  modal.className="modal ai-clarification-modal";
  const questions=(item.questions||[]).map((q,i)=>
    '<fieldset class="ai-clarification-question" data-ai-question="'+esc(q.id)+
    '" data-ai-kind="'+esc(q.answer_type||"yes_no_text")+'">'+
    '<legend>'+(i+1)+'. '+esc(q.question||"需要确认的业务问题")+'</legend>'+
    '<p class="faint">为什么必须确认：'+esc(q.why_required||"")+'</p>'+
    '<label>你的判断<select data-ai-answer>'+
    '<option value="">请选择…</option><option value="yes">是，已确认</option>'+
    '<option value="no">否，尚不满足</option>'+
    '<option value="unknown">不确定／尚未核实</option>'+
    '<option value="text">填写具体说明</option></select></label>'+
    '<label>业务说明<textarea data-ai-note rows="3" maxlength="2000" '+
    'placeholder="确认的价格、贸易条件、厂家、REACH OR及注册证据等。若没有核实资料，选择不确定即可。"></textarea></label>'+
    '<div class="faint">填写具体说明必须有内容；业务确认选「是／否」也需给出依据。</div>'+
    '</fieldset>').join("");
  modal.innerHTML=
    '<div class="modal-card ai-clarification-dialog" role="dialog" aria-modal="true" aria-labelledby="aiClarificationTitle">'+
    '<div class="ai-clarification-head"><div><h3 id="aiClarificationTitle">回答 AI · '+
    esc(item.customer_name||item.customer_id)+'</h3><div class="faint">'+
    esc(item.inbound_subject||"客户邮件")+' · 第 '+Number(item.round||1)+
    ' 轮</div></div><span class="pill warn">AI 暂停中</span></div>'+
    '<div class="ai-clarification-help">请只填写已核实的业务事实，未确认选择「不确定」。'+
    '回复仅供 CRM 内部使用，不会直接发给客户。</div>'+
    '<div class="ai-clarification-questions">'+questions+'</div>'+
    '<div class="ai-clarification-draft-status faint" data-ai-local-draft-status role="status" aria-live="polite">未提交的回答将自动暂存在当前浏览器，不会上传 CRM。</div>'+
    '<div class="faint">仅在此设备的当前浏览器恢复，不跨设备同步；共享设备请留意商业资料。</div>'+
    '<div class="alert bad" data-ai-answer-error hidden role="alert"></div>'+
    '<div class="modal-actions"><button class="ghost" type="button" data-ai-close>稍后回答</button>'+
    '<button class="primary" type="button" data-ai-confirm>提交答案，继续 AI 编写</button></div>'+
    '<div class="faint" style="margin-top:8px">AI 后台续写后仍须你审批邮件；此操作不会发送邮件。</div></div>';
  const draftStatus = modal.querySelector("[data-ai-local-draft-status]");
  const draftContainer = modal.querySelector(".ai-clarification-dialog");
  const restore = aiAnswerDraftRead(item);
  if (restore) {
    for (const field of $$("[data-ai-question]", draftContainer)) {
      const answer = restore[field.dataset.aiQuestion];
      if (!answer) continue;
      const select = field.querySelector("[data-ai-answer]");
      const note = field.querySelector("[data-ai-note]");
      if (["yes", "no", "unknown", "text"].includes(answer.answer))
        select.value = answer.answer;
      note.value = String(answer.note || "").slice(0, 2000);
    }
    draftStatus.textContent = "已恢复本机暂存的回答 · 尚未提交 CRM";
  }
  const saveLocalAnswerDraft = () => {
    const answers = {};
    for (const field of $$("[data-ai-question]", draftContainer)) {
      answers[field.dataset.aiQuestion] = {
        answer: field.querySelector("[data-ai-answer]").value,
        note: field.querySelector("[data-ai-note]").value,
      };
    }
    const stored = aiAnswerDraftWrite(item, answers);
    draftStatus.textContent = stored
      ? "已自动暂存到此浏览器 · 尚未提交 CRM（刷新或关闭弹框后仍可恢复）"
      : "此浏览器无法持久保存：仅当前页面暂存，刷新或关闭页面可能丢失";
    draftStatus.classList.toggle("local-draft-warning", !stored);
  };
  // Write immediately on both keyboard input and select changes so Escape,
  // backdrop close and reload cannot discard the last typed character.
  for (const eventName of ["input", "change"]) {
    draftContainer.addEventListener(eventName, event => {
      if (event.target.closest("[data-ai-answer],[data-ai-note]")) saveLocalAnswerDraft();
    });
  }
  modal.querySelector("[data-ai-close]").addEventListener("click", () => {
    saveLocalAnswerDraft();
    closeModal();
  });
  modal.querySelector("[data-ai-answer]")?.focus();
  const submit=modal.querySelector("[data-ai-confirm]");
  submit.addEventListener("click",async()=>{
    const errorBox=modal.querySelector("[data-ai-answer-error]");
    const answers=[];
    for(const q of $$("[data-ai-question]",modal)) {
      const select=q.querySelector("[data-ai-answer]");
      const textarea=q.querySelector("[data-ai-note]");
      const choice=select.value;
      const note=textarea.value.trim();
      const n=answers.length+1;
      if(!choice) {
        errorBox.hidden=false;errorBox.textContent="第 "+n+" 题请选择回答";
        select.focus();return;
      }
      if((choice==="text"||(q.dataset.aiKind==="text"&&["yes","no"].includes(choice)))&&note.length<2) {
        errorBox.hidden=false;
        errorBox.textContent="第 "+n+" 题请补充明确说明，或选择「不确定」";
        textarea.focus();return;
      }
      answers.push({id:q.dataset.aiQuestion,answer:choice,note});
    }
    errorBox.hidden=true;
    saveLocalAnswerDraft(); // preserve the latest fields even if the POST fails
    submit.disabled=true;submit.textContent="正在保存…";
    try {
      await post("/api/ai-reply/clarifications/"+encodeURIComponent(item.id)+"/answer",{answers});
      aiAnswerDraftClear(item); // only delete after the server confirms acceptance
      closeModal();
      toast("回答已保存，CRM 后台将续写待审批稿，不会自动发信");
      if(currentView==="today")await renderToday();
      if(currentView==="customers"&&currentId===item.customer_id)
        await selectCustomer(currentId,{keepScroll:true});
      if(currentView==="notifications")await renderNotifications();
      await loadStats();
    } catch(e) {
      errorBox.hidden=false;errorBox.textContent="提交失败："+(e?.message||String(e));
      submit.disabled=false;submit.textContent="提交答案，继续 AI 编写";
    }
  });
}

function aiHumanClarificationHtml(items) {
  if (!items.length) return "";
  const cards=items.map(item =>
    '<div class="ai-clarification-list-item"><div><b>'+
      esc(item.customer_name || item.customer_id)+'</b><div class="faint">'+
      esc(item.inbound_subject || "客户邮件")+' · '+(item.questions||[]).length+
      ' 个问题待确认</div></div>'+
    '<button type="button" class="primary" data-ai-clarification-open="'+
      esc(item.id)+'">回答 AI</button></div>'
  ).join("");
  return '<section class="card ai-clarification-section" id="todayAiClarifications">'+
    '<h3>AI 起草等待你的回答 <span class="n">'+items.length+'</span></h3>'+
    '<div class="faint">业务事实待确认，当前邮件自动起草已暂停；回答后系统自动恢复并生成待审批草稿。</div>'+
    cards+'</section>';
}

// Today-only GET recovery. A browser deadline bounds each read (including
// any retry), and aborts its fetch rather than allowing an endless spinner.
async function readTodayModule(url, read=api, pause=ms=>new Promise(resolve=>setTimeout(resolve,ms)),timeoutMs=(url.startsWith("/api/workbench?")||url.startsWith("/api/daily-acquisition/workbench"))?20000:8000) {
  const controller=new AbortController();
  const timeoutError=Object.assign(new Error("读取超时"),{status:408});
  let timer;
  const attempt=async()=>{
    try { return {value:await read(url,{signal:controller.signal}),error:null}; }
    catch (error) {
      const retryable=(error?.status===401 && error.message==="Invalid employee signature")
        || [502,503,504].includes(error?.status);
      if (!retryable || controller.signal.aborted) return {value:null,error};
      await pause(450);
      if (controller.signal.aborted) return {value:null,error:timeoutError};
      try { return {value:await read(url,{signal:controller.signal}),error:null}; }
      catch (last) { return {value:null,error:last}; }
    }
  };
  try {
    return await Promise.race([attempt(),new Promise(resolve=>{
      timer=setTimeout(()=>{controller.abort();resolve({value:null,error:timeoutError});},timeoutMs);
    })]);
  } finally { clearTimeout(timer); }
}

// Bound requests to two at once and report each result independently.
async function readTodayModules(entries, read=readTodayModule, onSettled=()=>{}) {
  const results=new Array(entries.length);
  let next=0;
  async function lane() {
    while (next<entries.length) {
      const i=next++;
      const entry=entries[i];
      if (!entry.url) { results[i]={value:null,error:null}; continue; }
      try {
        results[i]=await read(entry.url);
        if (!results[i]?.error && results[i]?.value==null) results[i]={value:null,error:new Error("Empty module response")};
      } catch (error) { results[i]={value:null,error}; }
      onSettled(i,results[i]);
    }
  }
  await Promise.all([lane(),lane()]);
  return results;
}

// Recovery is actor-scoped, not a second poll loop. A successful authenticated
// heartbeat (or return to the foreground) wakes one failed read batch. Never
// retry writes or permanent authorization errors, never clear a real warning
// until the corresponding read has succeeded.
let todayRecovery=null;
function todayTransientError(error) {
  return !!error && ([408,502,503,504].includes(error.status)
    || (error.status===401 && error.message==="Invalid employee signature")
    || error.name==="TypeError");
}
function rememberTodayRecovery(actor,results,now=Date.now()) {
  if (!actor) return;
  if (!results.some(x=>todayTransientError(x?.error))) {
    if(todayRecovery?.actor===actor) todayRecovery=null;
    return;
  }
  todayRecovery={actor,after:now+10000};
}
function recoverTodayOnPulse(now=Date.now()) {
  if (!todayRecovery) return false;
  if (todayRecovery.actor!==currentSignedActorId) {
    todayRecovery=null;
    return false;
  }
  if (currentView!=="today" || document.hidden || todayRenderBusy || now<todayRecovery.after) return false;
  todayRecovery=null;
  void renderToday();
  return true;
}
function todayRecoveryMessage(results) {
  const errors=results.map(x=>x?.error).filter(Boolean);
  if(errors.some(e=>e.releaseDraining)) return "服务正在发布，恢复后将自动重新读取。";
  if(errors.some(todayTransientError)) return "连接暂时异常，恢复后将自动重新读取。";
  return "";
}

function todayLoadNotice(entries,results) {
  const failed=entries.filter((_,i)=>results[i]?.error).map(x=>x.label);
  if (!failed.length) return "";
  return `<div class="alert warn" role="status">部分数据暂未加载：${esc(failed.join("、"))}。未加载的数据不计为零。${esc(todayRecoveryMessage(results))} <button class="mini ghost" type="button" data-today-retry>重新加载</button></div>`;
}

function todayPartialHtml(core,results,loading=false) {
  const [w,tw,aw,ai]=results.map(x=>x?.value);
  const metrics=(counts,fields)=>fields.map(([key,label])=>
    `<div class="today-focus-item"><b>${counts?.[key]==null?"—":esc(counts[key])}</b><span>${esc(label)}</span></div>`).join("");
  const section=(label,data,fields)=>`<section class="today-focus-card"><h3>${esc(label)}</h3>
    ${data?.counts?`<div class="today-focus-grid">${metrics(data.counts,fields)}</div>`:'<div class="faint">暂未取得数据</div>'}</section>`;
  const rows=(title,list)=>!Array.isArray(list)?"":`<section class="card"><h3>${esc(title)}</h3>
    ${list.slice(0,30).map(x=>`<div class="taskline"><span>${esc(x.customer_name||x.company_name||x.customer_id||"")}</span><span class="act">${esc(x.action||x.next_action||x.subject||"")}</span>${x.customer_id?`<button class="mini ghost" type="button" data-today-partial-customer="${esc(x.customer_id)}">打开客户</button>`:""}</div>`).join("")||'<div class="faint">暂无记录</div>'}</section>`;
  return `<div class="today-partial"><div class="alert warn" role="status">${loading?"正在加载其余今日模块…":"今日页面部分模块暂不可用，以下仅显示本次已成功读取的数据。"} ${loading?"":'<button class="mini ghost" type="button" data-today-retry>重新加载</button>'}</div>
    ${todayLoadNotice(core,results)}
    <div class="row-flex"><button class="ghost" type="button" data-today-partial-view="approvals">待审批</button><button class="ghost" type="button" data-today-partial-view="customers">客户</button><button class="ghost" type="button" data-today-partial-view="prospects">潜客候选</button></div>
    ${section("今日工作总览",w,[["reply_pending","客户新回复"],["overdue","逾期待办"],["due_today","今日到期"],["ready","可以继续开展"],["wa_now","现在可发WA"]])}
    ${rows("客户新回复",w?.reply_pending)}
    ${rows("逾期待办",w?.overdue)}
    ${rows("今日到期",w?.due_today)}
    ${section("人工任务总览",tw,[["human","人工工作"],["approval","待审批"]])}
    ${rows("人工任务",tw?.human)}
    ${section("Agent 工作队列",aw,[["human","人工工作"],["approval","待审批"]])}
    ${rows("Agent 人工工作",aw?.human)}
    ${section("AI 待答问题",ai,[["pending","待答问题"]])}
    </div>`;
}

function bindTodayLoadControls(body) {
  $$("[data-today-retry]",body).forEach(b=>{b.onclick=()=>renderToday();});
  $$("[data-today-partial-view]",body).forEach(b=>b.addEventListener("click",()=>setView(b.dataset.todayPartialView)));
  $$("[data-today-partial-customer]",body).forEach(b=>b.addEventListener("click",()=>openCustomerFromAnywhere(b.dataset.todayPartialCustomer)));
}

function outreachReasonText(code) {
  const m = {
    hot_lead: "热线索",
    producer_fit: "生产/母粒高匹配",
    low_fit_type: "低匹配类型",
    contact_procurement: "采购直联",
    contact_technical: "技术/R&D",
    contact_management: "管理层",
    contact_gateway: "通用/商务转介",
    clicked: "有真实点击",
    has_replied_before: "历史有回复",
    fatigue: "近期触达降权",
    christmas_lull: "圣诞淡季",
    pre_lull_window: "圣诞前窗口加速",
    country_cap_relaxed: "无他国候选放宽国别上限",
    confirm_payment_terms_before_first_quote: "首次报价前确认付款条件",
    recommend_whatsapp: "建议优先 WhatsApp（人工审批）",
    customer_payment_on_time: "历史按时回款加权",
    customer_payment_overdue: "历史回款异常降权",
  };
  if (m[code]) return m[code];
  const ov = /^overdue_(\d+)d$/.exec(String(code || ""));
  if (ov) return `逾期 ${ov[1]} 天`;
  return String(code || "");
}

function outreachDeferText(code) {
  return {
    capacity: "超出今日待审批名额（顺延轮动）",
    seasonal_lull: "欧美/拉美圣诞淡季顺延",
    country_cap: "单国上限 40% 顺延",
  }[code] || String(code || "顺延");
}

function renderSingleOutreachPlanBlock(plan, openCust, defaultOpen) {
  const sum = plan.summary || {};
  const lanes = sum.lanes || {};
  const labels = plan.lane_labels || { L0: "热线索", L1: "重点跟进", L2: "新开发", L3: "培育/激活" };
  const budget = plan.approval_budget || {};
  const countries = Object.entries(sum.countries || {})
    .sort((a, b) => b[1] - a[1])
    .map(([k, v]) => `${k}×${v}`).join(" · ");
  const selected = Array.isArray(plan.selected) ? plan.selected : [];
  const deferred = Array.isArray(plan.deferred) ? plan.deferred : [];
  const ownerTitle = plan.owner_name || plan.owner_user_id || "本人";
  const selectedHtml = selected.length ? selected.map((x) => {
    const sw = x.send_window || {};
    const timeText = sw.beijing
      ? `北京 ${String(sw.beijing).slice(5, 16)}${sw.local ? ` / 当地 ${String(sw.local).slice(5, 16)}` : ""}`
      : "待补时区";
    const why = (x.reasons || []).slice(0, 4).map(outreachReasonText).filter(Boolean).join(" · ");
    const ch = x.channel_recommendation && x.channel_recommendation.recommended_channel === "whatsapp"
      ? ` <span class="pill" title="${esc(x.channel_recommendation.reason || "")}">建议 WhatsApp</span>` : "";
    return `<div class="taskline">
      <span class="pill">${esc(labels[x.lane] || x.lane)}</span>
      <span ${openCust(x.customer_id)}>${esc(x.customer_name || x.customer_id)}</span>
      <span class="act">${esc(x.country || "未知")} · ${esc(x.tier || "B")}级 · ${Number(x.score || 0).toFixed(1)}分${ch}${why ? ` · ${esc(why)}` : ""}<div class="faint">${esc(timeText)}</div></span>
    </div>`;
  }).join("") : '<div class="empty compact">当前没有纳入今日计划的候选</div>';
  const deferredHtml = deferred.length ? `<details style="margin-top:8px">
    <summary class="faint">顺延候选 <b>${sum.deferred ?? deferred.length}</b> 项（展示前 ${Math.min(deferred.length, 30)} 项 · 含顺延原因）</summary>
    ${deferred.slice(0, 30).map((x) => `<div class="taskline">
      <span class="due">${esc(labels[x.lane] || x.lane)} · ${Number(x.score || 0).toFixed(1)}分</span>
      <span ${openCust(x.customer_id)}>${esc(x.customer_name || x.customer_id)}</span>
      <span class="act">${esc(x.country || "未知")} · ${esc(x.tier || "B")}级 · ${esc(outreachDeferText(x.defer))}</span>
    </div>`).join("")}
  </details>` : "";
  return `<details ${defaultOpen ? "open" : ""} style="margin-top:8px">
    <summary><b>${esc(ownerTitle)}</b> · 候选 ${Number(sum.candidates || 0)} · 入选 <b>${Number(sum.selected || 0)}</b> · 顺延 ${Number(sum.deferred || 0)} · 待审 ${budget.pending ?? "—"}/${budget.cap ?? 25}（剩余 ${budget.remaining ?? "—"}）</summary>
    <div class="faint" style="margin:6px 0">
      车道：热线索 <b>${lanes.L0 || 0}</b> · 重点跟进 <b>${lanes.L1 || 0}</b> · 新开发 <b>${lanes.L2 || 0}</b> · 培育 <b>${lanes.L3 || 0}</b>
      ${countries ? ` · 国家：${esc(countries)}` : ""}
    </div>
    ${plan.backlog_note ? `<div class="faint" style="margin-bottom:6px">${esc(plan.backlog_note)}</div>` : ""}
    ${selectedHtml}
    ${deferredHtml}
  </details>`;
}

function renderTodayOutreachPlanCard(data, openCust, loadResult) {
  if (!data) {
    return `<div class="card" id="todayOutreachPlanCard"><h3>今日外联计划</h3><div class="faint">${loadResult?.error ? "暂未取得今日外联计划" : "正在加载今日外联计划…"} · 不影响今日业务操作</div></div>`;
  }
  const allPlans = Array.isArray(data.plans) ? data.plans : [];
  const actor = currentSignedActorId;
  const ordered = actor
    ? [...allPlans.filter((p) => p.owner_user_id === actor), ...allPlans.filter((p) => p.owner_user_id !== actor)]
    : allPlans;
  const modeLabel = data.mode === "on"
    ? "已生效（按计划顺序生成草稿）"
    : (data.configured_mode === "auto" && data.activate_on
      ? `预览中（将于 ${data.activate_on} 自动生效）`
      : "只读预览（尚未接管草稿顺序）");
  const totalSelected = ordered.reduce((acc, p) => acc + Number(p?.summary?.selected || 0), 0);
  return `<div class="card" id="todayOutreachPlanCard">
    <h3>今日外联计划 <span class="n">${totalSelected}</span></h3>
    <div class="faint" style="margin-bottom:6px">
      模式：<b>${esc(modeLabel)}</b> · 只排序与建议时间，不批准、不发送；所有外发仍需人工审批。
    </div>
    ${ordered.length ? ordered.map((p, idx) => renderSingleOutreachPlanBlock(p, openCust, idx === 0)).join("") : '<div class="empty compact">暂无今日外联计划候选</div>'}
  </div>`;
}

async function renderToday() {
  if (todayRenderBusy) { todayRenderPending=true; return; }
  todayRenderBusy=true;
  const body=$("#todayBody");
  if (!body) { todayRenderBusy=false; return; }
  const hadContent=!!body.querySelector(".today-kpi");
  if (!hadContent) body.innerHTML='<div class="empty">加载今日业务数据…</div>';
  const actor=currentSignedActorId;
  const stillCurrent=()=>currentView==="today" && (!actor || currentSignedActorId===actor);
  const qs=`?wa_in_hours=${waFilter.inHours?1:0}&wa_window=${waFilter.waWindow?1:0}`;
  const core=[
    {url:"/api/workbench"+qs+"&compact=1",label:"今日工作总览"},
    {url:"/api/today/owner-work",label:"本人任务及 Agent 工作"},
    {url:"/api/ai-reply/clarifications",label:"AI 待答问题"},
  ];
  const optional=[
    {url:"/api/agent-daily-activity?limit=30",label:"Agent 今日活动"},
    {url:"/api/daily-acquisition/today-results",label:"潜客开发结果"},
    {url:"/api/outreach-plan",label:"今日外联计划"},
  ];
  const primary=new Array(core.length);
  const secondary=new Array(optional.length);
  let rendered=false;
  function paint() {
    if (!stillCurrent()) return;
    if (!primary[0]?.value?.counts) return;
    const savedScrollY=window.scrollY;
    const owner=primary[1];
    const task={value:owner?.value?.task_work,error:owner?.error};
    const agent={value:owner?.value?.agent_work,error:owner?.error};
    const health=owner?.value?.health;
    const healthResult={value:health?.data,meta:health};
    const partialNotice=todayLoadNotice([...core,...optional],[...primary,...secondary]);
    renderTodayContent(body,rendered||hadContent,savedScrollY,[primary[0],task,agent,primary[2]],[healthResult,...secondary],partialNotice);
    rendered=true;
  }
  try {
    await readTodayModules(core.slice(0,2),readTodayModule,(i,result)=>{
      primary[i]=result;
      // The normal layout appears as soon as the workbench itself returns.
      paint();
    });
    if (!stillCurrent()) return;
    if (!primary[0]?.value?.counts) {
      if (hadContent && currentSignedActorId && todayHeaderSnapshot?.actor===currentSignedActorId) {
        body.querySelector("[data-today-stale-notice]")?.remove();
        body.insertAdjacentHTML("afterbegin",`<div class="alert warn" data-today-stale-notice>今日总览刷新失败，以下为上一次已加载的数据。${esc(todayRecoveryMessage(primary)||"请重新加载确认最新状态。")} <button class="mini ghost" type="button" data-today-retry>重新加载</button></div>`);
      } else {
        body.innerHTML=todayPartialHtml([{label:"今日工作总览"},{label:"人工任务总览"},{label:"Agent 工作队列"},{label:"AI 待答问题"}],[primary[0],{value:primary[1]?.value?.task_work,error:primary[1]?.error},{value:primary[1]?.value?.agent_work,error:primary[1]?.error},primary[2]]);
      }
      bindTodayLoadControls(body);
      return;
    }
    await readTodayModules(core.slice(2),readTodayModule,(i,result)=>{
      primary[i+2]=result; paint();
    });
    if (!stillCurrent()) return;
    // Slow diagnostics never replace or block the already usable workbench.
    await readTodayModules(optional,readTodayModule,(i,result)=>{
      secondary[i]=result; paint();
    });
  } catch (error) {
    if (stillCurrent()) {
      if (!rendered) body.innerHTML=todayPartialHtml([{label:"今日工作总览"},{label:"人工任务总览"},{label:"Agent 工作队列"},{label:"AI 待答问题"}],[primary[0],{value:primary[1]?.value?.task_work,error:primary[1]?.error},{value:primary[1]?.value?.agent_work,error:primary[1]?.error},primary[2]]);
      body.insertAdjacentHTML("afterbegin",`<div class="alert warn">今日部分数据读取失败：${esc(error.message||error)}。 <button class="mini ghost" type="button" data-today-retry>重新加载</button></div>`);
      bindTodayLoadControls(body);
    }
  } finally {
    if (stillCurrent()) rememberTodayRecovery(actor,[...primary,...secondary]);
    todayRenderBusy=false;
    if (todayRenderPending) { todayRenderPending=false; if (stillCurrent()) void renderToday(); }
  }
}

function renderTodayContent(body,hadContent,savedScrollY,primary,secondary,partialNotice) {
  const [w,taskData,agentData,aiQuestions]=Array.from(primary,x=>x?.value);
  const [oh,ad,businessPipeline,outreachPlanData]=Array.from(secondary,x=>x?.value);
  const aw=agentData||{},tw=taskData||{};
  const agentKnown=!!agentData,taskKnown=!!taskData;
  const knownFocus=agentKnown&&taskKnown&&!!aiQuestions;
  const modulePlaceholder=(title,result)=>`<section class="card"><h3>${esc(title)}</h3><div class="faint">${result?.error?"暂未取得数据":"正在读取此模块…"} · 不影响今日业务操作</div></section>`;
  const c = w.counts;
  applyTodayHeaderCounts(c);
  if (currentSignedActorId) todayHeaderSnapshot={actor:currentSignedActorId,at:Date.now(),counts:c};
  const aiKnown=aiQuestions!=null;
  const aiPending=Array.isArray(aiQuestions?.items) ? aiQuestions.items : [];
  if (aiKnown) updateAiAnswerIndicator(aiQuestions?.counts?.pending ?? aiPending.length,
    Number(c.reply_pending || 0) + Number(c.overdue || 0) + Number(c.due_today || 0));
  const wa = w.wa || { items: [], counts: {}, window: {}, now_bj: "" };
  const ac = aw.counts || {};
  const automation = aw.automation || {};
  const autoItems = aw.auto || [];
  const humanItems = aw.human || [];
  const lastRun = aw.latest_run && aw.latest_run.result ? aw.latest_run.result : null;
  const lastSummary = lastRun && lastRun.summary ? lastRun.summary : null;
  const twc = tw.counts || {};
  const aiRelatedCount = Number(twc.ai_related_open_tasks ?? twc.waiting_ai ?? 0);
  const aiRelatedStates = twc.ai_related_task_states || {};
  const twWorker = tw.worker || {};
  const twRuntime = twWorker.runtime || {};
  const twMode = String(twRuntime.mode || twWorker.mode || "shadow");
  const twHuman = tw.human || [];
  const twWaitingAi = tw.waiting_ai || [];
  const twRecent = tw.recent || [];
  const humanGateTotal = Number(twc.human || 0) + Number(ac.human || 0);
  const approvalFocusTotal = Math.max(Number(twc.approval || 0), Number(ac.approval || 0));
  // The task Worker and the overdue/today panels refer to the SAME task IDs.
  // Do not count the same work twice in the Today headline. The '待审批'
  // panel is distinct work and must contribute to the focus total.
  const currentDueIds = new Set([...(w.overdue || []), ...(w.due_today || [])]
    .map(x => String(x.id || "")).filter(Boolean));
  const taskHumanOverlap = twHuman.filter(x =>
    x.id && currentDueIds.has(String(x.id))).length;
  const todayFocusTotal = Number(c.reply_pending || 0) +
    Number(c.overdue || 0) + Number(c.due_today || 0) +
    Math.max(0, humanGateTotal - taskHumanOverlap) +
    approvalFocusTotal + aiPending.length;
  const agentDay = ad || {};
  const agentDayCounts = agentDay.counts || {};
  const ops = oh || {};
  const opsAcceptance = ops.acceptance || {};
  const opsOrc = ops.orchestrator || {};
  const opsFailureReasons = opsOrc.failure_reasons_in_requested_window || {};
  const opsSafety = ops.safety || {};
  const opsRuntime = opsOrc.runtime || {};
  const opsLatestRun = opsOrc.latest_run || {};
  const opsPartialFailure = String(opsLatestRun.error || "").startsWith("partial_failure:");
  const opsQuota = opsRuntime.provider_quota || {};
  const orchestratorStateKnown = Boolean(opsRuntime.provided);
  const orchestratorRunning = orchestratorStateKnown
    && Boolean(opsRuntime.background_enabled)
    && Boolean(opsRuntime.background_running)
    && opsOrc.latest_run_fresh !== false;
  const orchestratorLabel = orchestratorStateKnown
    ? (orchestratorRunning ? "运行中" : (opsRuntime.background_enabled ? "未运行" : "已关闭"))
    : "状态未知";
  const taskWorkerMode = String(opsSafety.general_task_worker_mode || twWorker.background_mode || twMode || "shadow");
  const taskWorkerManaged = orchestratorRunning && taskWorkerMode === "safe_write";
  const opsContracts = ops.contracts || {};
  const opsWorkflowAttention = ops.workflow_attention || {};
  const opsApprovedUnscheduled = opsWorkflowAttention.approved_unscheduled || {};
  const opsScheduledOverdue = opsWorkflowAttention.scheduled_overdue || {};
  const opsDispatchStuck = opsWorkflowAttention.dispatch_stuck || {};
  const opsBudget = ops.approval_budget || {};
  const opsBudgetCounts = opsBudget.counts || {};
  const opsBudgetCaps = opsBudget.caps || {};
  const opsStatus = String(opsAcceptance.status || "unknown");
  const opsLabel = opsStatus === "passed" ? "24h 已通过" : (opsStatus === "observing" ? "观察中" : (opsStatus === "blocked" ? "异常" : "未获取"));
  const opsStableHours = Number(opsAcceptance.stable_elapsed_hours || 0);
  const opsRemainingHours = Number(opsAcceptance.remaining_hours || 0);
  const opsBlockerLabels = {
    no_background_runs: "尚无后台周期",
    background_disabled: "Orchestrator 后台未启用",
    background_not_running: "Orchestrator 后台未运行",
    legacy_worker_conflict: "检测到旧 Worker 双跑",
    latest_run_failed: "最近周期失败",
    background_stale: "后台周期已中断",
    unsafe_dispatch_without_approval: "存在缺少人工审批绑定的发送/派发",
    automatic_approval_detected: "检测到自动批准",
    idempotency_violation: "检测到幂等冲突",
    audit_contract_gap: "自动审计契约有缺口",
    classification_audit_gap: "Task 分类审计有缺口",
    scheduled_dispatch_overdue: "存在排程超时未完成",
    dispatch_stuck: "存在发送中状态卡住",
  };
  const opsBlockers = (opsAcceptance.blockers || []).map(x => opsBlockerLabels[x] || x);
  const automationOpen=!!body.querySelector("#todayAutomationDetails")?.open;
  body.innerHTML = `
    ${partialNotice}
    <div class="kpi today-kpi">
      <div class="k hot" role="button" tabindex="0" data-today-target="todayReplyCard"><div class="v">${c.reply_pending || 0}</div><div class="l">客户新回复</div></div>
      <div class="k hot" role="button" tabindex="0" data-today-target="todayOverdueCard"><div class="v">${c.overdue}</div><div class="l">逾期待办</div></div>
      <div class="k warm" role="button" tabindex="0" data-today-target="todayPlanTodayCard"><div class="v">${c.today_work_plan_total != null ? c.today_work_plan_total : (c.planned_today || 0)}</div><div class="l">今日可安排工作</div></div>
      <div class="k" role="button" tabindex="0" data-today-target="todaySoonCard"><div class="v">${c.planned_soon != null ? c.planned_soon : (c.soon || 0)}</div><div class="l">7 天内计划</div></div>
      <div class="k" role="button" tabindex="0" data-today-target="todayReadyCard"><div class="v">${c.ready || 0}</div><div class="l">可以继续开展</div></div>
      <div class="k" role="button" tabindex="0" data-today-target="todayFollowupCard"><div class="v">${c.followup}</div><div class="l">节奏提醒（非待办）</div></div>
      <div class="k" role="button" tabindex="0" data-today-target="todayStaleCard"><div class="v">${c.stale}</div><div class="l">停摆≥30天</div></div>
      <div class="k" role="button" tabindex="0" data-today-target="todayWaitingCard"><div class="v">${c.waiting != null ? c.waiting : 0}</div><div class="l">监控/等待（非待办）</div></div>
      <div class="k" role="button" tabindex="0" data-today-target="todayInfoCard"><div class="v">${c.info}</div><div class="l">线索备注</div></div>
      <div class="k warm" role="button" tabindex="0" data-today-target="todayWaCard"><div class="v">${c.wa_now != null ? c.wa_now : 0}</div><div class="l">现在可发WA</div></div>
    </div>
    <div class="row-flex today-toolbar">
      <span class="faint">${esc(w.date)} · 待办按到期日升序</span>
      <span class="spacer"></span>
      <button class="ghost" id="btnDigest">生成每日汇总</button>
    </div>

    <section class="today-focus-card">
      <div class="today-focus-head">
        <div>
          <div class="today-focus-eyebrow">TODAY</div>
          <h2>先处理需要你决定的事情</h2>
          <div class="faint">客户回复、逾期、今日到期和人工门禁优先；自动化后台默认收起，不抢占工作区。</div>
        </div>
        <div class="today-focus-total"><b>${knownFocus?todayFocusTotal:"—"}</b><span>${knownFocus?"需要关注":"部分统计未齐"}</span></div>
      </div>
      <div class="today-focus-grid">
        <button class="today-focus-item ${Number(c.reply_pending || 0) ? "hot" : ""}" data-today-target="todayReplyCard"><b>${c.reply_pending || 0}</b><span>客户新回复</span></button>
        <button class="today-focus-item ${Number(c.overdue || 0) ? "hot" : ""}" data-today-target="todayOverdueCard"><b>${c.overdue || 0}</b><span>逾期待办</span></button>
        <button class="today-focus-item ${Number(c.due_today || 0) ? "warm" : ""}" data-today-target="todayDueCard"><b>${c.due_today || 0}</b><span>今日到期</span></button>
        <button class="today-focus-item ${humanGateTotal ? "warm" : ""}" data-today-target="todayHumanGateList"><b>${agentKnown&&taskKnown?humanGateTotal:"—"}</b><span>人工工作</span></button>
        <button class="today-focus-item" data-today-view="approvals"><b>${agentKnown&&taskKnown?approvalFocusTotal:"—"}</b><span>待审批</span></button>
        <button class="today-focus-item ${aiPending.length ? "hot" : ""}" data-today-target="todayAiClarifications"><b>${aiKnown?aiPending.length:"—"}</b><span>AI 待答问题</span></button>
      </div>
      ${(twHuman.length || humanItems.length) ? `<div class="today-human-gates" id="todayHumanGateList">
        <div class="today-human-title"><b>你的人工工作清单</b><span class="faint">只显示需要你亲自做的动作；内部 Worker 术语收进“技术详情”。</span></div>
        <div class="human-work-list">
          ${twHuman.slice(0,10).map(x => humanWorkCardHtml(x, "task")).join("")}
          ${humanItems.slice(0,5).map(x => humanWorkCardHtml(x, "agent")).join("")}
        </div>
        ${(twHuman.length + humanItems.length) > 15 ? `<div class="faint human-work-more">还有 ${twHuman.length + humanItems.length - 15} 项，请在自动化后台查看完整人工队列。</div>` : ""}
      </div>` : `<div class="today-focus-clear">${agentKnown&&taskKnown?"当前没有需要你亲自处理的人工工作，优先处理客户回复和到期待办。":"人工工作统计尚未齐全，客户待办仍可正常处理。"}</div>`}
    </section>

    ${aiKnown?aiHumanClarificationHtml(aiPending):""}
    <section class="today-pool-card" id="todayBusinessPipeline" aria-label="潜客开发结果">
      <div class="today-pool-title">
        <div><h3>潜客开发结果</h3><p>仅展示已记录的潜客状态与开发结果，不在今日页面重新计算资格或历史审计。</p></div>
        <button class="mini primary" data-business-all-prospects>打开潜客工作台</button>
      </div>
      ${businessPipeline?.headline ? `
        <div class="faint">公司共享潜客池 · 截至 ${esc(businessPipeline.as_of||"")}</div>
        <div class="today-pool-metrics">
          ${[
            ["今日新发现",businessPipeline.headline.new_today],
            ["近14天新发现",businessPipeline.headline.new_14d],
            ["研究及待推进",businessPipeline.headline.active_research],
            ["已晋升 CRM",businessPipeline.headline.promoted_to_crm],
            ["证据暂停",businessPipeline.headline.held_for_evidence],
            ["已排除",businessPipeline.headline.rejected],
          ].map(([label,v])=>`<div><b>${v==null?"—":esc(v)}</b><span>${esc(label)}</span></div>`).join("")}
        </div>
        <div class="today-human-title"><b>可进入人工类别审核</b><span class="faint">后台资格结果 · 仍须实时预检及人工确认</span></div>
        ${businessPipeline.review_candidates?.status==="missing"||!businessPipeline.review_candidates?
          '<div class="faint">后台资格结果尚未生成。</div>':`
          <div class="faint">可查看 ${esc(businessPipeline.review_candidates.count)} 家 · 更新 ${esc(businessPipeline.review_candidates.updated_at||"")}${businessPipeline.review_candidates.status==="stale"?" · 上次结果，须重新核验":""}</div>
          ${(businessPipeline.review_candidates.items||[]).map(x=>`<div class="taskline">
            <span class="act"><b>${esc(x.company_name)}</b> · ${esc(x.country||"")}</span>
            <button class="mini primary" data-today-category-review="${esc(x.id)}">查看人工审核</button></div>`).join("")||'<div class="faint">当前已保存结果中无待审核候选。</div>'}
        `}
        <div class="today-human-title"><b>今日自主获客成果</b><span class="faint">公司级 Controller 成果 · Worker 更新</span></div>
        ${businessPipeline.worker_outcomes?.data&&businessPipeline.worker_outcomes.data.business_date===businessPipeline.as_of?.slice(0,10)?`
          <div class="faint">更新 ${esc(businessPipeline.worker_outcomes.updated_at||"")}${businessPipeline.worker_outcomes.status==="stale"?" · 旧结果":""}</div>
          <div class="today-pool-metrics">${[["发现","discovered"],["研究","researched"],["合格","qualified"],["晋升","promoted"],["首触达草稿","first_touch_drafts"]].map(([label,key])=>`<div><b>${esc(businessPipeline.worker_outcomes.data.metrics?.[key]??"—")}</b><span>${label}</span></div>`).join("")}</div>
        `:'<div class="faint">今日后台成果尚未更新，不计为零。</div>'}
        <div class="today-human-title"><b>本人已晋升潜客的邮件进度</b><span class="faint">按客户去重，各阶段可能重叠</span></div>
        <div class="today-pool-metrics">
          ${[
            ["本人已晋升",businessPipeline.own_promoted?.customers],
            ["待审批",businessPipeline.own_promoted?.waiting_approval],
            ["已定时",businessPipeline.own_promoted?.scheduled],
            ["已发出（未确认送达）",businessPipeline.own_promoted?.sent],
          ].map(([label,v])=>`<div><b>${v==null?"—":esc(v)}</b><span>${esc(label)}</span></div>`).join("")}
        </div>
        <div class="row-flex">
          <button class="mini ghost" data-business-all-prospects>查看全部候选（${esc(businessPipeline.headline.discoveries_total)}）</button>
          <button class="mini ghost" data-today-view="approvals">处理待审批邮件</button>
        </div>
      ` : modulePlaceholder("潜客开发结果",secondary[2])}
    </section>

    ${ad?`    <section class="today-agent-done-card">
      <div class="today-agent-done-head">
        <div>
          <div class="today-focus-eyebrow">AGENT SUMMARY</div>
          <h3>今日自动化概览</h3>
          <div class="faint">此处仅保留执行数量和业务成果汇总；所有 Agent 任务流水和逐步处理原因已移至管理员「Agent 日志」独立页面。</div>
          ${Number(agentDayCounts.phantom_materializer_logs_excluded || 0) > 0 ? `<div class="faint">历史商机任务存在 ${Number(agentDayCounts.phantom_materializer_logs_excluded)} 条“旧任务误记为新建”的无效记录，已从有效成果中扣除；原始审计保留。</div>` : ""}
          ${Number(agentDayCounts.nonproductive_provider_retry_logs_excluded || 0) > 0 ? `<div class="faint">已将 ${Number(agentDayCounts.nonproductive_provider_retry_logs_excluded)} 条 Provider 无效重试／4192 身份误报恢复操作排除出业务成果统计；原审计记录完整保留。</div>` : ""}
          ${Number(agentDayCounts.invalid_loop_tasks_excluded || 0) > 0 ? `<div class="alert warn">已识别并排除 ${Number(agentDayCounts.invalid_loop_tasks_excluded)} 条误关闭的商机背调任务、共 ${Number(agentDayCounts.invalid_loop_records_excluded || 0)} 条无效自动动作记录。根因是客户历史回复被误用为背调完成依据；原审计日志保留，统计不再计作有效工作。</div>` : ""}
        </div>
        <div class="today-agent-done-kpis">
          <span><b>${Number(agentDayCounts.actions || 0)}</b> 自动动作</span>
          <span><b>${Number(agentDayCounts.affected_entities ?? agentDayCounts.affected_customers ?? 0)}</b> 个业务对象</span>
          <span><b id="todayAgentRunCount">${Number(agentDayCounts.completed_runs || 0)}</b> 后台完成周期</span>
        </div>
      </div>
      <div class="faint today-agent-done-more">产生实际业务变更的周期：${Number(agentDayCounts.runs_with_changes || 0)} / ${Number(agentDayCounts.completed_runs || 0)}。未产生业务变更的周期可能只是在核验、等待条件或处理失败，并不代表新增开发成果。</div>
      <div class="faint today-agent-done-more">${agentDay.scope === "employee_changes_and_shared_company_orchestrator"
        ? "上方后台完成周期属于公司共享运行状态；本人的自动业务变更只统计自己有权访问的客户，不包含其他员工客户资料。完整公司日志仅管理员可查看。"
        : "以上为管理员汇总指标；逐项任务和原始证据请在独立 Agent 日志页面查看。"}</div>
    </section>` : modulePlaceholder("今日自动化概览",secondary[1])}

    <details class="today-automation" id="todayAutomationDetails" ${automationOpen?"open":""}>
      <summary><span><b>自动化后台</b> · Orchestrator ${esc(orchestratorLabel)} · Task ${esc(taskWorkerMode === "safe_write" ? "Safe Write" : taskWorkerMode)} · 潜客自动 ${agentKnown?(ac.auto||0):"—"}</span><span class="faint">${oh ? `稳定 ${opsStableHours.toFixed(1)}h/24h · ${esc(opsLabel)} · ` : ""}AI 相关待办 ${taskKnown?aiRelatedCount:"—"} · 点击展开技术状态</span></summary>
      <div class="today-automation-body">
      ${opsQuota.paused || opsQuota.phase === "half_open" || opsQuota.recovery_ramp ? `<div class="alert warn"><b>AI 额度状态：</b>${esc(opsQuota.recovery_ramp ? "已恢复，分级限流中" : opsQuota.phase === "half_open" ? "等待单实例业务探测" : opsQuota.phase === "state_unreadable" ? "状态异常，安全暂停" : "额度耗尽，等待恢复")} ${opsQuota.probe_after ? " · 下次探测 " + esc(opsQuota.probe_after) : ""}。额度熔断不关闭收信、退信同步及人工审批。</div>` : ""}
      ${currentSignedActorId==="usr_alex"?`<div class="faint">运行健康：${secondary[0]?.meta?.updated_at?esc(secondary[0].meta.updated_at)+(secondary[0].meta.status==="stale"?" · 上次结果":""):"后台统计尚未生成"}</div>`:""}
      ${oh ? `<div class="automation-health-strip ${esc(opsStatus)}">
        <div class="automation-health-main">
          ${opsPartialFailure ? '<div class="alert warn"><b>最近调度轮次：部分失败</b> · '+esc(opsLatestRun.error)+'</div>' : ''}
          <div><b>自动跟进 24h 稳定性</b> <span class="pill ${opsStatus === "passed" ? "ok" : (opsStatus === "blocked" ? "bad" : "warn")}">${esc(opsLabel)}</span></div>
          <div class="faint">连续稳定 <b>${opsStableHours.toFixed(1)}h</b> / 24h · 当前连续完成周期 ${Number(opsOrc.stable_streak_completed_runs || 0)} · 本窗口失败周期 ${Number(opsOrc.failed_terminal_runs_in_requested_window ?? opsOrc.failed_runs_in_requested_window ?? 0)}</div>
          <div class="faint">过去 24h 原因：数据库锁 ${Number(opsFailureReasons.database_locked || 0)} · 重启中断 ${Number(opsFailureReasons.restart_interrupted || 0)} · 收件签名/游标 ${Number(opsFailureReasons.signed_inbound_preflight || 0)} · 其他 ${Number(opsFailureReasons.other || 0)}</div>
          ${Number(opsContracts.audit_historical_provider_incomplete_rows || 0) > 0 ? `<div class="faint">历史邮件审计元数据欠账 ${Number(opsContracts.audit_historical_provider_incomplete_rows || 0)} 条；本 24h 新增欠账 ${Number(opsContracts.audit_recent_provider_incomplete_rows || 0)} 条（历史欠账单独提示，不等于当前故障）。</div>` : ""}
          <div class="faint">${opsStatus === "observing" ? `还需连续运行约 ${opsRemainingHours.toFixed(1)}h；任一 Orchestrator failure 或长时间中断会重新计时。` : (opsStatus === "passed" ? "已满足连续 24h 验收窗口；继续保持监控。" : `阻断：${esc(opsBlockers.join("；") || "运行状态异常")}`)}</div>
        </div>
        <div class="automation-health-kpis">
          <span>未审批发送 <b>${Number(opsSafety.unsafe_dispatch_count || 0)}</b></span>
          <span>自动批准 <b>${Number(opsSafety.automatic_approval_count || 0)}</b></span>
          <span>幂等冲突 <b>${Number(opsContracts.idempotency_violation_count || 0)}</b></span>
          <span>批准未排程 <b>${Number(opsApprovedUnscheduled.count || 0)}</b></span>
          <span>排程超时 <b>${Number(opsScheduledOverdue.count || 0)}</b></span>
          <span>发送中卡住 <b>${Number(opsDispatchStuck.count || 0)}</b></span>
          <span>审批占用 <b>${Number(opsBudgetCounts.total || 0)}${opsBudget.scope==="accounts_aggregate"&&opsBudgetCaps.total==null?"（公司总量不限额）":`/${opsBudgetCaps.total ?? "—"}`}</b></span>
        </div>
      </div>` : ""}
    ${taskKnown?`    <div class="card task-worker-card today-system-card">
      <div class="agent-work-head">
        <div>
          <h3>General Task Worker <span class="pill ${taskWorkerManaged ? "ok" : "info"}">${esc(taskWorkerMode === "safe_write" ? "Safe Write" : taskWorkerMode)}</span></h3>
          <div class="faint">普通 CRM Task 的自动维护层。当前由统一 Orchestrator 托管；Safe Write 只处理确定性内部维护，不会自动批准、排程或发送。</div>
          <div class="faint">用户默认只看聚合结果和真正人工门禁，不展开完整 ${tw.total_open || 0} 条 Task backlog。</div>
        </div>
        <div class="task-worker-state ${orchestratorRunning ? "" : "bad"}">
          <b>${esc(taskWorkerManaged ? "Orchestrator 托管中" : orchestratorLabel)}</b>
          <span>${esc(opsLatestRun.started_at ? `最近周期 ${opsLatestRun.started_at}` : "尚无 Orchestrator 周期记录")}</span>
        </div>
      </div>
      <div class="task-worker-kpis">
        <div><b>${twc.today_auto || 0}</b><span>今日自动处理</span></div>
        <div class="clickable" id="taskWorkerAiKpi"><b>${aiRelatedCount}</b><span>AI 相关待办</span></div>
        <div class="clickable" id="taskWorkerApprovalKpi"><b>${twc.approval || 0}</b><span>待审批</span></div>
        <div><b>${twc.auto_paused || 0}</b><span>自动暂停</span></div>
        <div class="clickable" id="taskWorkerHumanKpi"><b>${twc.human || 0}</b><span>需要你处理</span></div>
      </div>
      <div class="task-worker-status faint">
        Task 模式：${esc(taskWorkerMode)} · 统一调度每 ${Math.max(1, Math.round(Number(opsRuntime.interval_seconds || 600) / 60))} 分钟 · 每批最多 ${twWorker.batch_limit || 10} 条 · 独立 Task Worker 线程关闭（正常）
        ${opsLatestRun.status ? ` · 最近周期 ${esc(opsLatestRun.status)}` : ""}
        ${opsLatestRun.error ? ` · 错误：${esc(opsLatestRun.error)}` : ""}
      </div>
      ${twWaitingAi.length ? `<div class="agent-work-list" id="taskWorkerAiList">
        <div class="faint task-worker-section-title"><b>AI 相关待办</b> · 按历史任务描述分类，不代表 Provider 正在调用。当前空闲 ${Number(aiRelatedStates.idle || 0)}、冻结 ${Number(aiRelatedStates.loop_frozen || 0)}；模型真实调用状态以 Provider 记录为准。</div>
        ${twWaitingAi.slice(0,5).map(x => `<div class="agent-work-row">
          <span class="pill info">待处理</span>
          <b>${esc(x.customer_name || x.customer_id || x.task_id)}</b>
          <span class="act">${esc(x.action || "")}${opportunityContextHtml(x)}</span>
          ${x.customer_id ? `<button class="mini ghost" data-task-worker-open="${esc(x.customer_id)}">打开客户</button>` : ""}
        </div>`).join("")}
      </div>` : ""}
      ${twHuman.length ? `<div class="agent-work-list" id="taskWorkerHumanList">
        <div class="faint task-worker-section-title"><b>人工任务镜像（技术视图）</b> · 上方人工工作清单是日常操作入口</div>
        ${twHuman.slice(0,6).map(x => `<div class="agent-work-row">
          <span class="pill">${esc(x.category || "人工门禁")}</span>
          <b>${esc(x.customer_name || x.customer_id || x.task_id)}</b>
          <span class="act">${esc(x.action || "")}${opportunityContextHtml(x)}</span>
          ${x.customer_id ? `<button class="mini ghost" data-task-worker-open="${esc(x.customer_id)}">打开客户</button>` : ""}
        </div>`).join("")}
      </div>` : ""}
      <div class="agent-work-list task-worker-recent">
        <div class="faint task-worker-section-title"><b>系统审计记录（不是你的待办）</b> · 来自 task_worker 日志，仅供排查</div>
        ${twRecent.length ? twRecent.slice(0,6).map(x => `<div class="agent-work-row">
          <span class="due">${esc((x.changed_at || "").slice(5,16) || "—")}</span>
          <b>${esc(x.customer_name || x.entity_id || "系统")}</b>
          <span class="act">${esc(x.reason || `${x.field || "状态"}：${x.old_value || "—"} → ${x.new_value || "—"}`)}</span>
          ${x.customer_id ? `<button class="mini ghost" data-task-worker-open="${esc(x.customer_id)}">打开客户</button>` : ""}
        </div>`).join("") : '<div class="empty compact">暂无正式自动维护记录；无业务变更的 Orchestrator 周期不会写业务日志。</div>'}
      </div>
    </div>
` : modulePlaceholder("General Task Worker",primary[1])}
    ${agentKnown?`    <div class="card agent-work-card today-agent-card">
      <div class="agent-work-head">
        <div>
          <h3>Agent 工作队列 <span class="n">CRM 决定下一步，Agent 处理到人工门禁为止</span></h3>
          <div class="faint">自动动作只包括：联系人研究/WA核验、无 override 的潜客入 CRM、邮箱 MX 核验、生成一条待审批首触达草稿。不会批准、排程或真实发送。</div>
          <div class="faint">后台自动：${automation.enabled ? "开启" : "关闭"} · 每 ${Math.max(1, Math.round(Number(automation.interval_seconds || 600) / 60))} 分钟 · 每批最多 ${automation.batch_limit || 5} 个 · ${automation.approval_scope==="accounts_aggregate"?"按功能分别计量，详见业务限额设置":automation.approval_scope==="owner"?`${automation.approval_modes?.email==="company"?"公司":"本人"}待审邮件上限 ${automation.approval_email_cap ?? "—"} 封`:"按邮件及 WhatsApp 各自限额控制"}</div>
        </div>
        <div class="row-flex">
          <button class="primary" id="btnAgentWork" ${ac.auto && aw.can_trigger_run !== false ? "" : "disabled"}>立即处理下一批 5 个</button>
          <button class="ghost" id="btnAgentProspects">潜客明细</button>
        </div>
      </div>
      <div class="agent-work-kpis">
        <div><b>${ac.auto || 0}</b><span>可自动处理</span></div>
        <div class="clickable" id="agentHumanKpi"><b>${ac.human || 0}</b><span>需要你处理</span></div>
        <div class="clickable" id="agentApprovalKpi"><b>${ac.approval || 0}</b><span>待审批</span></div>
        <div class="clickable" id="agentAttentionKpi"><b>${ac.attention || 0}</b><span>异常</span></div>
      </div>
      <div class="faint agent-review-backlog">
        自动深挖候选 ${ac.deep_research || 0} 个 · 公司身份待修复 ${ac.identity_repair || 0} 个 · 其余人工复核 ${Math.max(0,(ac.review_backlog || 0)-(ac.identity_repair || 0))} 个
        ${ac.review_backlog ? '<button class="mini ghost" id="btnAgentReviewBacklog">查看剩余 backlog</button>' : ''}
      </div>
      ${autoItems.length ? `<div class="agent-work-list">${autoItems.slice(0,5).map(x => `
        <div class="agent-work-row">
          <span class="pill ${x.state === "recommended" ? "ok" : x.state === "gateway" ? "info" : ""}">${esc(x.state === "recommended" ? "推荐开发" : x.state === "gateway" ? "可转介" : x.state === "deep_research" ? "深挖候选" : "找联系人")}</span>
          <b>${esc(x.company_name || x.source_ref)}</b>
          <span class="act">${esc(x.next_action || "")}${opportunityContextHtml(x)}</span>
        </div>`).join("")}</div>` : '<div class="empty compact">当前没有 Agent 可自动推进的潜客</div>'}
      ${humanItems.length ? `<div class="agent-work-list" id="agentHumanList">
        <div class="faint" style="padding:8px 0 2px"><b>需要你处理</b> · Agent 已自动推进到安全边界</div>
        ${humanItems.slice(0,5).map(x => `
          <div class="agent-work-row">
            <span class="pill">人工门禁</span>
            <b>${esc(x.company_name || x.source_ref)}</b>
            <span class="act">${esc(x.next_action || "")}${opportunityContextHtml(x)}</span>
            ${x.customer_id ? `<button class="mini ghost" data-agent-open="${esc(x.customer_id)}">打开客户</button>` : ""}
          </div>`).join("")}
      </div>` : ""}
      ${lastSummary ? `<div class="agent-last-run faint">最近一轮：处理 ${lastSummary.selected || 0} · 成功推进 ${lastSummary.processed || 0} · 仅研究 ${lastSummary.researched || 0} · 转人工 ${lastSummary.needs_human || 0} · 新增待审批 ${lastSummary.approval_delta || 0} · 剩余自动队列 ${lastSummary.auto_after || 0}</div>` : ""}
    </div>
` : modulePlaceholder("Agent 工作队列",primary[2])}
      </div>
    </details>
    <div class="wt-grid">
      <div class="card wa-card" id="todayWaCard"><h3>现在可发 WhatsApp <span class="n">${wa.counts.now || 0}</span></h3>
        <div class="row-flex" style="margin-bottom:8px">
          <span class="faint">${esc(wa.window.days || "")} ${esc(wa.window.hours || "")} 当地
            · 已过 ${esc(wa.window.wa || "")} · 北京 ${esc((wa.now_bj || "").slice(11, 16))}</span>
          <span class="spacer"></span>
          <label class="chk" title="关掉后列出所有「到点且当地今天未触达」的客户"><input id="waInHours" type="checkbox" ${waFilter.inHours ? "checked" : ""}> 只看工作时间</label>
        </div>
        ${taskRows(wa.items || [], (r) => `
          <div class="taskline">
            <span class="wa-hm">当地 ${esc(r.local ? r.local.local_hm : "—")}</span>
            <span ${openCust(r.id)}>${esc(r.name)}</span>
            <span class="act">${(r.contact && (r.contact.whatsapp || r.contact.phone))
              ? esc((r.contact.name ? r.contact.name + " · " : "") + (r.contact.whatsapp || r.contact.phone))
              : (r.contact && r.contact.name ? esc(r.contact.name) + "（无号码）" : "无联系人")}</span>
            ${(r.contact && (r.contact.whatsapp || r.contact.phone))
              ? `<button class="mini ghost" data-copy="${esc(r.contact.whatsapp || r.contact.phone)}" title="复制号码">复制</button>` : ""}
          </div>`, "此刻没有客户处在可发窗口（或今天都已触达）")}
        ${wa.counts.no_tz ? `<div class="faint" style="margin-top:6px">另有 <b>${wa.counts.no_tz}</b> 家到点但缺时区，无法判定当地时间</div>` : ""}
      </div>

      <div class="card today-action-card" id="todayReplyCard"><h3>客户新回复 · 待处理 <span class="n">${c.reply_pending || 0}</span></h3>
        <div class="faint" style="margin-bottom:6px">已确认归属的真实客户回复会进入这里；处理完成后点“完成”。任何外发仍须单独审批。</div>
        ${taskRows(w.reply_pending || [], (r) => `<div class="taskline">
          <span class="due">新回复</span>
          <span ${openCust(r.customer_id)}>${esc(r.customer_name)}</span>
          <span class="act">${esc(r.action || "")}${opportunityContextHtml(r)}</span>
          <button class="mini primary" data-rreview="${r.id}">处理</button></div>`, "当前没有待处理的新回复")}</div>

      <div class="card today-action-card" id="todayOverdueCard"><h3>真实推进 · 逾期 <span class="n">${c.overdue || 0}</span></h3>
        ${taskRows(w.overdue, (r) => `<div class="taskline">
          <span class="due">${esc(d10(r.due_date))}</span>
          <span ${openCust(r.customer_id)}>${esc(r.customer_name)}</span>
          <span class="act">${esc(todayTaskActionLabel(r))}${opportunityContextHtml(r)}${r.is_p1_attention ? `<div class="faint">P1 · ${esc(p1VerificationLabel(r.p1_latest_conclusion))}${r.p1_latest_checked_at ? ` · ${esc(r.p1_latest_checked_at)}` : ''}</div>` : ''}</span>
          ${r.is_p1_attention ? `<button class="mini primary" data-p1verify="${r.id}">核验记录</button>` : `<button class="mini" data-tdone="${r.id}" data-customer="${esc(r.customer_id || "")}" data-manual="${manualTaskMode(r) ? "1" : "0"}">${manualTaskMode(r) ? "记录结果" : "标记完成"}</button>`}</div>`, "没有逾期项 👍")}</div>

      <div class="card today-action-card" id="todayDueCard"><h3>真实推进 · 今日 <span class="n">${c.due_today || 0}</span></h3>
        ${taskRows(w.due_today, (r) => `<div class="taskline">
          <span class="due today-due-countdown" ${todayTaskCountdownAttrs(r)}>${esc(todayTaskTimeLabel(r))}</span>
          <span ${openCust(r.customer_id)}>${esc(r.customer_name)}</span>
          <span class="act">${esc(r.action || "")}${opportunityContextHtml(r)}${r.is_p1_attention ? `<div class="faint">P1 · ${esc(p1VerificationLabel(r.p1_latest_conclusion))}${r.p1_latest_checked_at ? ` · ${esc(r.p1_latest_checked_at)}` : ''}</div>` : ''}</span>
          ${r.is_p1_attention ? `<button class="mini primary" data-p1verify="${r.id}">核验记录</button>` : `<button class="mini" data-tdone="${r.id}" data-customer="${esc(r.customer_id || "")}" data-manual="${manualTaskMode(r) ? "1" : "0"}">${manualTaskMode(r) ? "记录结果" : "标记完成"}</button>`}</div>`, "今天没有到期的待办")}</div>

      <div class="card" id="todayPlanTodayCard"><h3>今日工作总览 <span class="n">${c.today_work_plan_total != null ? c.today_work_plan_total : (c.planned_today || 0)}</span></h3>
        <div class="faint" style="margin-bottom:8px">
          客户业务节点 <b>${Number(c.planned_today || 0)}</b> 项（优先） ·
          Worker 已可执行研究 <b>${Number(c.today_work_plan_auto || 0)}</b> 项 ·
          已排程邮件 <b>${Number(c.scheduled_today || 0)}</b> 封（非人工待办）。
          仅显示本人业务节点；待审邮件统一在待审批页面处理。
        </div>
        <div class="faint" style="margin-bottom:4px"><b>优先处理 · 客户跟进与商业事项</b></div>
        ${taskRows(w.planned_today || [], (r) => `<div class="taskline">
          <span class="due today-due-countdown" ${todayTaskCountdownAttrs(r)}>${esc(todayTaskTimeLabel(r))}</span>
          <span ${openCust(r.customer_id)}>${esc(r.customer_name)}</span>
          <span class="act">${esc(todayTaskActionLabel(r))}${opportunityContextHtml(r)}</span></div>`, "今天没有业务周期节点")}
        ${(w.processed_today || []).length ? `<details open style="margin-bottom:9px">
          <summary class="faint"><b>本轮已处理 · ${Number(w.counts?.processed_today || w.processed_today.length)} 项</b>（含无新增成果的研究）</summary>
          ${taskRows(w.processed_today, (r) => `<div class="taskline">
            <span class="due">本轮已处理 · ${esc(String(r.processed_at || "").slice(11,16))}</span>
            <span ${openCust(r.customer_id)}>${esc(r.customer_name || "")}</span>
            <span class="act">${esc(r.processing_result === "verified_contact_found" ? "已找到核验联系人，待下一阶段处理" :
              r.processing_result === "non_actionable_contact_only" ? "本轮检查完成，暂无可直接推进联系人" :
              "本轮检查完成：" + (r.processing_result || "无新增成果"))} · 下次复核 ${esc(String(r.due_date || "").slice(0,16))}</span>
          </div>`, "")}</details>` : ""}
        ${w.owner_intake_progress?.total ? `
          <div class="faint" style="margin-bottom:8px">
            <b>本人客户 AI 背调进度：</b>
            已接入 ${Number(w.owner_intake_progress.total)} 家 ·
            背调完成 ${Number(w.owner_intake_progress.done)} 家 ·
            等待官网证据 ${Number(w.owner_intake_progress.needs_evidence)} 家 ·
            排队/重试/处理中 ${Number(w.owner_intake_progress.queued)} 家。
            暂挂不等于已排除；没有可靠官网证据时不会自动发送。
          </div>
        ` : ""}
        ${w.worker_research_backlog ? `
          <div class="faint" style="margin-bottom:6px">
            存量客户自动研究：队列 <b>${Number(w.worker_research_backlog.total || 0)}</b> 项 ·
            已可执行 <b>${Number(w.worker_research_backlog.due_now || 0)}</b> 项 ·
            待重试 ${Number(w.worker_research_backlog.waiting_retry || 0)} 项 ·
            证据观察 ${Number(w.worker_research_backlog.paused_evidence_watch || 0)} 项（其中 ${Number(w.worker_research_backlog.periodic_recheck_due || 0)} 项已到低频复核日期） ·
            今日已处理 ${Number(w.worker_research_backlog.worked_today || 0)} 项 · 按 Worker 周期推进（低频复核每轮最多恢复5项）
            ${w.worker_research_backlog.budget_exhausted ? " · 研究暂缓，保留排队" : ""}
            <span class="faint">（这是 Worker 工作积压，不是客户业务逾期）</span>
            <div class="faint">
              今日实际成果：研究结案 ${Number(w.worker_research_backlog.research_completed_today || 0)} 项 ·
              官网联系人核验通过 ${Number(w.worker_research_backlog.official_contacts_verified_today || 0)} 个 ·
              新建待审批邮件 ${Number(w.worker_research_backlog.approval_drafts_created_today || 0)} 封 ·
              实际发信 ${Number(w.worker_research_backlog.emails_sent_today || 0)} 封
            </div>
          </div>
        ` : ""}
        ${(w.today_work_plan?.auto_priority_preview || []).length ? `
          <details style="margin-bottom:9px">
            <summary class="faint">其次执行 · 存量客户自主研究优先队列（展示前 ${w.today_work_plan.auto_priority_preview.length} 项）</summary>
            ${taskRows(w.today_work_plan.auto_priority_preview, (r) => `
              <div class="taskline">
                <span class="due">Worker</span>
                <span ${openCust(r.customer_id)}>${esc(r.customer_name || "")}</span>
                <span class="act">${esc(r.action || "")}</span>
              </div>`, "")}
            <div class="faint">其余到期研究任务会继续依优先级自动处理，不限制每日研究总项数。</div>
          </details>` : ""}
        </div>

      ${renderTodayOutreachPlanCard(outreachPlanData, openCust, secondary[3])}

      <div class="card" id="todayFollowupCard"><h3>节奏提醒（非待办） <span class="n">${c.followup || 0}</span></h3>\n        <div class="faint" style="margin-bottom:6px">仅表示时间上到了复核节点；Agent 会先核对真实回复、退信和当前上下文，再决定下一步。暂无新增价值本身不会阻止正常跟进，任何外发仍需人工审批。</div>
        ${taskRows(w.followup, (r) => `<div class="taskline">
          <span class="due">停 ${r.days_since_last} 天</span>
          <span ${openCust(r.id)}>${esc(r.name)}</span>
          <span class="act">${esc(r.cadence ? r.cadence.action : "")}</span></div>`,
      "没有到节点的客户")}</div>

      <div class="card" id="todayStaleCard"><h3>已停摆 ≥30 天 <span class="n">${c.stale || 0}</span></h3>
        <div class="faint" style="margin-bottom:6px">SOP §9：第 30 天安静收尾，保留「未来备用供应商」定位</div>
        ${taskRows(w.stale, (r) => `<div class="taskline">
          <span class="due">停 ${r.days_since_last} 天</span>
          <span ${openCust(r.id)}>${esc(r.name)}</span>
          <span class="act">${esc(r.country || "")} ${esc(r.priority || "")}</span></div>`, "无")}</div>

      <div class="card" id="todaySoonCard"><h3>7 天内业务计划 <span class="n">${c.planned_soon != null ? c.planned_soon : (c.soon || 0)}</span></h3>
        <div class="faint" style="margin-bottom:6px">本人未来业务节点，已排程邮件 ${Number(c.scheduled_soon || 0)} 封单独统计；到期后 Worker 仍会先核验回复、退信及重复草稿。</div>
        ${taskRows(w.planned_soon || w.soon || [], (r) => `<div class="taskline">
          <span class="due">${esc(d10(r.plan_due_date || r.due_date))}</span>
          <span ${openCust(r.customer_id)}>${esc(r.customer_name)}</span>
          <span class="act">${esc(r.action || "")}${opportunityContextHtml(r)}</span></div>`, "未来 7 天没有已排期节点")}</div>

      <div class="card" id="todayReadyCard"><h3>可以继续开展 <span class="n">${c.ready || 0}</span></h3>
        <div class="faint" style="margin-bottom:6px">尚未排日期的核验与准备工作，以及暂无持久化 task 的待背调客户；可按优先级开展，发送仍须经过审批</div>
        ${taskRows(w.ready || [], (r) => `<div class="taskline">
          <span ${openCust(r.customer_id)}>${esc(r.customer_name)}</span>
          <span class="act">${esc(r.action || "")}${opportunityContextHtml(r)}</span>
          ${r.virtual ? '<span class="pill">动态</span>' : `<button class="mini" data-tdone="${r.id}" data-customer="${esc(r.customer_id || "")}" data-manual="${manualTaskMode(r) ? "1" : "0"}">${manualTaskMode(r) ? "记录结果" : "完成"}</button>`}</div>`, "当前没有可继续开展的未排期工作")}</div>

      <div class="card" id="todayWaitingCard"><h3>监控 / 等待（非待办） <span class="n">${c.waiting || 0}</span></h3>
        <div class="faint" style="margin-bottom:6px">这里只保存等待客户、只读核验、低频观察、系统异常和人工门禁；不会计入主待办，也不会被“继续下一个待办”选中</div>
        ${taskRows(w.waiting || [], (r) => `<div class="taskline">
          <span class="due">${esc(r.due_date ? d10(r.due_date) : "等待")}</span>
          <span ${openCust(r.customer_id)}>${esc(r.customer_name)}</span>
          <span class="act">${esc(r.action || "")}${opportunityContextHtml(r)}</span></div>`, "无")}</div>

      <div class="card" id="todayInfoCard"><h3>线索备注 <span class="n">${c.info || 0}</span></h3>
        <div class="faint" style="margin-bottom:6px">从原表「下次动作」里识别出的非动作型备注，仅作背景</div>
        ${taskRows(w.info, (r) => `<div class="taskline">
          <span ${openCust(r.customer_id)}>${esc(r.customer_name)}</span>
          <span class="act">${esc(r.action || "")}${opportunityContextHtml(r)}</span></div>`, "无")}</div>

      <div class="card linkedin-card"><h3>领英联系 <span class="n">${c.linkedin || 0}</span></h3>
        <div class="faint" style="margin-bottom:6px">所有已经进入 LinkedIn / 领英触达阶段的 open 待办统一汇总在这里；原来的到期提醒仍保留。</div>
        ${taskRows(w.linkedin || [], (r) => `<div class="taskline">
          <span class="due">${esc(r.due_date ? d10(r.due_date) : "未排期")}</span>
          <span ${openCust(r.customer_id)}>${esc(r.customer_name)}</span>
          <span class="act">${esc(r.action || "")}${opportunityContextHtml(r)}</span>
          ${r.linkedin_url ? `<button class="mini primary" data-linkedin="${esc(r.linkedin_url)}">打开领英</button>` : `<span class="pill">无直链</span>`}
        </div>`, "当前没有进入领英联系阶段的客户")}
        <details><summary>采购相关人物线索（尚未核实可用邮箱）</summary>
          <div class="faint">只供人工核实与联系，不代表已确认任职或允许自动外联；不计入已准备发送任务。</div>
          <div id="linkedinProcurementLeads" class="faint">展开读取…</div>
        </details></div>
    </div>`;

  bindTodayLoadControls(body);
  const leadBox=$("#linkedinProcurementLeads");
  leadBox?.closest("details")?.addEventListener("toggle",async()=>{
    if(!leadBox.closest("details").open||leadBox.dataset.loaded==="1")return;
    try{
      const data=await api('/api/discovery/procurement-first-v3');
      const rows=data.linkedin_leads||[];
      leadBox.innerHTML='<div>待核实人物线索 '+rows.length+' 条</div>'+rows.map(r=>
        '<div class="taskline"><span>'+esc(r.customer_id)+' · '+esc(r.company)+'</span><span class="act">'+esc(r.name)+' · '+esc(r.role||"职位待核实")+
        ' · <span class="faint">现任及邮箱待核</span></span>'+
        (r.linkedin_url?'<button class="mini" data-lead-url="'+esc(r.linkedin_url)+'">打开公开领英线索</button>':'<span class="faint">按公司及姓名人工搜索</span>')+'</div>').join("");
      $$("[data-lead-url]",leadBox).forEach(b=>b.addEventListener("click",()=>window.open(b.dataset.leadUrl,"_blank","noopener,noreferrer")));
      leadBox.dataset.loaded="1";
    }catch(err){leadBox.textContent="采购人物线索读取失败："+err.message;}
  });
  scheduleTodayAdvanceCountdowns();
  $$("[data-today-category-review]",body).forEach(b=>b.addEventListener("click",async()=>{
    try { await openProspectForCategoryReview(b.dataset.todayCategoryReview); }
    catch(e){toast("打开潜客审核失败："+e.message,"bad");}
  }));
  $$("[data-business-all-prospects]",body).forEach(b=>b.addEventListener("click",()=>{
    const view=$("#prospectWorkView");
    if(view)view.value="all";
    for(const key of ["#prospectRunScope","#prospectBuyerFitFilter","#prospectSourceFilter"]){
      const select=$(key);
      if(select)select.value="all";
    }
    const search=$("#prospectQ");
    if(search)search.value="";
    setView("prospects");
  }));
  if (hadContent) requestAnimationFrame(() => window.scrollTo(0, savedScrollY));

  $$("[data-open]").forEach((el) => el.addEventListener("click", () => {
    openCustomerFromAnywhere(el.dataset.open);
  }));
  $$("[data-rreview]").forEach((b) => b.addEventListener("click", () => openReplyReview(b.dataset.rreview)));
  $$("#todayBody [data-p1verify]").forEach((b) => b.addEventListener("click", () => openP1Verification(b.dataset.p1verify)));
  $$("[data-tdone]").forEach((b) => b.addEventListener("click", async () => {
    if (b.dataset.manual === "1" && b.dataset.customer) {
      await openCustomerFromAnywhere(b.dataset.customer);
      openSendCompleteForm(b.dataset.tdone);
      return;
    }
    await guard(() => patch(`/api/tasks/${b.dataset.tdone}`, { status: "done" }), "已完成");
    renderToday(); loadStats();
  }));
  $$("#todayBody [data-copy]").forEach((b) => b.addEventListener("click", (e) => {
    e.stopPropagation(); copy(b.dataset.copy);
  }));
  $$("#todayBody [data-linkedin]").forEach((b) => b.addEventListener("click", (e) => {
    e.stopPropagation();
    window.open(b.dataset.linkedin, "_blank", "noopener,noreferrer");
  }));
  const agentBtn = $("#btnAgentWork");
  if (agentBtn) agentBtn.addEventListener("click", async () => {
    agentBtn.disabled = true;
    const old = agentBtn.textContent;
    agentBtn.textContent = "处理中…";
    const out = await guard(() => post("/api/agent-work/process", { limit: 5 }));
    if (!out) {
      agentBtn.disabled = false;
      agentBtn.textContent = old;
      return;
    }
    const s = out.summary || {};
    toast(`Agent 本轮：处理 ${s.selected || 0}，推进 ${s.processed || 0}，转人工 ${s.needs_human || 0}，新增待审批 ${s.approval_delta || 0}`, s.errors ? "bad" : "ok");
    await renderToday();
    await loadStats();
  });
  $("#btnAgentProspects")?.addEventListener("click", () => setView("prospects"));
  $("#btnAgentReviewBacklog")?.addEventListener("click", () => {
    const view = $("#prospectWorkView");
    if (view) view.value = "review";
    setView("prospects");
  });
  $("#agentHumanKpi")?.addEventListener("click", () => {
    $("#agentHumanList")?.scrollIntoView({ behavior: "smooth", block: "center" });
  });
  $$("[data-agent-open]", body).forEach((b) => b.addEventListener("click", async () => {
    await openCustomerFromAnywhere(b.dataset.agentOpen, b.dataset.agentOpportunity || null);
  }));
  $("#agentApprovalKpi")?.addEventListener("click", () => setView("approvals"));
  $("#agentAttentionKpi")?.addEventListener("click", () => setView("attention"));
  $("#taskWorkerApprovalKpi")?.addEventListener("click", () => setView("approvals"));
  $("#taskWorkerHumanKpi")?.addEventListener("click", () => {
    $("#taskWorkerHumanList")?.scrollIntoView({ behavior: "smooth", block: "center" });
  });
  $("#taskWorkerAiKpi")?.addEventListener("click", () => {
    $("#taskWorkerAiList")?.scrollIntoView({ behavior: "smooth", block: "center" });
  });
  $$("[data-task-worker-open]", body).forEach((b) => b.addEventListener("click", async () => {
    await openCustomerFromAnywhere(b.dataset.taskWorkerOpen, b.dataset.taskWorkerOpportunity || null);
  }));
  $$("[data-open-opportunity]", body).forEach((el) => {
    const open = async () => openCustomerFromAnywhere(el.dataset.opportunityCustomer, el.dataset.openOpportunity);
    el.addEventListener("click", open);
    el.addEventListener("keydown", (e) => {
      if (e.key !== "Enter" && e.key !== " ") return;
      e.preventDefault(); open();
    });
  });
  $$("[data-today-target]", body).forEach((b) => {
    const jump = () => {
      const target = document.getElementById(b.dataset.todayTarget);
      if (target) target.scrollIntoView({ behavior: "smooth", block: "start" });
    };
    b.addEventListener("click", jump);
    if (b.getAttribute("role") === "button") b.addEventListener("keydown", (e) => {
      if (e.key !== "Enter" && e.key !== " ") return;
      e.preventDefault(); jump();
    });
  });
  $$("[data-today-view]", body).forEach((b) => b.addEventListener("click", () => setView(b.dataset.todayView)));
  const waChk = $("#waInHours");
  if (waChk) waChk.addEventListener("change", () => {
    waFilter.inHours = waChk.checked; renderToday();
  });
  $("#btnDigest").addEventListener("click", async () => {
    const d = await guard(() => api("/api/digest"));
    $("#modal").className = "modal";
    $("#modal").innerHTML = `<div class="modal-card">
      <h3>每日待办汇总 · ${esc(d.date)}</h3>
      <textarea id="dtext" rows="20" style="font:12px/1.6 ui-monospace,Menlo,monospace">${esc(d.markdown)}</textarea>
      <div class="modal-actions">
        <button id="dcopy" class="ghost">复制</button>
        <button id="dclose" class="primary">关闭</button></div></div>`;
    $("#dcopy").addEventListener("click", () => copy($("#dtext").value));
    $("#dclose").addEventListener("click", closeModal);
  });

}

/* ============================================================
 * 三、看板
 * ============================================================ */
let boardCommercialKey = "quoted";

function commercialBoardItemsHtml(category) {
  const items = Array.isArray(category?.items) ? category.items : [];
  if (!items.length) return `<div class="faint" style="padding:8px 2px">当前没有「${esc(category?.label || "商业进展")}」客户。</div>`;
  return `<div class="board-commercial-list">${items.map((c) => {
    const stage = c.stage_label || "";
    const quoteCount = Number(c.quote_count || 0);
    const products = (c.quoted_products || c.product_codes || []).slice(0, 6);
    const title = c.title || "";
    const date = String(c.latest_quote_at || c.commercial_updated_at || "").slice(0, 10);
    const meta = [c.country || "—", c.priority || "", stage].filter(Boolean).join(" · ");
    const detail = c.commercial_type === "quoted"
      ? `${quoteCount} 条报价${products.length ? ` · ${products.map(esc).join(" / ")}` : ""}${date ? ` · 最近 ${esc(date)}` : ""}`
      : `${title ? esc(title) : esc(stage || "活跃商机")}${quoteCount ? ` · 已报价 ${quoteCount} 条` : ""}${date ? ` · ${esc(date)}` : ""}`;
    return `<div class="bcard commercial-bcard" data-open="${esc(c.id)}">
      <div class="nm">${esc(c.name)}</div>
      <div class="mt">${esc(meta)}</div>
      <div class="commercial-detail">${detail}</div>
    </div>`;
  }).join("")}</div>`;
}

async function renderBoard() {
  const body = $("#boardBody");
  body.innerHTML = `<div class="empty">加载中…</div>`;
  let b, s;
  try { [b, s] = await Promise.all([api("/api/board?limit_per_col=40"), api("/api/stats")]); } catch (e) { body.innerHTML = `<div class="empty">加载失败：${esc(e.message)}</div>`; return; }
  const p = s.p1 || {};
  const commercial = b.commercial_progress || {};
  const commercialCategories = Array.isArray(commercial.categories) ? commercial.categories : [];
  const rc = p.open_risk_counts || {};
  const riskButtons = Object.entries(rc).filter(([,n])=>Number(n)>0).sort((a,b)=>Number(b[1])-Number(a[1])).map(([k,n])=>`<button class="ghost" data-board-p1-risk="${esc(k)}">${esc(p1RiskLabel(k))} <b>${n}</b></button>`).join('');
  const p1Summary = `<div class="card"><div class="row-flex"><h3>P1 风险</h3><button class="mini" data-board-p1="">查看全部历史</button></div><div class="row-flex"><button class="ghost" data-board-p1="open">当前开放 <b>${p.open || 0}</b></button><button class="ghost" data-board-p1="waiting_result">等待最终结果 <b>${p.waiting_result || 0}</b></button><button class="ghost" data-board-p1="retry_failed">重排失败 <b>${p.retry_failed || 0}</b></button><button class="ghost" data-board-p1="closed">历史闭环 <b>${p.closed || 0}</b></button></div>${riskButtons ? `<div class="faint" style="margin-top:8px">当前开放风险类型</div><div class="row-flex">${riskButtons}</div>` : '<div class="faint" style="margin-top:8px">当前没有开放 P1 风险类型。</div>'}<div class="faint">P1 只统计系统高风险异常任务；等待结果和重排失败不会因为重新排程而提前收口。</div></div>`;
  const activeCommercial = commercialCategories.find((x) => x.key === boardCommercialKey) || null;
  const commercialSummary = `<div class="card board-commercial-card">
    <div class="row-flex"><div><h3>商业进展</h3><div class="faint">报价看真实报价台账；“有兴趣”只认正向活跃商机，不把普通客户回复算进去。</div></div></div>
    <div class="board-commercial-buttons">${commercialCategories.map((x) => `<button class="ghost ${x.key === boardCommercialKey ? "active" : ""}" data-board-commercial="${esc(x.key)}">${esc(x.label)} <b>${Number(x.n || 0)}</b></button>`).join("")}</div>
    <div id="boardCommercialResults">${activeCommercial ? commercialBoardItemsHtml(activeCommercial) : '<div class="faint" style="padding:8px 2px">点击上方类别查看客户。</div>'}</div>
  </div>`;
  body.innerHTML = commercialSummary + p1Summary + `<div class="board">` + b.columns.map((col) => `
    <div class="bcol">
      <h4>${esc(col.status)} <span class="n">${col.n} · ${esc(col.stage)}</span></h4>
      <div class="bl">${col.items.map((c) => `
        <div class="bcard ${c.need_followup ? "need" : ""}" data-open="${c.id}">
          <div class="nm">${esc(c.name)}</div>
          <div class="mt">${esc(c.country || "—")} ${c.priority ? "· " + esc(c.priority) : ""}
            ${c.days_since_last != null ? " · " + c.days_since_last + " 天前" : ""}</div>
        </div>`).join("") || `<div class="faint" style="padding:6px">无</div>`}</div>
    </div>`).join("") + `</div>`;
  const bindCommercialCustomers = () => $$(".commercial-bcard", body).forEach((el) => el.addEventListener("click", () => openCustomerFromAnywhere(el.dataset.open)));
  bindCommercialCustomers();
  $$("[data-board-commercial]", body).forEach((el) => el.addEventListener("click", () => {
    const key = el.dataset.boardCommercial;
    boardCommercialKey = boardCommercialKey === key ? null : key;
    $$("[data-board-commercial]", body).forEach((b) => b.classList.toggle("active", b.dataset.boardCommercial === boardCommercialKey));
    const target = $("#boardCommercialResults");
    const category = commercialCategories.find((x) => x.key === boardCommercialKey);
    if (target) target.innerHTML = category ? commercialBoardItemsHtml(category) : '<div class="faint" style="padding:8px 2px">点击上方类别查看客户。</div>';
    bindCommercialCustomers();
  }));
  $$("[data-board-p1]", body).forEach((el) => el.addEventListener("click", () => {
    const v = el.dataset.boardP1;
    currentTool = "p1-history";
    p1HistoryPreset = v === "open" ? { status: "open" } : v === "closed" ? { status: "done" } : v ? { phase: v } : {};
    setView("tools");
  }));
  $$("[data-board-p1-risk]", body).forEach((el) => el.addEventListener("click", () => {
    currentTool = "p1-history";
    p1HistoryPreset = { status: "open", risk_code: el.dataset.boardP1Risk };
    setView("tools");
  }));
  $$(".bcard", body).forEach((el) => el.addEventListener("click", () => {
    openCustomerFromAnywhere(el.dataset.open);
  }));
}

/* ============================================================
 * 四、检索
 * ============================================================ */
let searchTimer;
async function runSearch() {
  const q = $("#sq").value.trim();
  const body = $("#searchBody");
  if (!q) { body.innerHTML = `<div class="empty">输入关键字开始检索</div>`; return; }
  let r;
  try { r = await api("/api/search?q=" + encodeURIComponent(q)); }
  catch (e) { body.innerHTML = `<div class="empty">检索失败：${esc(e.message)}</div>`; return; }
  if (!r.items.length) { body.innerHTML = `<div class="empty">没有命中「${esc(q)}」</div>`; return; }
  body.innerHTML = `<div class="faint" style="margin-bottom:8px">命中 ${r.total} 条事件</div>` +
    r.items.map((h) => `<div class="hit" data-open="${h.customer_id}">
      <div class="h"><b>${esc(h.customer_name)}</b>
        <span class="faint">${esc(h.country || "")}</span>
        <span class="pill st">${esc(h.event_type || "")}</span>
        <span class="faint">${esc(CH[h.channel] || h.channel)} ${h.direction === "in" ? "客户回复" : "我方发出"}</span>
        <span class="faint">${esc(String(h.occurred_at_bj || "").slice(0, 10))}</span></div>
      ${h.subject ? `<div class="snip">主题：${esc(h.subject)}</div>` : ""}
      <div class="snip">${(h.snip || "").replace(/「/g, '<span class="hl">').replace(/」/g, "</span>")}</div>
    </div>`).join("");
  $$(".hit").forEach((el) => el.addEventListener("click", () => {
    openCustomerFromAnywhere(el.dataset.open);
  }));
}

/* ============================================================
 * 五、工具
 * ============================================================ */
let currentTool = "dossier";
let toolRenderVersion = 0;
let mailboxRefreshTimer = null;

async function loadToolWebsiteInquiries() {
  const body = $("#toolsBody");
  body.innerHTML = '<section class="card" id="websiteInquiryMonitor">' +
    '<div id="websiteInquiryStatus">官网询盘：正在查询澜晶网站同步状态…</div>' +
    '</section>';
  await renderWebsiteInquiryMonitor();
}

function renderTool(t) {
  currentTool = t;
  const version = ++toolRenderVersion;
  $$(".subtab").forEach((b) => b.classList.toggle("active", b.dataset.tool === t));
  const body = $("#toolsBody");
  body.innerHTML = `<div class="empty">加载中…</div>`;
  const loader = ({
    "website-inquiries": loadToolWebsiteInquiries,
    dossier: loadToolDossier, quotes: loadToolQuotes, gaps: loadToolGaps,
    dups: loadToolDups, "country-admission": loadToolCountryAdmission,
    products: loadToolProducts, imports: loadToolImports,
    "customer-intake": loadToolCustomerIntake,
    "email-address-check": loadToolEmailAddressCheck,
    "email-engagement-ops": loadToolEmailEngagementOps,
    "employee-mailboxes": typeof loadToolEmployeeMailboxes === "function"
      ? loadToolEmployeeMailboxes : () => {
          body.innerHTML = '<div class="alert warn">员工管理组件暂时不可用，请刷新页面后重试。</div>';
        },
    "smtp-settings": typeof loadToolSmtpSettings === "function"
      ? loadToolSmtpSettings : () => {
          body.textContent = "邮箱设置组件暂不可用，请刷新页面后重试。";
        },
    bounces: loadToolBounces, replies: loadToolReplies, "ai-replies": loadToolAIReplies, "ai-provider": loadToolAIProvider, "email-signature": loadToolEmailSignature, followups: loadToolFollowups, "p1-history": loadToolP1History, backups: loadToolBackups,
  }[t]);
  if (!loader) {
    body.innerHTML = `<div class="empty">未知工具</div>`;
    return;
  }
  const loadingTimeout = setTimeout(() => {
    if (version !== toolRenderVersion || currentTool !== t || currentView !== "tools") return;
    if (body.textContent.trim() !== "加载中…") return;
    body.innerHTML = `<div class="alert warn" role="alert">工具读取时间较长，请检查网络连接或重新加载。</div>
      <button class="ghost" id="retryToolLoad" type="button">重新加载</button>`;
    body.querySelector("#retryToolLoad")?.addEventListener("click", () => renderTool(t));
  }, 15000);
  // Tool loaders are async; an endpoint error previously left the permanent
  // "加载中…" placeholder with an unhandled rejection. Every employee uses
  // exactly the same loader and error recovery (no Iris-specific exception).
  Promise.resolve().then(loader).catch((error) => {
    if (version !== toolRenderVersion || currentTool !== t || currentView !== "tools") return;
    const message = esc(error?.message || String(error) || "未知错误");
    const alert = `<div class="alert bad" role="alert">工具「${esc(
      $$(".subtab").find((b) => b.dataset.tool === t)?.textContent || t
    )}」加载失败：${message}。请点击重新加载。</div>
      <button class="ghost" id="retryToolLoad" type="button">重新加载</button>`;
    if (body.textContent.trim() === "加载中…" || !body.firstElementChild) {
      body.innerHTML = alert;
    } else {
      const notice = document.createElement("div");
      notice.innerHTML = alert;
      body.prepend(notice);
    }
    body.querySelector("#retryToolLoad")?.addEventListener("click", () => renderTool(t));
  }).finally(() => clearTimeout(loadingTimeout));
}

async function loadToolEmailEngagementOps() {
  const body = $("#toolsBody");
  // This is an owner-only operations tool. The backend independently enforces owner
  // authentication; a hidden tab is never an authorization boundary.
  const [state, edge, switches] = await Promise.all([
    api("/api/employee-workspace/engagement/v1/status", { cache: "no-store" }),
    api("/api/employee-workspace/engagement/v1/edge-sync", { cache: "no-store" }),
    api("/api/employee-workspace/engagement/v1/switches", { cache: "no-store" }),
  ]);
  const counts = edge.counts || {};
  const health = edge.health || {};
  const outstanding = Number(health.outstanding ??
    (Number(counts.pending || 0) + Number(counts.failed || 0)));
  const ageSeconds = health.oldest_unsynced_age_seconds;
  const age = ageSeconds == null ? "—" : Number(ageSeconds) >= 3600
    ? `${(Number(ageSeconds) / 3600).toFixed(1)} 小时`
    : `${Math.ceil(Number(ageSeconds) / 60)} 分钟`;
  const level = health.state || (outstanding ? "catching_up" : "healthy");
  const labels = { healthy: "云端已同步", catching_up: "云端暂存 / 追补中",
    warning: "积压超过 1 小时", critical: "云端同步异常",
    unverified: "定时任务心跳待确认" };
  const label = labels[level] || "同步状态待复核";
  const pill = level === "healthy" ? "ok" : level === "catching_up" ? "warn" : "bad";
  const cronProblem = ["stale", "unavailable"].includes(health.cron_state);
  const mode = String(state.tracking_mode || "off");
  const globalAllowed = !!switches.global_enabled;
  const runtimeReady = !!(state.schema_ready && state.enabled && switches.switches_ready);
  const globallyLive = globalAllowed && mode === "live";
  const liveConfigured = runtimeReady && globallyLive;
  const runtimeScope = !globalAllowed ? "全局关闭"
    : mode === "live" ? (runtimeReady ? "正式客户追踪开启" : "已开启，边缘服务不可用")
    : mode === "owner_test" ? "仅限自测，等待手动开启正式追踪"
    : mode === "test" ? "隔离测试环境"
    : "未开启";
  const scopePill = liveConfigured ? "ok" : mode === "owner_test" && runtimeReady ? "warn" : "bad";
  const bj = (value) => {
    if (!value) return "—";
    const date = new Date(value);
    if (!Number.isFinite(date.getTime())) return "—";
    return new Intl.DateTimeFormat("zh-CN", {timeZone:"Asia/Shanghai",dateStyle:"short",
      timeStyle:"medium",hour12:false}).format(date) + "（北京）";
  };
  body.innerHTML = `<div class="card">
    <div class="row-flex"><h3>邮件追踪 · 云端同步状态</h3><button class="mini" id="refreshEmailEngagementOps">刷新</button></div>
    <div class="row-flex" style="margin-top:10px">
      <b>正式追踪总开关：${globallyLive ? "开启" : "关闭"}</b>
      <button class="mini" id="toggleGlobalEmailEngagement">${globallyLive ? "关闭全部追踪" : "开启正式追踪"}</button>
      <span class="faint">这是实际运行开关：开启后，符合条件的草稿在一次人工确认中自动准备追踪并批准最终版本；关闭停止采集并撤销旧令牌。客户单独关闭优先，不自动发信。</span>
    </div>
    <div class="row-flex" style="margin-top:10px">
      <span class="pill ${pill}">${esc(label)}</span>
      <span class="pill ${scopePill}">实际范围：${esc(runtimeScope)}</span>
      <span class="pill">实际后端模式：${esc(mode)}</span>
      <span class="pill ${liveConfigured ? "ok" : "warn"}">正式客户追踪：${liveConfigured ? "运行中" : "未运行"}</span>
    </div>
    ${!liveConfigured ? `<div class="alert warn" style="margin-top:10px">当前未运行正式客户追踪。${mode === "owner_test" ? "点击“开启正式追踪”后将由本人激活正式模式。" : mode === "live" ? "边缘服务暂不可用，请检查服务后刷新。" : "点击“开启正式追踪”后将由本人激活正式模式。"}</div>` : ""}
    <div class="today-pool-metrics" style="margin-top:12px">
      <div><b>${outstanding}</b><span>待追补总数</span></div>
      <div><b>${Number(counts.pending || 0)}</b><span>待同步</span></div>
      <div><b>${Number(counts.failed || 0)}</b><span>重试中</span></div>
      <div><b>${Number(counts.synced || 0)}</b><span>已同步</span></div>
    </div>
    <div class="faint" style="margin-top:12px">最早未同步：${esc(bj(edge.oldest_pending_utc))} · 积压时长：${esc(age)}</div>
    <div class="faint">最近成功同步：${esc(bj(edge.last_synced_utc))} · Cloudflare 每 5 分钟尝试补传</div>
    <div class="faint">云端 Cron：${esc(({running:"运行中",stale:"心跳过期",unavailable:"状态不可用",unknown:"尚未记录"})[health.cron_state] || "未确认")} · 最近一次：${esc(bj(health.last_cron_utc))}</div>
    ${cronProblem
      ? `<div class="alert bad">云端定时任务连续约 15 分钟未确认运行。即使待同步数量为零，也需检查 Cloudflare Cron、KV 和 Worker 日志。</div>`
      : level === "critical" || level === "warning"
      ? `<div class="alert bad">Cloudflare 正保留待同步事件。检查 Mac 唤醒、CRM 4180、Tunnel 网络和云端同步日志；不要重新发送原邮件。</div>`
      : level === "unverified" ? `<div class="alert warn">尚未观测到云端 Cron 心跳。请等待一轮五分钟调度后刷新；仍未出现则检查 Cloudflare 定时触发。</div>`
      : outstanding ? `<div class="alert warn">事件仍安全暂存在云端，恢复后会按事件编号幂等补传。</div>`
      : `<div class="faint" style="margin-top:10px">当前没有云端积压。此状态仅代表已捕获的技术请求已回传，不代表收件人真实阅读。</div>`}
    <details style="margin-top:14px"><summary>上线约束和事件保留说明</summary>
      <p class="faint">仅 Alex 可查看运维汇总，不展示客户身份或追踪 token。Mac 休眠时仍由 Cloudflare D1 暂存。</p>
      <p class="faint">Cloudflare 已同步事件保留 90 天，超期由定时任务分批清理；待同步和失败事件不因该期限被删除。</p>
      <p class="faint">图片请求可能来自邮箱代理、预取或安全扫描；不得据此判定客户阅读或购买意向。</p>
    </details>
    <details style="margin-top:10px"><summary>如何确认已经退出测试模式</summary>
      <p class="faint">开启后重新读取后端：实际后端模式必须显示 <code>live</code>，总开关为“开启”，正式客户追踪为“运行中”。<code>owner_test</code> 或 <code>test</code> 都不是正式运行。</p>
      <p class="faint">这仅证明正式配置生效；还要用经过确认的受控测试收件人核验实际邮件链接 → Cloudflare D1 → CRM 事件回传，才能证明端到端真实生效。不会自动发送测试邮件。</p>
    </details>
  </div>`;
  $("#refreshEmailEngagementOps")?.addEventListener("click", () => loadToolEmailEngagementOps());
  $("#toggleGlobalEmailEngagement")?.addEventListener("click", async () => {
    const next = !globallyLive;
    if (!confirm(next
      ? "确认实际开启正式客户邮件追踪？后端将从自测切换到 live，客户单独关闭优先；本操作不发信、不批准草稿。"
      : "确认关闭所有正式追踪并撤销已创建的追踪令牌？旧链接仍可跳转；以后重新开启也不会恢复旧令牌。")) return;
    const button = $("#toggleGlobalEmailEngagement");
    button.disabled = true;
    try {
      const result = await post("/api/employee-workspace/engagement/v1/switches",
        { enabled: next });
      toast(`追踪已${next ? "开启（" + (result.tracking_mode || "待核实") + "）" : "关闭"}；撤销旧令牌 ${result.revoked_existing || 0} 封`, "ok");
      loadToolEmailEngagementOps();
    } catch (e) {
      toast("全局追踪切换失败：" + e.message, "bad");
      button.disabled = false;
    }
  });
}

function loadToolEmailAddressCheck() {
  const body = $("#toolsBody");
  body.innerHTML = `
    <div class="card">
      <h3>邮件地址基础检查</h3>
      <p class="faint">粘贴一个邮箱地址，检查格式、MX，并查看所有已登录同事共享的退信风险类型和原因。</p>
      <form id="emailAddressCheckForm" class="row-flex" style="gap:10px;flex-wrap:wrap;margin:12px 0">
        <input id="emailAddressCheckInput" type="email" inputmode="email" autocomplete="off"
          placeholder="例如 purchasing@example.com" aria-label="待检查邮箱地址"
          maxlength="254" required style="flex:1;min-width:220px" />
        <button class="primary" id="emailAddressCheckButton" type="submit">检查邮箱</button>
      </form>
      <div class="faint">只检查一个地址；不发送测试邮件，不修改客户记录，也不会自动解除任何禁发限制。</div>
      <div id="emailAddressCheckResult" aria-live="polite"></div>
    </div>`;
  $("#emailAddressCheckForm").addEventListener("submit",async event=>{
    event.preventDefault();
    const email=$("#emailAddressCheckInput").value.trim();
    if(!email)return;
    const button=$("#emailAddressCheckButton");
    const container=$("#emailAddressCheckResult");
    button.disabled=true;
    button.textContent="正在检查…";
    container.innerHTML='<div class="faint" style="margin-top:14px">正在查询 DNS 和 CRM 历史记录…</div>';
    try{
      const out=await post("/api/tools/email-address-check",{email});
      if(currentView!=="tools" || currentTool!=="email-address-check")return;
      const r=out.report||{};
      const cls=r.status==="blocked"?"bad":"warn";
      const mxText=r.mx_status==="ok"?"正常":r.mx_status==="none"?"无可用 MX":r.mx_status==="error"?"查询异常":"未确认";
      container.innerHTML=`
        <div class="alert ${cls}" style="margin-top:16px">
          <b>${esc(r.label||"检查完成")}</b>
          <div style="margin-top:6px">${esc(r.email||email)}</div>
          <div class="sub" style="margin-top:6px">${esc(r.reason||"")}</div>
        </div>
        <div class="card" style="margin:12px 0 0">
          <div class="who">邮箱格式：${r.syntax_ok?"通过":"不通过"} · 域名 MX：${mxText}</div>
          ${(r.mx_records||[]).length ? `<div class="faint" style="margin-top:7px">MX 服务器：${r.mx_records.map(esc).join("、")}</div>`:""}
          <div class="who" style="margin-top:10px">CRM 已收录历史：匹配联系人 ${Number(r.matched_contacts||0)} · 禁联记录 ${Number(r.known_suppressed_contacts||0)} · 投递失败 ${Number(r.known_permanent_bounces||0)} · 其中收件人不存在 ${Number(r.recipient_not_found_count||0)} · 临时失败 ${Number(r.known_temporary_failures||0)}</div>
          ${(r.bounce_reasons||[]).length ? `<div style="margin-top:12px"><b>已确认的收件服务器退信原因（所有员工可见）</b></div>
            <div class="stack" style="margin-top:7px">${r.bounce_reasons.map(x=>`<div class="card" style="padding:9px;margin-bottom:6px">
              <b>${esc(x.label||"投递失败")}</b>
              <div class="faint" style="margin-top:4px">${x.smtp_reply_code?"SMTP "+esc(x.smtp_reply_code)+" · ":""}${x.dsn_status?"DSN "+esc(x.dsn_status)+" · ":""}${esc(x.occurred_at||"时间未知")}</div>
              <div style="margin-top:4px">${esc(x.explanation||"")}</div>
            </div>`).join("")}</div>`:""}
          ${r.latest_temporary_failure?`<div class="faint" style="margin-top:7px">最近临时失败：${esc(r.latest_temporary_failure)}</div>`:""}
          <div class="faint" style="margin-top:10px">邮箱账号是否存在：<b>只有收件人不存在类服务器退信可提供否定证据</b>。其他情况下 MX 正常不代表可以投递。结果只依据已同步记录，未收录不代表从未退信；只共享退信类型、代码、时间，不共享同事的邮件内容。</div>
        </div>`;
    }catch(err){
      if(currentView==="tools" && currentTool==="email-address-check"){
        container.innerHTML=`<div class="alert bad" style="margin-top:14px">检查失败：${esc(err.message||"请求失败，请重试")}</div>`;
      }
    }finally{
      button.disabled=false;button.textContent="检查邮箱";
    }
  });
}

async function loadToolCustomerIntake() {
  const body = $("#toolsBody");
  const report = await guard(() => api("/api/intake/overview"));
  if (!report) return;
  const crmApi = await api("/api/my/crm-api-tokens").catch(() => null);
  const counts = report.counts || {};
  const researchCounts = report.research_counts || {};
  const trialCounts = report.trial_counts || {};
  const reviewable = (s) => s === "pending" || s === "possible_duplicate";
  const statusLabel = {
    pending:"待核验", possible_duplicate:"疑似重复 · 待人工判断",
    existing:"已有客户", created_hold:"已建档 · 背调或首封待审", rejected:"已拒绝"
  };
  const researchLabel = {
    pending:"已排入官网背调", running:"官网背调执行中",
    retry:"官网暂未完成 · 待重试", done:"官网初步背调已保存",
    needs_human:"官网研究需人工处理",cancelled:"研究任务已取消"
  };
  body.innerHTML = `
    <div class="card">
      <h3>客户接入中心 <span class="n">人工新增与外部 Agent 共用去重、归属和审核</span></h3>
      <div class="row-flex" style="gap:10px;flex-wrap:wrap;margin:10px 0">
        <span class="pill">接收 ${Number(report.total||0)}</span>
        <span class="pill">待审核 ${Number(counts.pending||0)+Number(counts.possible_duplicate||0)}</span>
        <span class="pill">已建档 ${Number(counts.created_hold||0)}</span>
        <span class="pill">命中已有 ${Number(counts.existing||0)}</span>
      </div>
      <div class="faint">本人自动开发进度：官网研究完成 ${Number(researchCounts.done||0)} · 官网取证需处理 ${Number(researchCounts.needs_human||0)} · 首封待审批 ${Number(trialCounts.awaiting_approval||0)} · 首封准备未通过 ${Number(trialCounts.needs_human||0)}。未取得官网与邮箱证据的客户仍不能发信。</div>
      <div class="alert warn">新增公司不会自动发送任何邮件。外部 Agent 不能更改客户负责人、邮件发件人或绕过审核。仅知道网址时不推断公司全名。</div>
      <div class="row-flex" style="gap:9px;flex-wrap:wrap">
        <button class="primary" id="intakeAddCustomer">＋ 快速添加客户</button>
        <button class="ghost" id="intakeOpenGuide">？四种添加方式 · 操作教程</button>
        <button class="ghost" id="intakeOpenAgentGuide">复制 AI Agent 录入提示词</button>
      </div>
    </div>
    <div class="card">
      <h3>完整 CRM API Token <span class="n">与本人网页登录权限一致</span></h3>
      <div class="alert warn">该 Token 可调用当前账号在网页上有权使用的 CRM API，包括有权审批、定时或发送的操作。请仅交给可信 Agent，以密钥方式保存；原有人工审批与收件人、发件人、安全检查仍由后端执行。切勿使用旧的客户接入 ljint_ Token 代替。</div>
      <div class="faint">调用：Authorization: Bearer ljapi_… · HTTPS CRM 地址 + 原有 /api/ 路径。每个 Token 绑定当前账号，密码更改或账号停用后自动失效，支持单独撤销。</div>
      <div class="row-flex" style="gap:8px;flex-wrap:wrap;margin:10px 0;align-items:center">
        <span class="faint">免登录公开接口文档（可直接交给 Agent 读取）：</span>
        <a class="ghost" href="/api-docs" target="_blank" rel="noopener">交互式文档 (/api-docs)</a>
        <a class="ghost" href="/api-docs.md" target="_blank" rel="noopener">Markdown (/api-docs.md)</a>
        <a class="ghost" href="/api-docs.json" target="_blank" rel="noopener">JSON (/api-docs.json)</a>
        <a class="ghost" href="/api-docs/openapi.json" target="_blank" rel="noopener">OpenAPI 3.1</a>
        <a class="ghost" href="/llms.txt" target="_blank" rel="noopener">llms.txt</a>
        <button class="ghost" id="crmApiCopyAgentPrompt">复制 Agent 免传文档提示词</button>
      </div>
      <div class="row-flex" style="gap:8px;flex-wrap:wrap;margin:12px 0">
        <input id="crmApiTokenName" placeholder="用途，例如 Alex CRM Agent" style="min-width:200px;flex:1">
        <select id="crmApiTokenDays">
          <option value="30">有效 30 天</option>
          <option value="90">有效 90 天</option>
          <option value="7">有效 7 天</option>
        </select>
        <button class="primary" id="crmApiTokenCreate" ${crmApi?"":"disabled"}>生成完整 API Token</button>
      </div>
      <div id="crmApiTokenNew"></div>
      <h4 style="margin:14px 0 8px">本人 API Token</h4>
      ${(crmApi?.tokens||[]).map(t=>`<div class="crow">
        <b>${esc(t.name)}</b> <span class="faint">${esc(t.id)} · 到期 ${esc(t.expires_at)} · 已调用 ${Number(t.total_calls||0)} 次</span>
        <span class="faint">${t.revoked_at?"已撤销":t.expired?"已过期":"有效"} · 最近使用 ${esc(t.last_used_at||"无")}</span>
        ${t.revoked_at?"":`<button class="ghost" data-crm-token-revoke="${esc(t.id)}">撤销</button>`}
      </div>`).join("")||'<div class="faint">尚未签发完整 CRM API Token</div>'}
    </div>
    <div class="card">
      <h3>外部 Agent API <span class="n">仅用于客户线索接入，与上方完整 CRM API Token 不通用</span></h3>
      <div class="faint">接入地址：POST /api/v1/integrations/customers · Authorization: Bearer &lt;token&gt;</div>
      <div class="row-flex" style="gap:8px;flex-wrap:wrap;margin:12px 0">
        <input id="intakeAgentName" placeholder="Agent 名称，例如 AI Lead Finder" style="min-width:200px;flex:1">
        <select id="intakeAgentPermission">
          <option value="direct">直接创建客户 · 自动去重、自动背调并准备开发信</option>
          <option value="submit">先提交线索 · 人工审核后建档</option>
        </select>
        <button class="primary" id="intakeCreateToken" ${report.can_issue_token === false ? "disabled title='员工 Agent Token 签发尚未通过独立授权验收'" : ""}>生成 Token</button>
      </div>
      ${report.can_issue_token === false ? '<div class="faint">当前员工的 Agent Token 签发尚未启用。</div>' : ''}
      <div class="faint">不设每日提交次数上限；默认 90 天有效。直接建档后自动进入现有 AI Worker 背调与开发信待审批流程。明文 Token 仅生成时显示一次，请保存在 Agent 密钥管理器。</div>
      <div id="intakeNewToken"></div>
      <h4 style="margin:14px 0 8px">现有 Agent 令牌</h4>
      ${(report.tokens||[]).map(t=>`<div class="crow">
        <b>${esc(t.label)}</b> <span class="faint">${esc(t.permission==="direct"?"直接建档":"提交审核")} · 累计 ${Number(t.total_calls||0)} 次 · 到期 ${esc(t.expires_at)}</span>
        <span class="faint">${t.revoked_at?"已撤销":"不限次数 · 累计调用 "+Number(t.total_calls||0)+" 次"}</span>
        <div class="faint">线索 ${Number(t.funnel?.leads||0)} · 命中已有 ${Number(t.funnel?.duplicates||0)} · 建档 ${Number(t.funnel?.created||0)} · 待审核 ${Number(t.funnel?.pending||0)}
          · 草稿客户 ${Number(t.funnel?.accounts_with_drafts||0)} · 已发客户 ${Number(t.funnel?.accounts_with_sends||0)} · 回复客户 ${Number(t.funnel?.accounts_with_replies||0)}</div>
        ${t.revoked_at || report.can_revoke_token !== true ? "" : `<button class="ghost" data-intake-revoke="${esc(t.id)}">撤销</button>`}
      </div>`).join("")||'<div class="faint">尚未签发 Agent Token</div>'}
    </div>
    <div class="card">
      <h3>客户接入记录 <span class="n">最近 100 条 · 仅显示本人接入记录</span></h3>
      ${(report.submissions||[]).map(s=>`<div class="hit" style="margin:8px 0">
        <div class="row-flex" style="justify-content:space-between;gap:10px">
          <b>${esc(s.name||s.domain||"未命名公司")}</b>
          <span class="pill">${esc(statusLabel[s.status]||s.status)}</span>
        </div>
        <div class="faint">${esc(s.country||"国家待核")} · ${esc(s.domain||"暂无官网")} · ${esc(s.agent_name||"人工新增")} · ${esc(s.created_at||"")}</div>
        ${s.progress?`<div class="faint">背调进度：<b>${Number(s.progress.completed)}/${Number(s.progress.total)}（${Number(s.progress.progress_percent)}%）</b> · ${esc(s.progress.headline||"")} · ${s.progress.trial_ready_for_review?"首封草稿待本人审批":s.progress.ready_for_outreach?"可进入开发":"尚未获得发信许可"}</div>
          <div class="faint">下一步：${esc(s.progress.next_action_owner||"等待 CRM 自主研究")} ${s.progress.next_retry_at?" · 计划重试 "+esc(s.progress.next_retry_at):""}</div>
          ${s.progress.trial_blocker_detail && !s.progress.trial_ready_for_review?`<div class="faint">阻断说明：${esc(s.progress.trial_blocker_detail)}</div>`:""}`:""}
        ${s.official_contact_email?`<div class="faint">已提供官网邮箱（待核实）：${esc(s.official_contact_email)}${s.official_contact_url?" · 已附官网出处":""}</div>`:""}
        ${s.research_status?`<div class="faint">官网 Worker：${esc(researchLabel[s.research_status]||s.research_status)} · 尝试 ${Number(s.research_attempts||0)} 次${s.research_error?" · "+esc(s.research_error):""}</div>`:""}
        ${s.notes?`<div class="faint">${esc(s.notes)}</div>`:""}
        ${parseList(s.products_json).length?`<div class="faint">建议产品：${esc(parseList(s.products_json).join(", "))}（未核实需求）</div>`:""}
        ${parseList(s.evidence_json).length?`<div class="faint">证据：
          ${parseList(s.evidence_json).map(url=>`<a href="${esc(url)}" target="_blank" rel="noopener noreferrer">${esc(url.length>75?url.slice(0,75)+"…":url)}</a>`).join(" · ")}
        </div>`:""}
        <div class="row-flex" style="gap:8px;margin-top:8px">
          ${s.customer_id?`<button class="ghost" data-intake-open="${esc(s.customer_id)}">查看客户</button>`:""}
          ${reviewable(s.status)?`
            <button class="primary" data-intake-approve="${esc(s.id)}" data-intake-name="${esc(s.name||"")}" ${report.can_review_intake === false ? "disabled title='员工客户接入审核尚未开放'" : ""}>核实并加入</button>
            <button class="ghost" data-intake-reject="${esc(s.id)}" ${report.can_review_intake === false ? "disabled title='员工客户接入审核尚未开放'" : ""}>拒绝</button>`:""}
        </div>
      </div>`).join("")||'<div class="faint">暂无接入记录</div>'}
    </div>`;
  $("#intakeAddCustomer").addEventListener("click", openCustomerForm);
  $("#intakeOpenGuide").addEventListener("click", () => openCustomerIntakeGuide("overview"));
  $("#intakeOpenAgentGuide").addEventListener("click", () => openCustomerIntakeGuide("agent"));
  $("#crmApiCopyAgentPrompt")?.addEventListener("click", async () => {
    const base = window.location.origin;
    const prompt = `你将通过 Qingdao Lanjing Chemical CRM HTTP API（${base}）协助工作。请先直接读取免登录公开接口文档：${base}/llms.txt 与 ${base}/api-docs.md（需要精确字段结构时读取 ${base}/api-docs/openapi.json 或 ${base}/api-docs.json?q=关键词）。Token 单独提供，请求头使用 Authorization: Bearer <token>，切勿回显 Token。所有写操作前先查重并读取完整客户上下文；未经我明确授权，严禁批准、排程或发送邮件/WhatsApp，严禁删除/合并客户或改动禁联状态。`;
    try {
      await navigator.clipboard.writeText(prompt);
      toast("已复制 Agent 免传文档提示词", "ok");
    } catch (_) {
      window.prompt("复制以下提示词给 Agent：", prompt);
    }
  });
  $("#crmApiTokenCreate").addEventListener("click",async(ev)=>{
    const name=$("#crmApiTokenName").value.trim();
    if(!name){toast("请填写 Token 用途","bad");return;}
    ev.currentTarget.disabled=true;
    try{
      const result=await post("/api/my/crm-api-tokens",{
        name,valid_days:Number($("#crmApiTokenDays").value)
      });
      await loadToolCustomerIntake();
      $("#crmApiTokenNew").innerHTML=`<div class="alert warn">
        <b>此密钥仅显示一次，请立即保存，切勿截图或公开发送</b>
        <textarea id="crmApiTokenOnce" readonly rows="3" style="width:100%;margin:8px 0">${esc(result.token)}</textarea>
        <button class="ghost" id="crmApiTokenCopy">复制 Token</button>
      </div>`;
      $("#crmApiTokenCopy").addEventListener("click",async()=>{
        try{await navigator.clipboard.writeText(result.token);toast("已复制","ok");}
        catch(e){$("#crmApiTokenOnce").select();toast("请手动复制","bad");}
      });
    }catch(e){toast("签发失败："+e.message,"bad");button.disabled=false;}
  });
  body.querySelectorAll("[data-crm-token-revoke]").forEach(b=>b.addEventListener("click",async()=>{
    if(!window.confirm("立即撤销此 CRM API Token？对应 Agent 将失去账号访问权限。"))return;
    try{await post("/api/my/crm-api-tokens/"+encodeURIComponent(b.dataset.crmTokenRevoke)+"/revoke",{});
        await loadToolCustomerIntake();}
    catch(e){toast("撤销失败："+e.message,"bad");}
  }));
  $("#intakeCreateToken").addEventListener("click", async (ev)=>{
    const label = $("#intakeAgentName").value.trim();
    if (!label) { toast("请填写 Agent 名称","bad"); return; }
    ev.currentTarget.disabled = true;
    try {
      const result = await post("/api/intake/tokens", {
        label, permission: $("#intakeAgentPermission").value
      });
      const token = result.token;
      await loadToolCustomerIntake();
      const slot=$("#intakeNewToken");
      slot.innerHTML = `<div class="alert warn">
        <b>请立即复制 Token（关闭后无法再次查看）</b>
        <textarea id="intakeTokenOnce" readonly rows="3" style="width:100%;margin:8px 0">${esc(token)}</textarea>
        <button class="ghost" id="intakeCopyToken">复制 Token</button>
      </div>`;
      $("#intakeCopyToken").addEventListener("click",async()=>{
        try { await navigator.clipboard.writeText(token); toast("已复制","ok"); }
        catch(e) { $("#intakeTokenOnce").select(); toast("请手动复制选中的内容","bad"); }
      });
    } catch (e) { toast("生成失败："+e.message,"bad"); ev.currentTarget.disabled = false; }
  });
  body.querySelectorAll("[data-intake-revoke]").forEach(b=>b.addEventListener("click",async()=>{
    if (!window.confirm("确认永久撤销此 Agent 的 API Token？")) return;
    try { await post("/api/intake/tokens/"+encodeURIComponent(b.dataset.intakeRevoke)+"/revoke",{}); await loadToolCustomerIntake(); }
    catch(e) { toast("撤销失败："+e.message,"bad"); }
  }));
  body.querySelectorAll("[data-intake-open]").forEach(b=>b.addEventListener("click",()=>openCustomerFromAnywhere(b.dataset.intakeOpen)));
  body.querySelectorAll("[data-intake-approve]").forEach(b=>b.addEventListener("click",async()=>{
    const original = b.dataset.intakeName;
    const company_name = window.prompt("请确认真实公司全名（不接受仅凭官网域名猜测）",original||"");
    if (company_name===null) return;
    if (!company_name.trim()) { toast("必须确认公司名称","bad"); return; }
    try { await post("/api/intake/submissions/"+encodeURIComponent(b.dataset.intakeApprove)+"/approve",{company_name:company_name.trim()}); await loadToolCustomerIntake(); }
    catch(e) { toast("审核失败："+e.message,"bad"); }
  }));
  body.querySelectorAll("[data-intake-reject]").forEach(b=>b.addEventListener("click",async()=>{
    const reason=window.prompt("拒绝原因");
    if (!reason?.trim()) return;
    try { await post("/api/intake/submissions/"+encodeURIComponent(b.dataset.intakeReject)+"/reject",{reason:reason.trim()}); await loadToolCustomerIntake(); }
    catch(e) { toast("拒绝失败："+e.message,"bad"); }
  }));
}

async function loadToolCountryAdmission() {
  const body = $("#toolsBody");
  const data = await guard(() => api("/api/lanjing/country-admission/preview"));
  if (!data) return;
  const counts = data.counts || {};
  const list = (rows, detail) => (rows || []).map((c) =>
    `<div class="crow"><b>${esc(c.name || c.id)}</b>
      <span class="faint">${esc(c.id)} · ${esc(c.country || "国别待核")}${detail(c)}</span></div>`
  ).join("") || '<div class="faint">无待调整项目</div>';
  const pending = Object.values(counts).reduce((n, x) => n + Number(x || 0), 0);
  body.innerHTML = `
    <div class="card">
      <h3>澜晶客户国家准入 · ${esc(data.version || "")}</h3>
      <div class="alert warn">公司级排除仅限中国、俄罗斯、伊朗；其他国家不继承洛可旧公司的禁联和迁移暂停。重复客户只保留澜晶主档。真实邮箱退订、直接拒绝、无效地址及邮件人工审批仍受保护。本操作不会发信、编稿或调用 AI。</div>
      <div class="row-flex" style="margin:12px 0">
        <span class="pill">可恢复 ${Number(counts.release || 0)}</span>
        <span class="pill">主档归并 ${Number(counts.merge_aliases || 0)}</span>
        <span class="pill">国家排除规范化 ${Number(counts.country_exclude || 0)}</span>
        <span class="pill">国别待查 ${Number(counts.unknown_country || 0)}</span>
      </div>
      <details open><summary>解除旧公司限制</summary>${list(data.release, () => "")}</details>
      <details><summary>归并到已开发的澜晶主档</summary>${list(data.merge_aliases, (c) => " → " + esc(c.canonical_id || ""))}</details>
      <details><summary>中国 / 俄罗斯 / 伊朗排除</summary>${list(data.country_exclude, () => "")}</details>
      <details><summary>国家未知，仅继续内部核实</summary>${list(data.unknown_country, () => "")}</details>
      <div class="row-flex" style="margin-top:14px">
        <button class="primary" id="countryAdmissionApprove" ${pending && data.can_apply !== false ? "" : "disabled title='公司准入策略调整需要管理员权限'"}>批准应用当前准入策略</button>
        <span class="faint">必须由登录 CRM 的用户点击批准；后台监控不会更改客户排除状态</span>
      </div>
    </div>`;
  $("#countryAdmissionApprove")?.addEventListener("click", async (ev) => {
    if (!window.confirm("确认按澜晶独立国家规则调整客户状态？中国、俄罗斯、伊朗排除；其他国家仅解除历史公司级限制并归并重复客户。不会发送邮件。")) return;
    ev.currentTarget.disabled = true;
    try {
      const result = await guard(() => post("/api/lanjing/country-admission/apply", {
        confirmed: true, expected_policy: data.version,
      }));
      if (!result) return;
      toast(`国家规则已应用：恢复 ${result.released?.length || 0}，归并 ${result.merged?.length || 0}，国家排除 ${result.excluded?.length || 0}`, "ok");
      await loadToolCountryAdmission();
    } finally {
      ev.currentTarget.disabled = false;
    }
  });
}

async function loadSalesOnboardingAdminPanel(body, session) {
  if (session?.user?.role !== "admin" || !session?.multi_user_enabled) return;
  const report = await guard(() => api("/api/sales-onboarding/readiness"));
  if (!report) return;
  const prior = body.querySelector("#salesOnboardingPanel");
  if (prior) prior.remove();
  const panel = document.createElement("div");
  panel.id = "salesOnboardingPanel";
  panel.className = "card";
  panel.innerHTML = `
    <h3>员工账号与独立邮箱（管理员）</h3>
    <div class="alert warn">先登记员工（默认暂停、邮箱禁用）；本人设置独立登录凭据并完成 Email MCP 归属核验后，才能单独启用登录。登录启用不等于授权发信。</div>
    <div class="row-flex" style="justify-content:flex-start;gap:8px;flex-wrap:wrap">
      <input id="salesStageUser" autocomplete="off" placeholder="员工登录名" style="max-width:155px">
      <input id="salesStageName" autocomplete="off" placeholder="员工显示名称" style="max-width:155px">
      <input id="salesStageEmail" autocomplete="off" type="email" placeholder="专属邮箱" style="min-width:225px;flex:1">
      <button id="salesStageBtn" class="ghost">登记员工（禁用状态）</button>
    </div>
    <div id="salesStageNotice" style="margin-top:8px"></div>
    <div class="faint" style="margin:12px 0">已登记员工：${(report.accounts || []).length} · 可发信员工（仅配置检查）：${Number(report.eligible_staff_count || 0)}</div>
    ${(report.accounts || []).length ? report.accounts.map((a,i) => `
      <div class="hit" data-stage-row="${i}">
        <b>${esc(a.display_name || a.username)} · ${esc(a.username)}</b>
        <div class="faint">邮箱：${esc(a.mailbox || "未绑定")} · 登录：${esc(a.status)} · ${a.blockers?.length ? "未就绪" : "配置已就绪"}</div>
        <div class="faint">待完善：${esc((a.blockers || []).join("、") || "无")}</div>
        <div class="row-flex" style="justify-content:flex-start;margin-top:8px;gap:8px">
          <input type="number" min="4192" max="65535" placeholder="Email MCP 本地端口" data-sales-port="${i}" style="max-width:185px" ${a.status === "active" ? "disabled" : ""}>
          <button class="ghost" data-sales-check="${i}" ${a.status === "active" ? "disabled" : ""}>核验真实邮箱</button>
          <button class="ghost" data-sales-crm-only="${i}" ${a.status === "active" ? "disabled" : ""}>仅启用 CRM 登录（不连接邮箱）</button>
          <button class="ghost" data-sales-activate="${i}" ${a.status === "active" ? "disabled" : ""}>启用登录（邮箱仍禁发）</button>
          <button class="ghost" data-sales-suspend="${i}" ${a.status !== "active" ? "disabled" : ""}>暂停此员工</button>
        </div>
        <div data-sales-result="${i}" style="margin-top:8px"></div>
      </div>`).join("") : '<div class="faint">当前没有额外员工。Alex 原有客户仍全部归 Alex。</div>'}
    <div class="faint">暂停操作不会自动撤销已经在外部 MCP 排程的邮件；如有外部定时任务，系统会提示另行核对。</div>`;
  body.appendChild(panel);
  const frozenReview=document.createElement("div");
  frozenReview.className="card";
  frozenReview.innerHTML='<h3>暂停员工外部邮件核验</h3><button class="ghost" id="frozenJobLoad">查看原邮箱定时任务</button><div id="frozenJobItems"></div>';
  panel.appendChild(frozenReview);
  frozenReview.querySelector("#frozenJobLoad").addEventListener("click",async()=>{
    const response=await guard(()=>api("/api/sales-onboarding/suspended-email-jobs"));
    if (!response)return;
    const jobs=response.items||[];
    const view=frozenReview.querySelector("#frozenJobItems");
    view.innerHTML=jobs.map(job=>`<div class="hit"><b>${esc(job.email_id)}</b>
      <div class="faint">原邮箱：${esc(job.original_sender||"未知")}；
      本地：${esc(job.crm_status)}；远端：${esc(job.remote_status||"待核查")}</div>
      <button class="ghost" data-frozen-check="${esc(job.email_id)}">只读核查</button>
      <button class="ghost" data-frozen-cancel="${esc(job.email_id)}"
        ${job.original_status==="scheduled"&&job.crm_status==="scheduled"&&job.review_state==="needs_review"?"":"disabled"}>确认取消</button>
      </div>`).join("")||'<div class="faint">没有需核验的暂停员工排程。</div>';
    for(const job of jobs){
      view.querySelectorAll("[data-frozen-check]").forEach(button=>{
        if(button.dataset.frozenCheck!==job.email_id)return;
        button.addEventListener("click",async()=>{
          const result=await guard(()=>api("/api/sales-onboarding/suspended-email-jobs/"+encodeURIComponent(job.email_id)+"/inspect",{method:"POST"}));
          if(result)toast("原邮箱远端状态："+result.remote_status,"ok");
        });
      });
      view.querySelectorAll("[data-frozen-cancel]").forEach(button=>{
        if(button.dataset.frozenCancel!==job.email_id)return;
        button.addEventListener("click",async()=>{
          if(!window.confirm("确认在原邮箱取消该定时任务？不恢复草稿。"))return;
          const result=await guard(()=>api("/api/sales-onboarding/suspended-email-jobs/"+encodeURIComponent(job.email_id)+"/cancel",{
            method:"POST",headers:{"Content-Type":"application/json"},
            body:JSON.stringify({confirmation:"CANCEL "+job.email_id})}));
          if(result)toast("原邮箱确认取消；未创建新草稿","ok");
        });
      });
    }
  });

  const send = (endpoint, payload) => api(endpoint, {
    method:"POST", headers:{"Content-Type":"application/json"},body:JSON.stringify(payload),
  });
  const stage = panel.querySelector("#salesStageBtn");
  stage.addEventListener("click", async () => {
    const username=panel.querySelector("#salesStageUser").value.trim();
    const display_name=panel.querySelector("#salesStageName").value.trim();
    const email=panel.querySelector("#salesStageEmail").value.trim();
    const notice=panel.querySelector("#salesStageNotice");
    if (!username || !display_name || !email) {
      notice.innerHTML='<div class="alert warn">请填写员工登录名、姓名和专属邮箱。</div>';
      return;
    }
    if (!window.confirm(`确定登记 ${display_name} 吗？账号将保持暂停，邮箱禁止发送。`)) return;
    stage.disabled=true;
    try {
      await send("/api/sales-onboarding/stage",{username,display_name,email});
      toast("员工已登记，账号与发信均未启用","ok");
      await loadToolPersonalEmailSignature(session);
    } catch(err) {notice.innerHTML=`<div class="alert bad">${esc(err.message || err)}</div>`;}
    finally {stage.disabled=false;}
  });
  for (const [i, a] of (report.accounts || []).entries()) {
    const node=panel.querySelector(`[data-stage-row="${i}"]`);
    const notice=node.querySelector(`[data-sales-result="${i}"]`);
    const portValue=() => Number(node.querySelector(`[data-sales-port="${i}"]`).value || 0);
    const show=(message,ok) => {notice.innerHTML=`<div class="alert ${ok?"ok":"bad"}">${esc(message)}</div>`;};
    const perform=async (endpoint,payload) => {
      try {
        const result=await send(endpoint,payload);
        const pending=result.original_external_jobs_unchanged || {};
        const warning=result.external_schedules_require_manual_review ?
          "；原外部定时邮件仍需人工核对：" + JSON.stringify(pending) : "";
        show((result.identity_verified ? "真实邮箱身份匹配；尚未启用任何发信。" :
          result.reason || "已保存操作") + warning,true);
        if (endpoint.endsWith("/activate-login") || endpoint.endsWith("/activate-crm-only") || endpoint.endsWith("/suspend"))
          await loadToolPersonalEmailSignature(session);
      } catch(err) {show(err.message || String(err),false);}
    };
    node.querySelector(`[data-sales-check="${i}"]`).addEventListener("click", () => {
      if (portValue()<4192) return show("请填写已授权的本机 MCP 端口。",false);
      perform("/api/sales-onboarding/shadow-email-health",
              {account_id:a.mailbox_account_id,local_port:portValue()});
    });
    node.querySelector(`[data-sales-crm-only="${i}"]`).addEventListener("click", () => {
      if (!window.confirm(`仅启用 ${a.username} 的 CRM 登录？不连接邮箱或 WhatsApp，所有业务写入继续关闭。`)) return;
      perform("/api/sales-onboarding/activate-crm-only",{
        user_id:a.user_id,account_id:a.mailbox_account_id,
        confirmation:"ACTIVATE CRM ONLY "+a.username,
      });
    });
    node.querySelector(`[data-sales-activate="${i}"]`).addEventListener("click", () => {
      if (portValue()<4192) return show("请填写已授权的本机 MCP 端口。",false);
      if (!window.confirm(`启用 ${a.username} 的登录？邮箱仍保持禁发。`)) return;
      perform("/api/sales-onboarding/activate-login",{
        user_id:a.user_id,account_id:a.mailbox_account_id,local_port:portValue(),
        confirmation:"ACTIVATE LOGIN "+a.username,
      });
    });
    node.querySelector(`[data-sales-suspend="${i}"]`).addEventListener("click", () => {
      if (!window.confirm(`暂停 ${a.username} 的登录和新发信？已在外部排程的邮件不会自动取消。`)) return;
      perform("/api/sales-onboarding/suspend",{
        user_id:a.user_id,confirmation:"SUSPEND "+a.username,
      });
    });
  }
}

async function loadToolPersonalEmailSignature(session) {
  const body = $("#toolsBody");
  const accountsData = await guard(() => api("/api/email-accounts/mine"));
  if (!accountsData) return;
  const accounts = accountsData.accounts || [];
  if (!accounts.length) {
    body.innerHTML = `<div class="card"><h3>个人邮箱</h3><div class="alert warn">当前账号尚未绑定独立邮箱。请由管理员核验邮箱实际归属与 MCP 连接后启用；不会自动使用 Alex 邮箱。</div></div>`;
    await loadSalesOnboardingAdminPanel(body, session);
    return;
  }
  let current = accounts[0];
  const renderAccount = async (account) => {
    current = account;
    const rootPath = `/api/email-accounts/${encodeURIComponent(account.id)}`;
    const [signatureResult,readinessResult] = await Promise.allSettled([
      api(rootPath + "/signature"),
      api(rootPath + "/commissioning-dossier"),
    ]);
    if (currentTool !== "email-signature" || currentView !== "tools" || current !== account) return;
    if (signatureResult.status !== "fulfilled") {
      throw signatureResult.reason || new Error("无法读取当前员工的邮件签名");
    }
    const info = signatureResult.value;
    // Readiness diagnostics must never prevent an owner from viewing or
    // editing their own existing signature. Preserve an explicit warning.
    const readiness = readinessResult.status === "fulfilled"
      ? readinessResult.value
      : {
          mailbox_address:account.address_normalized,
          signature_configured:!!info.signature?.configured,
          signature_version:Number(info.signature?.version || 0),
          identity_verified:account.verification_status==="verified",
          transport_ready:false,bridge_identity_confirmed:false,
          release_switches:{},reconcile_candidates:0,
          personal_outbox_by_status:{},
          blockers:[{code:"readiness_temporarily_unavailable",
            message:"邮箱连接状态读取失败，请稍后重新检查。签名仍可独立查看和编辑。"}],
        };
    const signature = info.signature || {};
    const verified = account.verification_status === "verified" && account.transport_status === "ready";
    const formatReadiness = (state) => {
      const blockerItems = (state.blockers || []).filter(item => !String(item.code || "").startsWith("flag_disabled:"));
      const flags = state.release_switches || {};
      const on = Object.values(flags).filter(Boolean).length;
      const count = Object.keys(flags).length;
      return `
        <h4>个人邮箱正式准入 · 只读</h4>
        <div class="faint">本人邮箱：${esc(state.mailbox_address || account.address_normalized)} · 签名：${state.signature_configured ? "已设置（版本 " + Number(state.signature_version) + "）" : "尚未设置"} · 本人邮件：${Object.values(state.personal_outbox_by_status || {}).reduce((a,b) => a + Number(b || 0),0)} 封</div>
        <div class="faint" style="margin-top:6px">${state.identity_verified ? "✓ 发件身份已核验" : "× 发件身份未核验"} · ${state.transport_ready ? "✓ 邮件服务配置就绪" : "× 邮件服务未就绪"} · ${state.bridge_identity_confirmed ? "✓ 邮箱服务身份一致" : "× 邮箱服务身份待核实"}</div>
        <div class="faint" style="margin-top:6px">发布门禁：${on}/${count} 已开启 · 本人审批：${state.can_approve ? "已开放" : "待满足前置条件"} · 定时通道：${state.can_schedule ? "已就绪" : "未就绪"} · 历史待对账：${Number(state.reconcile_candidates || 0)} 封</div>
        ${blockerItems.map(item => `<div class="alert warn" style="margin-top:6px">${esc(item.message)}</div>`).join("")}
        <div class="faint" style="margin-top:8px">这些检查仅用于识别未完成的配置，不会自动开通发信、批准邮件或启动队列。</div>`;
    };
    body.innerHTML = `
      <div class="card personal-signature-editor">
        <h3>个人邮箱与签名</h3>
        <label class="full">我的邮箱
          <select id="personalEmailSelector" style="width:100%">
            ${accounts.map(a => `<option value="${esc(a.id)}" ${a.id === account.id ? "selected" : ""}>${esc(a.address_normalized)}${a.is_default ? "（默认）" : ""}</option>`).join("")}
          </select>
        </label>
        <div class="faint" style="margin:10px 0">邮箱归属：${esc(account.address_normalized)} · 身份核验：${esc(account.verification_status)} · MCP：${esc(account.transport_status)} · 待核验来信：${Number(account.pending_inbound_review || 0)}</div>
        <div class="card" id="personalMailboxReadiness" style="margin:12px 0;padding:12px">${formatReadiness(readiness)}</div>
        ${session.user?.role==="sales" ? `
        <div class="card" style="margin:12px 0;padding:12px">
          <h4>连接本人独立收件服务</h4>
          <div class="faint">先在本机部署与上方邮箱一致的独立只读邮件服务，再选择其专用端口。系统会核验邮箱身份和 IMAP 读取，不保存邮箱密码，也不开放发送。</div>
          <div class="row-flex" style="gap:8px;margin-top:10px;flex-wrap:wrap">
            <select id="selfMailboxBridgePort" aria-label="独立邮箱服务端口">
              ${Array.from({length:16},(_,i)=>4200+i).map(p=>`<option value="${p}">${p}</option>`).join("")}
            </select>
            <button class="ghost" id="selfMailboxConnect">验证并连接</button>
            <button class="ghost" id="selfMailboxDisconnect">断开独立连接</button>
            <button class="ghost" id="selfMailboxReconnect">授权重新连接</button>
          </div>
          <div id="selfMailboxConnectionStatus" class="faint" style="margin-top:8px">当前已连接的邮箱不会被新配置覆盖；旧的 Iris 4193 端口不允许自助抢占。</div>
        </div>` : ""}
        ${verified ? "" : '<div class="alert warn">当前邮箱尚未完成真实身份或连接验收。可编辑签名，但不得使用此邮箱发信。</div>'}
        <div class="alert warn">公司统一管理左侧 Logo、白色背景及整体排版。每位员工都在此维护自己发件邮箱的个人签名文字。保存后将用于后续新邮件，并安全同步至本人尚未排程/发送的待审核草稿（原线程跟进与回复的引用原文及线程头保持字节不变）；已排程和已发送邮件不会改变。</div>
        <label class="full" style="margin-top:12px">Logo 右侧文字
          <textarea id="personalSignatureText" rows="8" maxlength="5000" style="width:100%;margin-top:5px">${esc(signature.signature_text || "")}</textarea>
        </label>
        <div class="row-flex" style="margin-top:12px">
          <button class="ghost" id="personalSignaturePreview">预览当前输入</button>
          <button class="primary" id="personalSignatureSave">保存我的签名</button>
          <button class="ghost" id="personalInboundReview">查看待核验来信（${Number(account.pending_inbound_review || 0)}）</button>
        </div>
        <div id="personalSignatureNotice" style="margin-top:10px"></div>
      </div>
      <div class="card">
        <h3>实际发送效果预览 <span id="personalSignatureVersion" class="n">已保存版本 ${Number(signature.version || 0)}</span></h3>
        <div class="faint">使用与邮件正文、SMTP HTML 构建相同的签名模板；“预览当前输入”不保存或更改任何已审批邮件。</div>
        <div id="personalSignatureLogoStatus" class="faint" role="status"></div>
        <iframe id="personalSignatureFrame" class="email-preview-frame" sandbox title="本人邮箱签名预览" style="min-height:180px"></iframe>
      </div>
      <div class="card" id="personalInboundReviewPanel" style="display:none"></div>`;
    const frame = $("#personalSignatureFrame");
    const showSignaturePreview = (html, text, versionLabel) => {
      void setEmailPreviewFrame(frame,{ body_html: html || "", body_text: text || "" });
      emailPreviewLogoStatus(html, $("#personalSignatureLogoStatus"));
      $("#personalSignatureVersion").textContent = versionLabel;
    };
    showSignaturePreview(signature.signature_html, signature.signature_text,
                         "已保存版本 " + Number(signature.version || 0));
    $("#personalSignaturePreview").addEventListener("click", async () => {
      const previewButton=$("#personalSignaturePreview");
      previewButton.disabled=true;
      try {
        const rendered=await api(rootPath + "/signature/preview",{
          method:"POST",headers:{"Content-Type":"application/json"},
          body:JSON.stringify({
            signature_text:$("#personalSignatureText").value,
            show_logo:true,
          }),
        });
        showSignaturePreview(rendered.preview_html,rendered.signature_text,"当前输入（尚未保存）");
      } catch (e) {
        $("#personalSignatureNotice").innerHTML =
          '<div class="alert bad">预览失败：'+esc(e.message||e)+'</div>';
      } finally {
        previewButton.disabled=false;
      }
    });
    $("#personalEmailSelector").addEventListener("change", (event) => {
      const chosen = accounts.find(a => a.id === event.target.value);
      if (chosen) renderAccount(chosen);
    });
    const connect=$("#selfMailboxConnect"),disconnect=$("#selfMailboxDisconnect"),reconnect=$("#selfMailboxReconnect");
    if(reconnect)reconnect.addEventListener("click",async()=>{
      reconnect.disabled=true;
      try{
        await api("/api/employee-workspace/channels/email/reconnect-request",{
          method:"POST",headers:{"Content-Type":"application/json"},body:"{}"});
        $("#selfMailboxConnectionStatus").textContent="已允许重新核验本人只读邮箱服务；请检查服务后点击验证并连接，仍禁止发信。";
      }catch(e){
        $("#selfMailboxConnectionStatus").textContent="重新授权失败："+String(e.message||e);
      }finally{reconnect.disabled=false;}
    });
    if(connect)connect.addEventListener("click",async()=>{
      connect.disabled=true;
      try{
        const port=Number($("#selfMailboxBridgePort").value);
        await api("/api/employee-workspace/channels/email/connect",{
          method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({port})});
        const newAccounts=await api("/api/email-accounts/mine");
        await renderAccount((newAccounts.accounts||[]).find(a=>a.id===account.id)||account);
        toast("本人独立收件服务连接成功，仍禁止发信","ok");
      }catch(e){
        $("#selfMailboxConnectionStatus").textContent="连接失败："+String(e.message||e);
        connect.disabled=false;
      }
    });
    if(disconnect)disconnect.addEventListener("click",async()=>{
      if(!window.confirm("断开本人的收件服务？不会删除邮件历史或关闭外部已排程邮件。"))return;
      disconnect.disabled=true;
      try{
        await api("/api/employee-workspace/channels/email/disconnect",{
          method:"POST",headers:{"Content-Type":"application/json"},body:"{}"});
        const newAccounts=await api("/api/email-accounts/mine");
        await renderAccount((newAccounts.accounts||[]).find(a=>a.id===account.id)||account);
        toast("已断开本人的独立收件服务","ok");
      }catch(e){
        $("#selfMailboxConnectionStatus").textContent="断开失败："+String(e.message||e);
        disconnect.disabled=false;
      }
    });
    $("#personalSignatureSave").addEventListener("click", async (event) => {
      const button = event.currentTarget;
      button.disabled = true;
      try {
        const saved = await api(`/api/email-accounts/${encodeURIComponent(current.id)}/signature`, {
          method: "PUT", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ signature_text: $("#personalSignatureText").value,
                                 show_logo: true }),
        });
        const fresh = await api(`/api/email-accounts/${encodeURIComponent(current.id)}/signature`);
        showSignaturePreview(fresh.signature?.signature_html,
                             fresh.signature?.signature_text,
                             "已保存版本 " + Number(fresh.signature?.version || 0));
        const threadedCount = Number(saved.threaded_drafts_restyled || 0);
        const threadedNote = threadedCount ? `（含原线程跟进/回复 ${threadedCount} 封，引用已完整保留）` : "";
        $("#personalSignatureNotice").innerHTML = `<div class="alert ok">已保存。安全同步签名：${Number(saved.drafts_restyled || 0)} 封${threadedNote}；旧批准撤销：${Number(saved.approvals_revoked || 0)} 封；已排程和已发送邮件不变。</div>`;
        const readyAfterSave = await api(`/api/email-accounts/${encodeURIComponent(current.id)}/commissioning-dossier`);
        const readinessCard = $("#personalMailboxReadiness");
        if (readinessCard) readinessCard.innerHTML = formatReadiness(readyAfterSave);
      } catch (error) {
        $("#personalSignatureNotice").innerHTML = `<div class="alert bad">保存失败：${esc(error.message || error)}</div>`;
      } finally {
        button.disabled = false;
      }
    });
    $("#personalInboundReview").addEventListener("click", async () => {
    const reviewData = await guard(() => api("/api/my/employee-mailbox/workspace-inbox"));
    const assignedData = await guard(() => api("/api/email-inbound/assigned"));
    if (!reviewData || !assignedData) return;
    if (reviewData.account_id !== current.id) {
      toast("当前登录员工的邮箱与页面选择不一致，已拒绝跨账号读取", "bad");
      return;
    }
    const items = [...(reviewData.items || []), ...(assignedData.items || [])];
    const panel = $("#personalInboundReviewPanel");
    panel.style.display = "";
    panel.innerHTML = `<h3>待核验来信与转办事项（${items.length}）</h3>
      <div class="faint">仅人工确认。关联现有客户不会自动发信，也不会修改客户负责人。</div>`
      + (items.length ? items.map((item,index) => `<div class="hit">
        <b>${esc(item.subject || item.kind || "待核验邮件")}</b>
        <div class="faint">${esc(item.from_addr || "")} · ${esc(item.reason || "")}
          · ${esc(item.mailbox_address || current.address_normalized)} · UID ${esc(item.uid)}</div>
        <div class="row-flex" style="justify-content:flex-start;margin-top:8px">
          <button class="ghost" data-review-action="link" data-review-index="${index}">关联现有客户</button>
          <button class="ghost" data-review-action="transfer" data-review-index="${index}">转办</button>
          <button class="ghost" data-review-action="ignore" data-review-index="${index}">忽略</button>
        </div>
        <div data-review-feedback="${index}"></div>
      </div>`).join("") : '<div class="faint">暂无待核验记录</div>');
    panel.querySelectorAll("[data-review-action]").forEach(button => button.addEventListener("click", async () => {
      const item=items[Number(button.dataset.reviewIndex)];
      const feedback=panel.querySelector(`[data-review-feedback="${button.dataset.reviewIndex}"]`);
      const endpoint=`/api/email-accounts/${encodeURIComponent(item.account_id || current.id)}/inbound-review`;
      const query=new URLSearchParams({stream:item.stream,folder:item.folder,uidvalidity:item.uidvalidity,uid:String(item.uid)});
      const submit=async (action,more={}) => {
        button.disabled=true;
        try {
          await api(endpoint+"/decide",{
            method:"POST",headers:{"Content-Type":"application/json"},
            body:JSON.stringify({stream:item.stream,folder:item.folder,
              uidvalidity:item.uidvalidity,uid:Number(item.uid),action,
              reason:action==="ignore"?"人工确认无关":"人工核验后处理",...more}),
          });
          feedback.innerHTML='<div class="alert ok">已保存处理决定，原始收件邮箱归属保持不变。</div>';
        } catch(e) {
          feedback.innerHTML=`<div class="alert bad">${esc(e.message || e)}</div>`;
        } finally {button.disabled=false;}
      };
      if (button.dataset.reviewAction==="ignore") return submit("ignore");
      if (button.dataset.reviewAction==="link") {
        const data=await guard(() => api(endpoint+"/candidates?"+query.toString()));
        const matches=data?.items || [];
        if (!matches.length) {
          feedback.innerHTML='<div class="alert warn">未发现当前负责人名下已核实的同邮箱客户，请保留待核验。</div>';
          return;
        }
        feedback.innerHTML=`<div class="faint">选择已核验联系人所属客户：</div>`
          +matches.map(c=>`<button class="ghost" data-link-customer="${esc(c.id)}">${esc(c.name)}</button>`).join(" ");
        feedback.querySelectorAll("[data-link-customer]").forEach(b=>b.addEventListener("click",()=>submit("link_existing",{customer_id:b.dataset.linkCustomer})));
      }
      if (button.dataset.reviewAction==="transfer") {
        const data=await guard(()=>api("/api/email-inbound/transfer-users"));
        const coworkers=data?.items || [];
        if (!coworkers.length) {
          feedback.innerHTML='<div class="faint">当前没有可以接收转办的在职员工。</div>';
          return;
        }
        feedback.innerHTML=`<div class="faint">选择转办给谁（不更改客户归属）：</div>`
          +coworkers.map(u=>`<button class="ghost" data-transfer-user="${esc(u.id)}">${esc(u.display_name)}</button>`).join(" ");
        feedback.querySelectorAll("[data-transfer-user]").forEach(b=>b.addEventListener("click",()=>submit("transfer",{target_user_id:b.dataset.transferUser})));
      }
    }));
    });
    await loadSalesOnboardingAdminPanel(body, session);
  };
  await renderAccount(current);
}

async function loadToolEmailSignature() {
  const body = $("#toolsBody");
  const session = await guard(() => api("/api/session/me"));
  if (!session) return;
  if (session.multi_user_enabled || session.personal_email_signature_enabled) return loadToolPersonalEmailSignature(session);
  const data = await guard(() => api("/api/email-signature-settings"));
  if (!data) return;
  body.innerHTML = `
    <div class="card">
      <h3>默认邮件签名 <span class="n">版本 ${esc(data.version || 1)}</span></h3>
      <div class="alert warn">修改默认签名仅影响后续新建的邮件。现有草稿、待审核、已批准、定时和已发送邮件均保持原文、线程关系与审批状态不变。</div>
      <label class="full" style="margin-top:12px">签名文字
        <textarea id="emailSignatureText" rows="8" maxlength="5000" style="width:100%;margin-top:5px">${esc(data.signature_text || "")}</textarea>
      </label>
      <label class="row-flex" style="margin-top:10px;justify-content:flex-start">
        <input id="emailSignatureLogo" type="checkbox" ${data.show_logo ? "checked" : ""} style="width:auto">
        <span>在 HTML 签名中显示澜晶 Logo</span>
      </label>
      <div class="row-flex" style="margin-top:12px">
        <button class="ghost" id="emailSignaturePreview">预览当前输入</button>
        <button class="primary" id="emailSignatureSave">保存为默认签名</button>
        <span class="faint">现有 ${esc(data.active_pre_send_drafts || 0)} 封未发送草稿不会被自动修改</span>
      </div>
      <div id="emailSignatureResult" style="margin-top:10px"></div>
    </div>
    <div class="card">
      <h3>实际发送效果预览</h3>
      <div class="faint">这里使用与邮件审批预览、SMTP HTML 载荷相同的签名 HTML。纯文本备用正文使用上面的文字原样生成。</div>
      <div id="emailSignatureLogoStatus" class="faint" role="status"></div>
      <iframe id="emailSignatureFrame" class="email-preview-frame" sandbox title="默认邮件签名预览" style="margin-top:10px;min-height:190px"></iframe>
    </div>`;
  const frame = $("#emailSignatureFrame");
  const showPreview = (html) => {
    void setEmailPreviewFrame(frame,{ body_html: html, body_text: "" });
    emailPreviewLogoStatus(html, $("#emailSignatureLogoStatus"));
  };
  showPreview(data.preview_html || "");
  const payload = () => ({
    signature_text: $("#emailSignatureText").value,
    show_logo: $("#emailSignatureLogo").checked,
  });
  $("#emailSignaturePreview").addEventListener("click", async () => {
    const result = await guard(() => post("/api/email-signature-settings/preview", payload()));
    if (result) showPreview(result.preview_html || "");
  });
  $("#emailSignatureSave").addEventListener("click", async () => {
    const button = $("#emailSignatureSave");
    button.disabled = true;
    try {
      const result = await api("/api/email-signature-settings", {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload()),
      });
      showPreview(result.preview_html || "");
      $("#emailSignatureResult").innerHTML = result.changed
        ? `<div class="alert ok">默认签名已保存，仅用于后续新邮件。现有待审核邮件、已批准邮件及原线程均未改动。</div>`
        : `<div class="alert ok">内容没有变化，现有邮件保持不变。</div>`;
      toast("默认邮件签名已保存", "ok");
    } catch (e) {
      $("#emailSignatureResult").innerHTML = `<div class="alert bad">保存失败：${esc(e.message || e)}</div>`;
    } finally {
      button.disabled = false;
    }
  });
}

async function editProviderProfile(profile) {
  const p=profile || {};
  const modal=$("#modal");
  modal.className="modal";
  modal.innerHTML=`
    <div class="modal-card" style="max-width:650px;max-height:88vh;overflow:auto">
      <div class="row-flex" style="justify-content:space-between"><h3>${p.id?"编辑模型":"新增模型"}</h3><button class="ghost" id="profileClose">×</button></div>
      <label>供应商（OpenAI 兼容协议 API）<select disabled><option>自定义</option></select></label>
      <label style="display:block;margin-top:14px">配置名称<input id="profileName" maxlength="100" value="${esc(p.name||"")}" placeholder="例如 Agnes 2.5 Flash"></label>
      <label style="display:block;margin-top:14px">接口地址<input id="profileUrl" value="${esc(p.base_url||"")}" placeholder="https://api.example.com/v1" autocomplete="off"></label>
      <label style="display:block;margin-top:14px">API Key</label>
      <div class="row-flex" style="align-items:center"><input id="profileKey" type="password" style="flex:1;min-width:140px" autocomplete="new-password" placeholder="${p.has_api_key?"已保存，留空保留":"请输入 API Key"}"><button id="profileEye" class="ghost" type="button">显示</button><button id="profileTest" class="ghost">测试连接</button></div>
      <label style="display:block;margin-top:14px">模型名称<input id="profileModel" value="${esc(p.model||"")}" placeholder="agnes-2.5-flash" autocomplete="off"></label>
      <div class="faint" style="margin-top:12px">测试只发送 MODEL_OK 合成提示，不包含客户资料。保存不会启用；实际启用后，第三方 API 将接收业务上下文。仅文本结构化调用，不执行外部模型工具或宣称具备联网能力。</div>
      <div id="profileResult" role="status" aria-live="polite"></div>
      <div class="modal-actions"><button id="profileCancel">取消</button><button id="profileSave" class="primary">保存</button></div>
    </div>`;
  const fields=()=>({id:p.id||null,name:$("#profileName").value.trim(),base_url:$("#profileUrl").value.trim(),model:$("#profileModel").value.trim(),api_key:$("#profileKey").value});
  $("#profileClose").onclick=closeModal;
  $("#profileCancel").onclick=closeModal;
  $("#profileEye").onclick=()=>{const el=$("#profileKey");el.type=el.type==="password"?"text":"password";$("#profileEye").textContent=el.type==="password"?"显示":"隐藏";};
  $("#profileTest").onclick=async()=>{
    const btn=$("#profileTest");btn.disabled=true;
    $("#profileResult").textContent="正在测试…";
    try {
      const out=await post("/api/email-ai/provider-profiles",{action:"test",...fields()});
      const r=out.result||{};
      $("#profileResult").innerHTML=`<div class="alert ${r.ok?"ok":"bad"}">${esc(r.ok?"连接成功：MODEL_OK":r.message||"测试失败")}</div>`;
    } catch(e){$("#profileResult").textContent="测试请求失败";}
    finally{btn.disabled=false;}
  };
  $("#profileSave").onclick=async()=>{
    const btn=$("#profileSave");btn.disabled=true;
    try{
      const out=await guard(()=>post("/api/email-ai/provider-profiles",{action:"save",...fields()}),"模型配置已保存");
      if(out){$("#profileKey").value="";closeModal();await loadToolAIProvider();}
    }finally{btn.disabled=false;}
  };
}

function accountUsageHtml(data) {
  const fields=[["email","待审邮件"],["whatsapp","待审 WA"],["procurement_daily","采购背调"],["prospect_daily","潜客研究"]];
  const cell=(used,cap,shared=false)=>{
    const n=Number(used||0),max=Number(cap||0);
    if(shared)return '<span class="quota-number">'+n+'</span><span class="quota-shared">（共享）</span>';
    const full=n>=max,percent=max>0?Math.max(0,Math.min(100,n/max*100)):100;
    return '<div class="quota-number'+(full?' quota-full':'')+'">'+n+'/'+max+'</div>'+
      '<div class="quota-track" role="progressbar" aria-label="额度使用" aria-valuemin="0" aria-valuemax="'+Math.max(1,max)+'" aria-valuenow="'+Math.min(Math.max(1,max),Math.max(0,n))+'" aria-valuetext="'+n+'/'+max+'"><span class="quota-fill'+(full?' quota-fill-full':'')+'" style="width:'+percent+'%"></span></div>';
  };
  const rows=(data.accounts||[]).map(a=>'<tr><td>'+esc(a.display_name||a.id)+'</td>'+
    fields.map(([k])=>'<td>'+cell(a.used[k],data.limits[k],data.modes[k]==="company")+'</td>').join("")+'</tr>').join("");
  const other=fields.some(([k])=>Number(data.other_used?.[k]||0)!==0)?'<tr><td>未归属或非活跃账号</td>'+fields.map(([k])=>'<td><span class="quota-number">'+Number(data.other_used?.[k]||0)+'</span></td>').join("")+'</tr>':"";
  const personal=fields.every(([k])=>data.modes[k]!=="company");
  const stamp=String(data.as_of||data.business_date||"").replace("T"," ").replace(/\+08:00$/,"");
  return '<div class="faint">北京时间 '+esc(stamp)+' · '+(personal?'员工个人独立限额':'按已保存的限额类型')+'</div>'+
    '<div class="quota-table-wrap"><table class="quota-table"><thead><tr><th>员工</th>'+
    fields.map(([k,label])=>'<th>'+label+(personal?'':'<div class="faint">'+(data.modes[k]==="company"?'公司共享':'个人独立')+'</div>')+'</th>').join("")+'</tr></thead><tbody>'+rows+other+
    '</tbody><tfoot><tr><td>公司合计</td>'+fields.map(([k])=>'<td>'+(data.modes[k]==="company"?cell(data.company_used[k],data.limits[k]):'<span class="quota-number">'+Number(data.company_used[k]||0)+'</span>')+'</td>').join("")+'</tr></tfoot></table></div>'+
    '<div class="faint">邮件及 WhatsApp 按当前待审积压计算；采购与潜客研究按北京时间当天累计。'+(personal?'公司合计仅供统计，无公司上限。':'个人限额项无公司上限；共享项在公司合计行显示使用量/上限。')+'</div>'+
    ((data.prospect_historical_owner_estimates||data.prospect_unallocated_events||(data.accounts||[]).some(a=>a.procurement_legacy_estimate))?'<div class="faint" style="margin-top:6px">含历史归属估算，沿用现行额度计量规则。</div>':"");
}

async function openAccountUsage() {
  const modal=$("#modal");
  modal.className="modal";
  modal.innerHTML=`<div class="modal-card" style="width:840px" role="dialog" aria-modal="true" aria-label="当前使用量">
    <h3>业务限额 · 当前使用量</h3>
    <div id="accountUsageContent" class="faint">读取中…</div>
    <div class="modal-actions"><button type="button" id="accountUsageRefresh">刷新使用量</button><button type="button" class="primary" id="accountUsageClose">关闭</button></div>
    </div>`;
  const card=modal.firstElementChild;
  $("#accountUsageClose")?.addEventListener("click",closeModal);
  $("#accountUsageRefresh")?.addEventListener("click",openAccountUsage);
  try{
    const data=await api("/api/email-ai/account-limits?usage=1",{cache:"no-store"});
    if(modal.firstElementChild!==card||modal.classList.contains("hidden"))return;
    card.querySelector("#accountUsageContent").innerHTML=accountUsageHtml(data);
  }catch(e){
    if(modal.firstElementChild!==card||modal.classList.contains("hidden"))return;
    card.querySelector("#accountUsageContent").textContent="读取使用量失败："+String(e.message||e);
  }
}

async function loadAccountLimitPanel() {
  const panel=$("#accountLimitsPanel");
  if(!panel)return;
  let data;
  try{data=await api("/api/email-ai/account-limits");}
  catch(e){panel.innerHTML='<div class="alert bad">业务限额读取失败，请刷新重试。</div>';return;}
  if(!data||!data.modes){panel.innerHTML='<div class="alert bad">限额接口版本不匹配，请刷新重试。</div>';return;}
  const fields=[["email","待审邮件","封"],["whatsapp","待审 WhatsApp","条"],["procurement_daily","采购联系人 AI / 日","次"],["prospect_daily","每日潜客研究","次"]];
  // Descriptions follow the current budget admission/counting code, not
  // the broader business names. Keep these in sync with backend changes.
  const limitTips={
    email:[
      ["包含","首封开发信、未回复跟进、客户回复及商机等进入邮件待审批队列的有效草稿；同一封原位重写不额外增加一封。"],
      ["计数","按当前待审积压，而非每日生成量。员工模式按邮件记录的业务员归属计数，旧记录无归属时按客户负责人。"],
      ["不计入","已发送、已取消、已不再待审及已挂起的邮件；不计算 WhatsApp。"],
      ["达到上限","受此限额约束的自动新增待审邮件暂停，已有邮件仍可审阅、审批或处理；不是 AI Provider 总调用上限。"]
    ],
    whatsapp:[
      ["包含","首封 WhatsApp 开发文案、跟进等进入 WhatsApp 待审批队列的有效消息。"],
      ["计数","当前待审积压，员工模式按对应客户负责人计数，不是每天发送条数。"],
      ["不计入","已发送、已取消、已不再待审的消息；不计算邮件。"],
      ["达到上限","受此限额约束的自动新增 WhatsApp 待审消息暂停，不影响邮件额度。"]
    ],
    procurement_daily:[
      ["包含","正式 CRM 客户的采购联系人专项 AI 背调：寻找采购负责人、采购岗位及可核实的相关联系人和联系渠道，补充或复核候选证据。"],
      ["计数","按北京时间当天专项任务 discover_procurement_contacts_v1 的新增或结果不确定的模型调用次数累计；同一客户的多次实际调用分别计数。员工模式按执行时记录的客户负责人；旧记录缺失快照时按现归属估算。"],
      ["不计入","已识别的缓存/收据复用、去重未调用、额度暂停或拒绝等当前计数器认定的未执行记录；普通网页搜索、邮件撰写及其他 AI 功能不计此项。"],
      ["达到上限","自动与人工研究共享配置上限，不再隐藏预留；人工发起请求优先排队。达到上限暂停新调用，不影响其他 AI 功能。"]
    ],
    prospect_daily:[
      ["包含","Daily Acquisition / Agent 潜客研究队列：潜客官网及联系人渠道调查（contacts / deep_research）、候选联系方式核验、待复核潜客的分类与证据复核（review_triage）、QG-08 专项研究。"],
      ["计数","按北京时间每日研究任务事件计数，而非企业数量、邮件数、Token 或 AI 调用次数。执行前预留；真实研究、重复研究及失败/结果不确定的尝试计入。员工模式：已归属客户按负责人；未入库潜客按研究预算承担账号分配，不改变客户归属。"],
      ["不计入","明确零联网、未出稿的纯缓存核验及明确未执行的库存预检跳过。单独的首封邮件生成、跟进、回复、采购联系人专项 AI 不计入。"],
      ["范围边界","此预算当前覆盖 Agent 研究、V3 晋升后企业证据补研及已批准的 V2 企业/联系人灰度研究；采购联系人专项 AI 和其他独立富集保留各自预算。"],
      ["达到上限","暂停受此预算控制的新增潜客研究；已就绪客户的草稿生成、客户入库、其他 AI 业务不因本项耗尽而暂停。"]
    ]
  };
  panel.innerHTML=`<h3>业务限额 <span class="n">管理员设置</span></h3>
    <div class="faint" style="margin-top:8px">每个功能独立选择限额类型，员工个人限额不设置该功能的公司上限。</div>
    <div style="overflow-x:auto;margin-top:12px">
      <table style="width:100%;min-width:480px;border-collapse:collapse">
        <thead><tr><th style="text-align:left;padding:8px">功能</th><th style="text-align:left;padding:8px">限额类型</th><th style="text-align:left;padding:8px">限额数量</th></tr></thead>
        <tbody>${fields.map(([k,label,unit])=>`<tr>
          <td style="padding:8px;white-space:nowrap">${label} <button type="button" class="ghost" data-limit-tip="${k}" aria-label="${label}功能说明" aria-expanded="false" aria-controls="limitTip-${k}" title="查看功能说明" style="display:inline-flex;align-items:center;justify-content:center;min-width:28px;min-height:28px;padding:0 4px;font-size:17px;vertical-align:middle;border:0;background:transparent;color:var(--muted)">ⓘ</button></td>
          <td style="padding:8px"><select data-limit-mode="${k}" aria-label="${label}限额类型" style="width:100%;min-width:140px"><option value="company" ${data.modes[k]==="company"?"selected":""}>全公司限额</option><option value="per_account" ${data.modes[k]==="per_account"?"selected":""}>员工个人限额</option></select></td>
          <td style="padding:8px"><div style="display:flex;gap:8px;align-items:center"><input type="number" min="0" max="10000" step="1" data-limit-field="${k}" aria-label="${label}数量" value="${Number(data.limits[k])}" style="width:100%;min-width:70px"><span style="white-space:nowrap">${unit}</span></div></td>
        </tr><tr id="limitTip-${k}" data-limit-tip-panel="${k}" hidden><td colspan="3" style="padding:0 8px 10px;white-space:normal"><div style="border:1px solid var(--line);border-radius:8px;padding:12px;background:var(--panel);font-size:13px;line-height:1.65;overflow-wrap:anywhere">
          <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;margin-bottom:8px"><b>${label} · 功能说明</b><button type="button" class="ghost" data-limit-tip-close="${k}" aria-label="关闭${label}说明">关闭</button></div>
          ${limitTips[k].map(([name,detail])=>`<div style="margin:4px 0"><b>${name}：</b>${detail}</div>`).join("")}
        </div></td></tr>`).join("")}</tbody>
      </table>
    </div>
    <div class="faint" id="accountLimitScopeHelp" style="margin:10px 0"></div>
    <button class="primary" id="saveAccountLimits">保存限额设置</button>
    <button type="button" class="ghost" id="openAccountUsage">当前使用量</button>
    <div class="faint" style="margin-top:8px">待审量按当前积压计算；采购背调和潜客研究按北京时间当天累计；潜客研究耗尽不限制其他 AI 功能。0 表示暂停该类自动处理；切换不清零计数或撤销既有稿。邮件与 WhatsApp 独立限额，不设置合计上限。</div>
    <div id="accountLimitResult" role="status" aria-live="polite"></div>`;
  const tipButtons=[...panel.querySelectorAll("[data-limit-tip]")];
  const showLimitTip=(key)=>{
    tipButtons.forEach(btn=>{
      const active=btn.dataset.limitTip===key;
      btn.setAttribute("aria-expanded",String(active));
      panel.querySelector("#limitTip-"+btn.dataset.limitTip).hidden=!active;
    });
  };
  tipButtons.forEach(btn=>btn.onclick=()=>showLimitTip(btn.getAttribute("aria-expanded")==="true"?null:btn.dataset.limitTip));
  panel.querySelectorAll("[data-limit-tip-close]").forEach(btn=>btn.onclick=()=>{
    showLimitTip(null);
    tipButtons.find(b=>b.dataset.limitTip===btn.dataset.limitTipClose)?.focus();
  });
  panel.onkeydown=e=>{
    if(e.key==="Escape"){
      const active=tipButtons.find(b=>b.getAttribute("aria-expanded")==="true");
      if(active){showLimitTip(null);active.focus();e.stopPropagation();}
    }
  };
  const explain=()=>{
    const modes=Object.fromEntries([...panel.querySelectorAll("[data-limit-mode]")].map(el=>[el.dataset.limitMode,el.value]));
    $("#accountLimitScopeHelp").textContent="邮件："+(modes.email==="per_account"?"每人独立计量，公司邮件不限额":"全公司共享邮件限额")+"；WhatsApp："+(modes.whatsapp==="per_account"?"每人独立计量，公司 WhatsApp 不限额":"全公司共享 WhatsApp 限额")+"；采购背调："+(modes.procurement_daily==="per_account"?"按客户所属员工每天累计":"全公司每天累计")+"；潜客研究："+(modes.prospect_daily==="per_account"?"按研究承担账号每天累计":"全公司每天累计")+"。";
  };
  panel.querySelectorAll("[data-limit-mode]").forEach(el=>el.onchange=explain);
  explain();
  $("#openAccountUsage").onclick=openAccountUsage;
  $("#saveAccountLimits").onclick=async()=>{
    const btn=$("#saveAccountLimits"),limits={},modes={};
    for(const input of panel.querySelectorAll("[data-limit-field]")){
      const n=Number(input.value);
      if(input.value===""||!Number.isInteger(n)||n<0||n>10000){$("#accountLimitResult").textContent="请输入0至10000的整数";return;}
      limits[input.dataset.limitField]=n;
    }
    for(const el of panel.querySelectorAll("[data-limit-mode]"))modes[el.dataset.limitMode]=el.value;
    btn.disabled=true;
    try{
      const out=await guard(()=>post("/api/email-ai/account-limits",{modes,limits}),"业务限额已保存");
      if(out)await loadAccountLimitPanel();
    }finally{btn.disabled=false;}
  };
}

async function loadToolAIProvider() {
  const body = $("#toolsBody");
  const data = await guard(() => api("/api/email-ai/provider-settings"));
  if (!data) return;
  if (data.admin_only) {
    const usage = await guard(() => api("/api/email-ai/provider-efficiency?days=7&limit=12"));
    const own = usage?.usage || {};
    const counts = Number(own.calls || 0);
    const auditLabel = own.sample_truncated ? "（最多检索最近 5000 条审计）" : "";
    body.innerHTML = `<div class="card"><h3>AI Provider 配置</h3>
      <div class="alert warn">全公司 Provider 模型、凭据与调用开关属于管理员权限。此处不开放修改，也不会显示其他员工的私人邮件或全公司调用明细。</div>
      <h4>本人入站询盘分类及回复分析调用（最近7天）</h4>
      <div class="row-flex"><b>${counts} 次记录</b><span class="faint">成功 ${Number(own.completed || 0)} · 失败 ${Number(own.failed || 0)} ${esc(auditLabel)}</span></div>
      <div class="faint">执行时可信归因 ${Number(own.attributed_at_execution || 0)} 次 · 旧记录按当前邮箱来源估计 ${Number(own.legacy_current_scope || 0)} 次</div>
      <div class="faint" style="margin-top:8px">只计算原始收件邮箱能够证明属于本人的询盘分类与回复分析审计；不包含公司其他 AI 任务。${esc(usage?.coverage || "")}</div>
      <div class="faint">按任务：${Object.entries(own.by_task || {}).map(([task,values])=>`${esc(task)}：${Number(values.calls || 0)} 次`).join(" · ") || "暂无可归属记录"}</div>
      <div class="faint">这代表已记录的 Provider 调用尝试，并不是精确 Token 消耗或账单金额。未通过来源核验的记录不会冒充本人使用量。</div>
      <div class="faint" style="margin-top:8px">客户开发仍由 CRM Worker 负责；此页面只读，不会启动任何 Provider 请求。</div></div>`;
    return;
  }
  const usage = await guard(() => api("/api/email-ai/provider-efficiency?days=1&limit=12"));
  const contextMonitor = usage?.context_monitor || {};
  const monitored = Number(contextMonitor.monitored_calls || 0);
  const contextWarnings = Object.entries(contextMonitor.warning_counts || {});
  const receiptCounts = usage?.provider_receipts?.by_status || {};
  const provider = data.provider || {};
  const settings = data.settings || {};
  const model = settings.native_model || settings.saved_model || settings.model || provider.effective_model || "";
  const profileSet = settings.profiles || {active_id:"codex",profiles:[]};
  const manualId=profileSet.manual_id||null;
  const boundProfiles=new Set(profileSet.routed_ids||[]);
  const profiles=[...(profileSet.profiles||[])];
  const nativeQuota = profiles.find(x=>x.id==="codex")?.quota || {};

  const known = settings.known_models || [];
  const efforts = settings.known_reasoning_efforts || ["low", "medium", "high", "xhigh"];
  const normalEffort = settings.default_reasoning_effort || provider.default_reasoning_effort || "medium";
  const outreachEffort = settings.initial_outreach_reasoning_effort || provider.initial_outreach_reasoning_effort || "medium";
  const effortOptions = (selected) => efforts.map((value) => {
    const label = { low: "低 · 更快/更省", medium: "中 · 均衡", high: "高 · 深入", xhigh: "超高 · 深度推理" }[value] || value;
    return '<option value="' + esc(value) + '"' + (selected === value ? ' selected' : '') + '>' + esc(label) + '</option>';
  }).join("");
  const resolvedBin = settings.codex_bin || provider.codex_bin || "";
  const configuredBin = settings.configured_codex_bin || provider.configured_codex_bin || "";
  const pathChanged = configuredBin && resolvedBin && configuredBin !== resolvedBin;
  const providerAudits = Array.isArray(data.provider_call_audits) ? data.provider_call_audits : [];
  const providerEnabled = provider.enabled !== false;
  const quota = provider.codex_usage_circuit || {};
  const quotaWaiting = quota.paused || quota.phase === "half_open" || quota.recovery_ramp;
  const quotaText = quota.phase === "half_open" ? "额度到期，等待业务或管理员测试验证" :
    quota.phase === "state_unreadable" ? "额度状态异常，已安全暂停" :
    quota.paused ? "自动业务额度等待中，可手动测试" : quota.recovery_ramp ? "额度已恢复，业务分级限流中" : "无额度暂停";
  body.innerHTML = `
    <div class="card" id="accountLimitsPanel"><h3>账号业务限额</h3><div class="faint">读取中…</div></div>
    <div class="card"><h3>AI 写信校验失败日志</h3><p class="faint">查看调用前、生成后校验和入库失败，按客户、员工、任务或原因搜索，保留90天。</p><a href="/mail-rules.html" class="ghost">打开邮件规则审计</a></div>
    <div class="card">
      <h3>Provider 调用总开关</h3>
      <div class="row-flex" style="margin-top:10px">
        <span class="pill ${providerEnabled ? "ok" : "bad"}">${providerEnabled ? "Provider 调用已开启" : "Provider 调用已暂停"}</span>
        <button class="${providerEnabled ? "danger" : "primary"}" id="providerToggle">${providerEnabled ? "暂停 Provider 调用" : "恢复 Provider 调用"}</button>
      </div>
      <div class="${providerEnabled ? "faint" : "alert warn"}" style="margin-top:8px">${providerEnabled ? "关闭后，CRM 后台 Agent、自动草稿、客户回复 AI 分析、商机和潜客 AI 复核都不会调用 Provider。" : "当前为全局硬暂停：不会启动 Codex/HTTP Provider，不消耗 Provider token；需要 Provider 的后台任务会等待恢复。"}</div>
    </div>
    <div class="card">
      <div class="row-flex" style="margin-bottom:10px"><span class="pill ${quotaWaiting ? "bad" : "ok"}">${esc(quotaText)}</span><span class="faint">${quota.probe_after ? "下次允许探测：" + esc(quota.probe_after) : ""}</span></div>
      <h3>模型配置 <span class="n">手动启用</span></h3>
      ${!manualId?'<div class="alert warn">当前仍为旧路由配置；请手动启用一个模型，之后所有任务仅使用该模型。</div>':""}
      <div class="faint">当前选择：<b>${esc(provider.active_profile_name||"暂无可用模型")}</b> · ${provider.all_providers_unavailable?"等待额度恢复":esc(provider.effective_model||"")}</div>
      <div id="profilePriorityList" style="margin:12px 0">
        ${profiles.map((p,i)=>`<div class="contact" data-profile-row="${i}" style="display:flex;flex-wrap:wrap;align-items:center;gap:10px;padding:12px">
        <div style="flex:1 1 200px;min-width:0;overflow-wrap:anywhere"><div class="crow"><b>${esc(p.name)}</b><span class="pill ${p.id===manualId?"ok":"info"}">${p.id===manualId?(p.id===profileSet.active_id?"已启用":"已指定 · 等待恢复"):p.configured?"已配置":"待配置"}</span></div>
        <div class="faint">${esc(p.model||"未指定模型")}${p.kind==="antigravity"?" · Google AI Ultra 原生 Agent":p.base_url?" · "+esc(p.base_url):" · 共享 Codex 订阅额度"}${p.quota?.paused?" · 额度等待":p.quota?.phase==="half_open"?" · 等待恢复探测":""}</div>
        ${p.activation_ready===false?`<div class="faint">${esc(p.activation_blocker||"尚未完成上线验收")}</div>`:""}</div>
        <div class="row-flex" style="gap:6px;align-items:center;flex-wrap:wrap">
        ${p.id!==manualId?`<button type="button" class="primary" data-profile-enable="${i}" ${p.configured&&p.activation_ready!==false?"":"disabled title='尚未完成配置或上线验收'"}>手动启用</button>`:""}
        ${p.configured?`<button type="button" class="ghost" data-profile-test="${i}" ${!providerEnabled?"disabled title='Provider 已暂停'":""}>测试连接</button>`:""}${p.kind==="openai_compatible"?`<button class="ghost" data-profile-edit="${i}" ${boundProfiles.has(p.id)?"disabled title='请先手动启用其他模型'":""}>编辑</button><button class="ghost" data-profile-delete="${i}" ${boundProfiles.has(p.id)?"disabled title='请先手动启用其他模型'":""}>删除</button>`:""}</div></div>`).join("")}
      </div>
      <div class="row-flex"><button class="ghost" id="profileAdd">＋ 新增模型</button></div>
      <div id="profileListTestResult" role="status" aria-live="polite" style="margin-top:8px"></div>
      <div class="faint" style="margin-top:8px">每次只启用一个模型，所有后续 AI 任务统一使用该模型。额度不足或不可用时等待，由管理员手动切换；测试连接不改变选择。</div>
      <h3 style="margin-top:20px">原生 Codex 模型设置 <span class="n">仅修改 CRM 原生配置</span></h3>
      <div class="row-flex" style="margin-top:10px;align-items:flex-end">
        <label style="min-width:300px;flex:1">模型
          <input id="providerModel" list="providerModelList" value="${esc(model)}" placeholder="例如 gpt-6-sol" autocomplete="off">
          <datalist id="providerModelList">${known.map((x) => `<option value="${esc(x)}"></option>`).join("")}</datalist>
        </label>
        <button class="ghost" id="providerTest" ${providerEnabled ? "" : "disabled"}>测试连通性</button>
        <button class="primary" id="providerSave">保存 Codex 配置</button>
      </div>
      <div class="faint" style="margin-top:8px">推荐先测试再保存。测试只发送固定文本 <code>MODEL_OK</code>，不读取客户数据，不创建草稿，不审批、不排程、不发送客户消息。</div>
      <div id="providerTestResult" style="margin-top:10px"></div>
    </div>
    <div class="card">
      <h3>当前运行状态</h3>
      <div class="row-flex"><span class="pill ${provider.configured ? "ok" : "bad"}">${provider.configured ? "Provider 已配置" : "Provider 不可用"}</span><span class="pill ${providerEnabled ? "ok" : "bad"}">${providerEnabled ? "允许调用" : "禁止调用"}</span><b>${esc(provider.effective_model || "未指定模型")}</b><span class="faint">mode=${esc(provider.mode || "—")}</span></div>
      <div class="faint" style="margin-top:8px"><b>统一业务知识：</b>CRM 客户事实、原始专家 Skill 节选、产品目录与单一写作策略；不随模型切换而丢失。</div>
      <div class="faint" style="margin-top:6px"><b>研究能力：</b>${provider.mode==="http"?"CRM 预检索官网及已有采购背调证据；外部模型无自主联网/本地工具":"原生 Codex 授权范围内的自主搜索与本地引用读取"}</div>
      <div class="faint" style="margin-top:8px">普通任务推理等级：${esc(provider.default_reasoning_effort || "默认")} · 首次开发 / LinkedIn：${esc(provider.initial_outreach_reasoning_effort || "默认")}</div>
      <div class="faint" style="margin-top:6px"><b>实际 Codex：</b>${esc(resolvedBin || "未找到")}</div>
      ${pathChanged ? `<div class="alert warn" style="margin-top:8px">ChatGPT App 的 Codex 路径已变化；CRM 已自动切换到当前可执行路径。旧配置：${esc(configuredBin)}</div>` : ""}
      <div class="faint" style="margin-top:6px"><b>CRM 已保存模型：</b>${esc(settings.saved_model || "未单独保存（使用环境/全局默认）")}</div>
      <div class="faint"><b>Codex 全局默认：</b>${esc(settings.codex_default_model || "未读取到")}</div>
    </div>
    <div class="card">
      <h3>最近 Provider Skill 审计 <span class="n">${providerAudits.length}</span></h3>
      <div class="faint" style="margin-bottom:8px">每次 Provider 只加载当前任务需要的本机 skill；这里显示实际路由与 CRM 读取的 Skill；选中不等于模型收到全文，具体传递节选和哈希见审计。Jev 只作为窄语义辅助，不拥有事实、报价、禁发、审批、排程或发送权限。</div>
      ${providerAudits.length ? providerAudits.slice(0,20).map((a) => {
        const loaded = Array.isArray(a.skills_loaded) ? a.skills_loaded : [];
        const routing = a.skill_routing || {};
        const display = Array.isArray(routing.skill_display) ? routing.skill_display : loaded;
        const manifests = Array.isArray(a.skill_manifests) ? a.skill_manifests : [];
        const delivered = manifests.filter(m=>m.model_delivery_mode==="expert_original_excerpt");
        const indexOnly = manifests.filter(m=>m.model_delivery_mode==="reference_index_only");
        const deliveryInfo = delivered.length || indexOnly.length ? `<div class="faint">原文节选：${delivered.length} · 仅参考索引：${indexOnly.length} · 节选合计 ${(delivered.reduce((n,m)=>n+Number(m.model_excerpt_bytes||0),0)/1024).toFixed(1)} KB</div>${delivered.length?`<details class="faint"><summary>实际传递章节及来源校验</summary>${delivered.map(m=>`<div>${esc(m.display_name||m.name||"")}: ${esc((m.selected_sections||[]).join(" / "))} · SHA256 ${esc((m.model_excerpt_sha256||"").slice(0,12))}</div>`).join("")}</details>`:""}` : "";
        return `<div class="contact"><div class="crow"><b>${esc(a.task_name || "Provider call")}</b><span class="pill ${a.status === "completed" ? "ok" : "bad"}">${esc(a.status || "—")}</span></div><div class="who">${esc(a.created_at || a.started_at || "")} · ${esc(a.model || "")}${a.customer_id ? ` · ${esc(a.customer_id)}` : ""}${a.crm_task_id ? ` · ${esc(a.crm_task_id)}` : ""}</div><div class="sub"><b>Skills：</b>${display.length ? display.map(esc).join(" → ") : "—"}</div>${deliveryInfo}<div class="faint">${esc(a.id || "")} · ${esc(a.skill_routing_version || "")}</div>${a.error ? `<div class="alert bad">${esc(a.error)}</div>` : ""}</div>`;
      }).join("") : `<div class="empty compact">暂无新版 Skill 路由审计；下一次 Provider 调用后会自动出现。</div>`}
    </div>
    <div class="card">
      <h3>Provider 上下文开销与完整性 <span class="n">最近24小时 · ${monitored} 次实测</span></h3>
      <div class="faint">真实请求输入体积、Skill 章节和客户资料结构监控；不保存客户正文或邮件内容。字节数不代表实际 Token。</div>
      <div class="faint" style="margin-top:6px"><b>AI 结果可靠接收：</b>已保存 ${esc(receiptCounts.completed || 0)} · 执行中 ${esc(receiptCounts.running || 0)} · 未确认 ${esc(receiptCounts.uncertain || 0)}（未确认的相同请求不自动重试）。</div>
      ${monitored ? (contextMonitor.task_summaries || []).map(m => `<div class="contact"><b>${esc(m.task_name || "Provider")}</b> · ${esc(m.calls)} 次 · 平均总输入 ${(Number(m.average_input_bytes || 0)/1024).toFixed(1)} KB · Skill ${(Number(m.average_skill_bytes || 0)/1024).toFixed(1)} KB · 客户资料 ${(Number(m.average_customer_context_bytes || 0)/1024).toFixed(1)} KB</div>`).join("") : `<div class="faint">监控已开启；下一次正常 AI 请求完成后显示实测，无需额外调用 Codex。</div>`}
      ${contextWarnings.length ? `<div class="alert warn">上下文结构提示：${contextWarnings.map(([k,n]) => `${esc(k)} × ${esc(n)}`).join(" · ")}</div>` : (monitored ? `<div class="faint">暂无结构性缺项提示（不代表商业质量已经审核通过）。</div>` : "")}
    </div>
    <div class="card">
      <h3>模型可用性说明</h3>
      <div class="faint">模型名称出现在客户端并不保证当前账号已经获得访问权限。最终以这里的“测试连通性”结果和 Codex 账号实际权限为准。Provider 调用不设硬超时，会等待模型完整返回；明确退出、网络异常、无权限或模型不存在仍会单独报错。</div>
    </div>`;

  const effortRow = '<div class="row-flex" style="margin-top:12px;align-items:flex-end">' +
    '<label style="min-width:230px;flex:1">普通 AI 任务推理强度<select id="providerDefaultEffort" aria-label="普通 AI 任务推理强度">' +
    effortOptions(normalEffort) + '</select></label>' +
    '<label style="min-width:230px;flex:1">首次开发 / LinkedIn 推理强度<select id="providerOutreachEffort" aria-label="首次开发和 LinkedIn 推理强度">' +
    effortOptions(outreachEffort) + '</select></label></div>' +
    '<div class="faint" style="margin-top:8px">两项推理强度仅作用于 CRM 后续的 Codex 请求，不修改全局 Codex 设置；普通任务包含客户询盘分析。强度越高通常越慢，额度消耗可能越大。</div>' +
    '<div class="faint" style="margin-top:6px">连通性测试固定使用 low，只验证模型能否调用，不验证所选推理强度。测试不读取客户数据或发送消息。</div>';
  $("#providerSave").closest(".row-flex").insertAdjacentHTML("afterend", effortRow);
  $("#profileAdd").onclick=()=>editProviderProfile();
  await loadAccountLimitPanel();
  body.querySelectorAll("[data-profile-test]").forEach(btn=>btn.onclick=async()=>{
    const p=profiles[Number(btn.dataset.profileTest)];
    const resultBox=$("#profileListTestResult");
    const buttons=Array.from(body.querySelectorAll("[data-profile-test]"));
    buttons.forEach(b=>b.disabled=true);
    btn.textContent="测试中…";
    resultBox.innerHTML=`<div class="alert warn">正在测试 ${esc(p.name)}，仅发送 MODEL_OK 测试文本…</div>`;
    try {
      const out=await post("/api/email-ai/provider-profiles",{action:"test_saved",id:p.id});
      const r=out.result||{};
      resultBox.innerHTML=`<div class="alert ${r.ok?"ok":r.kind==="test_not_executed"?"warn":"bad"}"><b>${esc(p.name)} · ${r.ok?"连接成功":r.kind==="test_not_executed"?"本次未执行":"测试未通过"}</b><br>${esc(r.message||"未知结果")}${r.elapsed_seconds!=null?" · "+Number(r.elapsed_seconds).toFixed(1)+" 秒":""}</div>`;
    } catch(e) {
      resultBox.innerHTML=`<div class="alert bad">${esc(p.name)} · 测试请求失败：${esc(e.message||"未知错误")}</div>`;
    } finally {
      buttons.forEach(b=>b.disabled=!providerEnabled);
      btn.textContent="测试连接";
    }
  });
  body.querySelectorAll("[data-profile-edit]").forEach(btn=>btn.onclick=()=>{
    const p=profiles[Number(btn.dataset.profileEdit)];
    if(boundProfiles.has(p.id)){toast("请先手动启用其他模型", "bad");return;}
    editProviderProfile(p);
  });
  // Owner-selected single Provider; no automatic routing.
  body.querySelectorAll("[data-profile-enable]").forEach(btn=>btn.onclick=async()=>{
    const p=profiles[Number(btn.dataset.profileEnable)];
    if(!p?.configured||p.activation_ready===false||p.id===manualId)return;
    const external=p.kind==="openai_compatible"||p.kind==="antigravity"||(!p.kind&&p.id!=="codex");
    if(!confirm("手动启用 "+p.name+"？后续任务只使用该模型，不自动切换。"+
      (external?" 外部 API 可能接收 CRM 业务上下文并产生费用。":"")))return;
    const buttons=[...body.querySelectorAll("[data-profile-enable]")];
    buttons.forEach(b=>b.disabled=true);
    btn.textContent="启用中…";
    try{
      const out=await post("/api/email-ai/provider-profiles",{action:"set_manual",id:p.id,confirm_external:external});
      if(out?.manual_id===p.id)toast(out.active_id===p.id?"已手动指定 "+p.name:"已指定；模型暂不可用，等待恢复","ok");
      else toast("未确认手动指定状态，请刷新核对","bad");
      await loadToolAIProvider();
    }catch(e){
      toast("启用失败："+e.message,"bad");
    }finally{
      buttons.forEach(b=>{const item=profiles[Number(b.dataset.profileEnable)];b.disabled=!item?.configured||item.activation_ready===false;});
      btn.textContent="手动启用";
    }
  });
  body.querySelectorAll("[data-profile-delete]").forEach(btn=>btn.onclick=async()=>{
    const p=profiles[Number(btn.dataset.profileDelete)];
    if(!confirm("删除模型配置 "+p.name+"？"))return;
    const out=await guard(()=>post("/api/email-ai/provider-profiles",{action:"delete",id:p.id}),"配置已删除");
    if(out)await loadToolAIProvider();
  });
  const resultBox = $("#providerTestResult");
  const modelInput = $("#providerModel");
  $("#providerToggle").addEventListener("click", async () => {
    const nextEnabled = !providerEnabled;
    const out = await guard(
      () => post("/api/email-ai/provider-settings", { enabled: nextEnabled }),
      nextEnabled ? "Provider 调用已恢复" : "Provider 调用已暂停"
    );
    if (!out) return;
    await loadToolAIProvider();
  });
  $("#providerTest").addEventListener("click", async (e) => {
    const candidate = modelInput.value.trim();
    if (!candidate) { toast("请先输入模型 ID", "bad"); return; }
    const btn = e.currentTarget;
    btn.disabled = true;
    btn.textContent = "测试中…";
    resultBox.innerHTML = `<div class="alert warn">正在调用 ${esc(candidate)}，无硬超时，等待 Provider 完整返回…</div>`;
    try {
      const out = await api("/api/email-ai/provider-test", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ model: candidate }),
      });
      const r = out.result || {};
      if (r.ok) {
        resultBox.innerHTML = `<div class="alert ok"><b>连通成功</b> · ${esc(r.model)} · ${Number(r.elapsed_seconds || 0).toFixed(1)} 秒<br><span class="faint">${esc(r.codex_bin || "")}</span></div>`;
      } else {
        const labels = {
          model_not_found: "模型不存在或客户端不认识该模型",
          model_access_denied: "账号/套餐尚未获得该模型权限",
          capacity: "模型当前容量不足",
          network: "网络/Provider连接异常",
          codex_unavailable: "Codex CLI 不可用",
          test_not_executed: "本次未执行真实测试",
          quota_exhausted: "模型仍报告额度不足",
          unexpected_response: "Provider 返回异常",
          provider_error: "Provider 调用失败",
        };
        resultBox.innerHTML = `<div class="alert bad"><b>${esc(labels[r.kind] || r.kind || "测试失败")}</b><br>${esc(r.message || "未知错误")}${r.elapsed_seconds != null ? ` · ${Number(r.elapsed_seconds).toFixed(1)} 秒` : ""}</div>`;
      }
    } catch (err) {
      resultBox.innerHTML = `<div class="alert bad">测试请求失败：${esc(err.message)}</div>`;
    } finally {
      btn.disabled = false;
      btn.textContent = "测试连通性";
    }
  });

  $("#providerSave").addEventListener("click", async () => {
    const candidate = modelInput.value.trim();
    if (!candidate) { toast("请先输入模型 ID", "bad"); return; }
    const normal = $("#providerDefaultEffort").value;
    const outreach = $("#providerOutreachEffort").value;
    const out = await guard(() => post("/api/email-ai/provider-settings", {
      model: candidate,
      default_reasoning_effort: normal,
      initial_outreach_reasoning_effort: outreach,
    }), "模型及推理强度已保存");
    if (!out) return;
    await loadToolAIProvider();
  });
}

async function loadToolP1History() {
  const body = $("#toolsBody");
  const preset = p1HistoryPreset; p1HistoryPreset = null;
  const prevQ = preset ? (preset.q || "") : ($("#p1hq") ? $("#p1hq").value : "");
  const prevPhase = preset ? (preset.phase || "") : ($("#p1hphase") ? $("#p1hphase").value : "");
  const prevChannel = preset ? (preset.source_kind || "") : ($("#p1hchannel") ? $("#p1hchannel").value : "");
  const prevStatus = preset ? (preset.status || "") : ($("#p1hstatus") ? $("#p1hstatus").value : "");
  const prevRisk = preset ? (preset.risk_code || "") : ($("#p1hrisk") ? $("#p1hrisk").value : "");
  body.innerHTML = `<div class="card"><h3>P1 高风险异常历史</h3><div class="faint">跨客户查询所有发生过的 P1，包括已闭环历史。这里只读，不触发重试、取消或发送。</div><div class="row-flex" style="margin-top:10px"><input id="p1hq" style="max-width:260px" placeholder="客户 / P1 ID / outbox ID" value="${esc(prevQ)}"><select id="p1hphase"><option value="">全部阶段</option><option value="unverified">尚未核验</option><option value="verified">已核验未重排</option><option value="waiting_result">等待最终结果</option><option value="retry_failed">重排失败</option><option value="completed_sent">最终已发送</option><option value="completed_cancelled">最终已取消</option></select><select id="p1hchannel"><option value="">全部渠道</option><option value="email">Email</option><option value="whatsapp">WhatsApp</option></select><select id="p1hstatus"><option value="">全部任务状态</option><option value="open">open</option><option value="done">done</option></select><select id="p1hrisk"><option value="">全部风险类型</option><option value="send_result_unconfirmed">发送结果未确认</option><option value="transport_result_uncertain">传输结果未确认</option><option value="cancel_unconfirmed">取消未确认</option><option value="cancel_failed_notification">取消失败</option><option value="state_conflict_sent_vs_unsent">状态冲突：已有发送证据</option><option value="state_conflict_sent_vs_failed">Email sent/failed 冲突</option></select><button class="ghost" id="p1hgo">筛选</button></div></div><div id="p1hlist"><div class="empty">加载中…</div></div>`;
  $("#p1hphase").value = prevPhase; $("#p1hchannel").value = prevChannel; $("#p1hstatus").value = prevStatus; $("#p1hrisk").value = prevRisk;
  const run = async () => {
    const qs = new URLSearchParams({ q: $("#p1hq").value.trim(), phase: $("#p1hphase").value, source_kind: $("#p1hchannel").value, status: $("#p1hstatus").value, risk_code: $("#p1hrisk").value, limit: "500" });
    const r = await guard(() => api(`/api/p1-history?${qs.toString()}`)); if (!r) return;
    const box = $("#p1hlist");
    box.innerHTML = r.items.length ? `<div class="card"><div class="row-flex"><h3>结果 · ${r.total}</h3><span class="faint">${Object.entries(r.phase_counts || {}).map(([k,v]) => `${p1ChainLabel(k)} ${v}`).join(' · ')}</span></div>${r.items.map(x => { const c=x.chain||{}; return `<div class="notification-card ${c.phase === 'retry_failed' ? 'error' : 'warning'}"><div class="notification-top"><div><b>${esc(x.customer_name || x.customer_id)}</b><div class="faint">${esc(x.id)} · ${esc(c.issue_key || '')} · ${esc(x.created_at || '')}</div></div><span class="pill ${x.status === 'done' ? 'ok' : 'bad'}">${esc(p1ChainLabel(c.phase))}</span></div><div class="notification-body">${esc(x.action || '')}</div>${c.risk_code ? `<div class="faint"><b>风险类型：</b>${esc(p1RiskLabel(c.risk_code))}${c.risk_reason ? ` · ${esc(c.risk_reason)}` : ''}</div>` : ''}${c.provenance ? `<div class="faint">重排：${esc(c.provenance.verification_id || '')} · ${esc(c.provenance.linked_at || '')}</div>` : ''}${c.final_result ? `<div class="faint">最终：${esc(c.final_result.status || '')}${c.final_result.event_id ? ` · ${esc(c.final_result.event_id)}` : ''}</div>` : ''}<div class="notification-actions"><button class="mini" data-p1h-open="${esc(x.customer_id)}">打开客户</button><button class="mini" data-p1verify="${esc(x.id)}">查看完整链</button></div></div>`; }).join('')}</div>` : '<div class="empty">没有匹配的 P1 历史</div>';
    $$("#p1hlist [data-p1h-open]").forEach(b => b.addEventListener("click", () => openCustomerFromAnywhere(b.dataset.p1hOpen)));
    $$("#p1hlist [data-p1verify]").forEach(b => b.addEventListener("click", () => openP1Verification(b.dataset.p1verify)));
  };
  $("#p1hgo").addEventListener("click", run);
  ["#p1hphase","#p1hchannel","#p1hstatus","#p1hrisk"].forEach(id => $(id).addEventListener("change", run));
  $("#p1hq").addEventListener("keydown", e => { if (e.key === "Enter") run(); });
  await run();
}

async function loadToolDossier() {
  const body = $("#toolsBody");
  const filter = $("#tool-filter") ? $("#tool-filter").value : "";
  body.innerHTML = `<div class="card">
      <h3>资料台账 · 给谁发过什么文件</h3>
      <div class="row-flex">
        <input id="tool-filter" style="max-width:280px" placeholder="按牌号或文件名过滤，如 AO-1010 / .pdf" value="${esc(filter)}">
        <button class="ghost" id="dsrgo">筛选</button>
        <span class="faint">数据来源：事件里的「附件」与「关联产品」字段</span>
      </div></div><div id="dsrlist" class="card">加载中…</div>`;
  const load = async () => {
    const v = $("#tool-filter").value.trim();
    const r = await guard(() => api("/api/dossier?file_type=" + encodeURIComponent(v.includes(".") ? v : "") +
      "&product=" + encodeURIComponent(v.includes(".") ? "" : v)));
    $("#dsrlist").innerHTML = r.total ? `<table class="tbl"><thead><tr>
        <th>日期</th><th>客户</th><th>文件</th><th>方向</th><th>关联产品</th></tr></thead><tbody>
        ${r.items.slice(0, 200).map((x) => `<tr>
          <td>${esc(d10(x.occurred_at_bj))}</td>
          <td><span class="who" data-open="${x.customer_id}" style="cursor:pointer">${esc(x.customer_name)}</span></td>
          <td>${esc(x.file)}</td>
          <td>${esc(x.direction === "in" ? "客户发来" : "我方发出")}</td>
          <td>${(x.products || []).map((p) => `<span class="tag">${esc(p)}</span>`).join(" ") || "—"}</td>
        </tr>`).join("")}</tbody></table>
        <div class="faint" style="margin-top:8px">共 ${r.total} 条（${r.events_with_files} 个事件带附件）</div>`
      : `<div class="empty compact">没有匹配的资料记录</div>`;
    $$("[data-open]").forEach((el) => el.addEventListener("click", () => {
      openCustomerFromAnywhere(el.dataset.open);
    }));
  };
  $("#dsrgo").addEventListener("click", load);
  $("#tool-filter").addEventListener("keydown", (e) => { if (e.key === "Enter") load(); });
  await load();
}

async function loadToolQuotes() {
  const body = $("#toolsBody");
  const r = await guard(() => api("/api/quotes"));
  body.innerHTML = `
    <div class="card"><h3>按牌号比价 <span class="n">${r.by_product.length} 个牌号</span></h3>
      ${r.by_product.length ? `<table class="tbl"><thead><tr>
        <th>牌号</th><th>报价次数</th><th>客户数</th><th>最低</th><th>最高</th><th>币种</th></tr></thead><tbody>
        ${r.by_product.map((p) => `<tr>
          <td>${esc(p.product_code)}</td><td>${p.n}</td><td>${p.n_cust}</td>
          <td>${p.min_price ?? "—"}</td><td>${p.max_price ?? "—"}</td>
          <td>${esc(p.currencies || "")}</td></tr>`).join("")}</tbody></table>`
      : `<div class="empty compact">还没有报价记录 —— 在客户详情页点「报价」即可登记，系统会在这里按牌号聚合比价</div>`}
    </div>
    <div class="card"><h3>报价明细 <span class="n">${r.total}</span></h3>
      ${r.items.length ? `<table class="tbl"><thead><tr>
        <th>日期</th><th>客户</th><th>牌号</th><th>价格</th><th>数量/MOQ</th><th>条款</th></tr></thead><tbody>
        ${r.items.slice(0, 300).map((q) => `<tr>
          <td>${esc(d10(q.occurred_at_bj))}</td>
          <td><span class="who" data-open="${q.customer_id}" style="cursor:pointer">${esc(q.customer_name || "—")}</span></td>
          <td>${esc(q.product_code || q.product_name || "—")}${q.product_name && q.product_name !== q.product_code ? `<div class="faint">${esc(q.product_name)}</div>` : ""}</td>
          <td>${q.price != null ? esc(q.currency || "") + " " + q.price : "—"}${q.unit ? "/" + esc(q.unit) : ""}</td>
          <td>${esc(q.qty || "—")}${q.moq ? `<div class="sub">MOQ ${esc(q.moq)}</div>` : ""}</td>
          <td>${esc(q.incoterm || "—")} ${esc(q.destination || "")}</td></tr>`).join("")}</tbody></table>`
      : `<div class="empty compact">暂无明细</div>`}
    </div>`;
  $$("[data-open]").forEach((el) => el.addEventListener("click", () => {
    openCustomerFromAnywhere(el.dataset.open);
  }));
}

async function loadToolGaps() {
  const body = $("#toolsBody");
  const r = await guard(() => api("/api/gaps"));
  body.innerHTML = `
    <div class="card"><h3>字段缺口体检</h3>
      <div class="faint" style="margin-bottom:10px">点字段名查看缺失客户；选中客户后可批量补同一组字段</div>
      <table class="tbl"><thead><tr><th>字段</th><th>缺失</th><th></th></tr></thead><tbody>
        ${r.fields.map((f) => `<tr>
          <td><b>${esc(f.label)}</b> <span class="faint">${esc(f.field)}</span></td>
          <td>${f.missing}</td>
          <td><button class="mini" data-gap="${esc(f.field)}">查看并补全</button></td></tr>`).join("")}
      </tbody></table></div>
    <div id="gapDetail"></div>`;
  $$("[data-gap]").forEach((b) => b.addEventListener("click", () => loadGapDetail(b.dataset.gap)));
}

async function loadGapDetail(field) {
  const d = await guard(() => api("/api/gaps?field=" + encodeURIComponent(field)));
  const label = (d.fields.find((f) => f.field === field) || {}).label || field;
  const isNum = field === "score";
  $("#gapDetail").innerHTML = `<div class="card">
    <h3>补全「${esc(label)}」· 缺 ${d.items.length} 家</h3>
    <div class="row-flex" style="margin-bottom:10px">
      <input id="gapval" style="max-width:220px" placeholder="要批量填入的值">
      <button class="primary" id="gapapply" ${d.bulk_enabled === false ? "disabled title='员工批量修改尚未完成归属授权验收'" : ""}>给选中客户批量填入</button>
      <button class="ghost" id="gapall">全选/全不选</button>
    </div>
    <div id="gapList">${d.items.map((c) => `<div class="taskline">
        <input type="checkbox" class="gapchk" value="${c.id}" style="width:auto">
        <span class="who" data-open="${c.id}">${esc(c.name)}</span>
        <span class="faint">${esc(c.country || "—")} ${esc(c.priority || "")} ${esc(c.status || "")}</span>
        <span class="act"></span></div>`).join("") || `<div class="faint">该字段已补全</div>`}</div>
  </div>`;
  $$("[data-open]").forEach((el) => el.addEventListener("click", () => {
    openCustomerFromAnywhere(el.dataset.open);
  }));
  $("#gapall").addEventListener("click", () => {
    const boxes = $$(".gapchk");
    const allOn = boxes.every((b) => b.checked);
    boxes.forEach((b) => { b.checked = !allOn; });
  });
  $("#gapapply").addEventListener("click", async () => {
    const ids = $$(".gapchk").filter((b) => b.checked).map((b) => b.value);
    const v = $("#gapval").value.trim();
    if (!ids.length) { toast("先勾选客户", "bad"); return; }
    if (!v) { toast("先填要写入的值", "bad"); return; }
    const r = await guard(() => post("/api/customers/bulk-fields",
      { ids, fields: isNum ? { [field]: Number(v) } : { [field]: v }, reason: "字段补全" }),
      `已更新 ${ids.length} 家`);
    toast(`已更新 ${r.customers_touched} 家（${r.fields_changed} 处）`, "ok");
    loadToolGaps();
  });
}

async function loadToolDups() {
  const body = $("#toolsBody");
  const r = await guard(() => api("/api/duplicates?min_score=0.72"));
  body.innerHTML = `<div class="card"><h3>疑似重复主体 <span class="n">${r.total} 对</span></h3>
    <div class="faint" style="margin-bottom:10px">合并会把联系人 / 事件 / 待办 / 报价全部转到保留方，并把被合并方标记为已排除（数据不删除，可追溯）</div>
    ${r.items.length ? r.items.map((x) => `<div class="contact">
      <div class="crow">
        <b>${esc(x.a.name)}</b><span class="faint">${esc(x.a.country || "—")} ${esc(x.a.id)}</span>
        <span class="muted">↔</span>
        <b>${esc(x.b.name)}</b><span class="faint">${esc(x.b.country || "—")} ${esc(x.b.id)}</span>
        <span class="pill warn">相似度 ${x.score}</span>
        <span class="faint">${esc(x.reason || "")}</span>
      </div>
      <div class="cact">
        <button class="mini" data-merge="${x.a.id}|${x.b.id}|a" ${r.merge_enabled === false ? "disabled title='跨销售客户合并需要管理员审核'" : ""}>保留「${esc(x.a.name)}」，合并另一方</button>
        <button class="mini" data-merge="${x.b.id}|${x.a.id}|b" ${r.merge_enabled === false ? "disabled title='跨销售客户合并需要管理员审核'" : ""}>保留「${esc(x.b.name)}」，合并另一方</button>
        <button class="mini" data-notdup="${x.a.id}|${x.b.id}" ${r.merge_enabled === false ? "disabled title='非重复标记尚未开放给销售员工'" : ""}>不是同一家</button>
      </div></div>`).join("") : `<div class="empty compact">没有达到阈值的重复对 👍</div>`}
  </div>`;
  $$("[data-merge]").forEach((b) => b.addEventListener("click", async () => {
    const [keep, drop] = b.dataset.merge.split("|");
    if (!confirm("确认合并？被合并方的联系人/事件/待办/报价会转到保留方。")) return;
    const r2 = await guard(() => post("/api/duplicates/merge", { keep, drop, reason: "人工在重复客户工作台确认同实体合并", human_approval: true }));
    toast(`已合并：转移 ${Object.entries(r2.moved).map(([k, v]) => k + " " + v).join("、")}`, "ok");
    renderTool("dups");
  }));
  $$("[data-notdup]").forEach((b) => b.addEventListener("click", async () => {
    const [a, bb] = b.dataset.notdup.split("|");
    await guard(() => post("/api/duplicates/dismiss", { a, b: bb }), "已标记为非重复");
    renderTool("dups");
  }));
}

async function loadToolProducts() {
  const body = $("#toolsBody");
  const r = await guard(() => api("/api/products?limit=600"));
  body.innerHTML = `<div class="card"><h3>牌号校验（对外承诺前先查这里）</h3>
      <div class="row-flex">
        <input id="pchk" style="max-width:420px" placeholder="逗号分隔，如 AO-1010, UV-531, CEPPA">
        <button class="ghost" id="pchkgo">校验</button>
      </div><div id="pchkbox"></div></div>
    <div class="card"><h3>澜晶产品清单 <span class="n">${r.total} 个牌号</span></h3>
      <p class="faint" style="margin:3px 0 10px">继承洛可原产品库的牌号、CAS、分类与别名。历史收录不等于澜晶已核实实际供货；报价、规格及证书仍需逐项确认。</p>
      <div class="row-flex" style="margin-bottom:10px">
        <input id="pq" style="max-width:240px" placeholder="搜索牌号 / CAS / 应用">
      </div>
      <div id="plist"></div></div>`;
  const draw = (items) => {
    $("#plist").innerHTML = items.length ? `<table class="tbl"><thead><tr>
      <th>牌号</th><th>CAS</th><th>分类</th><th>别名 / 说明</th></tr></thead><tbody>
      ${items.map((p) => `<tr><td><b>${esc(p.code)}</b></td><td>${esc(p.cas || "—")}</td>
        <td>${esc(p.category || "—")}</td>
        <td><span class="sub">${esc([p.aliases, p.applications, p.source !== "PRODUCT LIST-LUOKE CHEM.pdf" ? "历史来源：" + p.source : ""].filter(Boolean).join(" · ")) || "—"}</span></td></tr>`).join("")}
      </tbody></table>` : `<div class="faint">无匹配</div>`;
  };
  draw(r.items);
  $("#pq").addEventListener("input", () => {
    const v = $("#pq").value.trim().toLowerCase();
    draw(!v ? r.items : r.items.filter((p) =>
      [p.code, p.cas, p.category, p.aliases, p.applications].some((x) => String(x || "").toLowerCase().includes(v))));
  });
  const chk = async () => {
    const v = $("#pchk").value.trim();
    if (!v) { $("#pchkbox").innerHTML = ""; return; }
    const rr = await guard(() => api("/api/products/check?codes=" + encodeURIComponent(v)));
    $("#pchkbox").innerHTML = (rr.ok
      ? `<div class="alert ok">✓ 全部在清单内</div>`
      : `<div class="alert bad">⚠️ 清单外（不得对外承诺供应）：<b>${rr.unknown.map((u) => esc(u.input)).join("、")}</b></div>`)
      + (rr.known.length ? `<div class="faint" style="margin-top:6px">命中：` +
        rr.known.map((k) => `${esc(k.input)} → ${esc(k.code)}（${esc(k.category || "")}）`).join("；") + `</div>` : "");
  };
  $("#pchkgo").addEventListener("click", chk);
  $("#pchk").addEventListener("keydown", (e) => { if (e.key === "Enter") chk(); });
}

async function loadToolImports() {
  const r = await guard(() => api("/api/imports"));
  $("#toolsBody").innerHTML = `<div class="card"><h3>导入审计 <span class="n">${r.items.length} 次</span></h3>
    ${r.items.length ? `<table class="tbl"><thead><tr>
      <th>时间</th><th>来源文件</th><th>读取</th><th>新建</th><th>合并</th><th>跳过</th><th>备注</th></tr></thead><tbody>
      ${r.items.map((x) => `<tr><td>${esc(x.imported_at || "")}</td><td>${esc(x.source_file || "")}</td>
        <td>${x.rows_read ?? 0}</td><td>${x.rows_created ?? 0}</td><td>${x.rows_merged ?? 0}</td>
        <td>${x.rows_skipped ?? 0}</td><td><span class="sub">${esc(x.notes || "")}</span></td></tr>`).join("")}
    </tbody></table>` : `<div class="empty compact">暂无导入记录</div>`}</div>`;
}

function mailboxPreviewHtml(result) {
  const labels = { applied: "可关联客户", contact_only: "可关联联系人", unmatched: "未匹配客户", mailbox_only: "仅邮箱记录", ambiguous: "需要核实", duplicate: "已入库", ignored: "非本类邮件", needs_review: "需要复核", read_error: "读取失败" };
  return `<div class="alert ${result.ok ? "ok" : "warn"}">预览检查 ${Number(result.checked || 0)} 封。尚未写入邮件、修改客户或推进扫描位置。${result.stopped_on_error ? "读取失败后已停止，后续邮件未跳过。" : ""}</div>` +
    (result.items?.length ? `<table class="tbl"><thead><tr><th>发件人 / 地址</th><th>主题</th><th>处理结果</th><th>客户</th></tr></thead><tbody>${result.items.map(x => `<tr><td>${esc(x.recipient || x.from_addr || "—")}<div class="faint">UID ${esc(x.uid || "—")}</div></td><td>${esc(x.subject || "（无主题）")}</td><td>${esc(labels[x.match_status] || x.match_status)}${x.error ? `<div class="sub">${esc(x.error.includes("message_too_large") ? "邮件超过 2 MB 只读扫描上限，需单独处理大附件；扫描位置未跳过。" : x.error)}</div>` : ""}</td><td>${esc(x.customer_id || "—")}</td></tr>`).join("")}</tbody></table>` : '<div class="empty compact">本批次没有新邮件。</div>');
}

function mailboxOwnHeadersHtml(result) {
  const rows = result.items || [];
  return `<div class="alert ok">本人邮箱最近 ${Number(rows.length)} 封信头只读预览。未读取正文、附件，未判断是否退信或客户回复，也未修改 IMAP 游标、客户或跟进任务。</div>
    <div class="who">当前邮箱：${esc(result.account || "本人已绑定邮箱")}</div>
    ${rows.length ? `<table class="tbl"><thead><tr><th>邮件日期</th><th>发件人</th><th>主题</th><th>UID</th></tr></thead><tbody>
      ${rows.map(x=>`<tr><td>${esc(x.date||"—")}</td><td>${esc(x.from||"—")}</td><td>${esc(x.subject||"（无主题）")}</td><td>${esc(x.uid||"—")}</td></tr>`).join("")}
    </tbody></table>` : '<div class="empty compact">邮箱尚无可预览信头</div>'}`;
}

function bindMailboxPreview(kind,status) {
  $("#mailboxPreview")?.addEventListener("click", async event => {
    const button = event.currentTarget;
    button.disabled = true;
    try {
      // Use the server-advertised mailbox scope, not a username check.
      // The employee route calls only its own read-only IMAP connector.
      if (status?.scope === "signed_employee_mailbox_only") {
        const result=await api("/api/employee-workspace/channels/email/inbox-preview?limit=20");
        if(currentView==="tools" && currentTool===kind)
          $("#mailboxPreviewResult").innerHTML=mailboxOwnHeadersHtml(result);
      } else {
        const result=await post("/api/email-ingestion/preview",{kind,limit:20});
        if(currentView==="tools" && currentTool===kind)
          $("#mailboxPreviewResult").innerHTML=mailboxPreviewHtml(result);
      }
    } catch(error) {
      if(currentView==="tools" && currentTool===kind)
        $("#mailboxPreviewResult").innerHTML=`<div class="alert warn">邮箱只读预览失败：${esc(error?.message||"邮箱尚未连接")}</div>`;
    } finally { button.disabled = false; }
  });
}

async function loadToolBounces() {
  const draw = async () => {
    const r = await guard(() => api("/api/email-bounces/status"));
    const state = r.state || {};
    const counts = r.counts || {};
    const rows = r.recent || [];
    $("#toolsBody").innerHTML = `
      <div class="card">
        <h3>自动退信同步</h3>
        <div class="row-flex" style="margin-bottom:10px">
          <button class="primary" id="bounceSyncNow" ${r.sync_available === false ? "disabled title='本人邮箱自动退信入库尚未启用'" : ""}>扫描新退信</button>
          <button class="ghost" id="mailboxPreview">${r.scope === "signed_employee_mailbox_only" ? "本人邮箱信头预览" : "只读预览"}</button>
          <span class="pill ${r.enabled ? "ok" : "warn"}">${r.enabled ? "后台自动同步已开启" : "后台自动同步默认关闭"}</span>
          <span class="faint">文件夹：${esc(r.folder || "INBOX")} · 已处理至 UID ${state.last_uid || 0}</span>
        </div>
        <div class="faint">仅识别永久 DSN（5.x.x / 明确永久拒收）。普通客户回复在第 6 步不会保存正文、不会推进客户状态。开启后台自动同步需设置 EMAIL_BOUNCE_SYNC_ENABLED=1。</div>
        ${state.last_error ? `<div class="alert bad">最近同步错误：${esc(state.last_error)}</div>` : ""}
        <div class="who" style="margin-top:8px">已关联 ${counts.applied || 0} · 历史事件关联 ${counts.contact_only || 0} · 未匹配 ${counts.unmatched || 0} · 歧义 ${counts.ambiguous || 0}</div>
      </div>
      <div id="mailboxPreviewResult"></div>
      <div class="card"><h3>最近退信记录 <span class="n">${rows.length}</span></h3>
        ${rows.length ? `<table class="tbl"><thead><tr>
          <th>时间</th><th>退信地址</th><th>客户</th><th>匹配</th><th>原因</th><th>备用联系人</th>
        </tr></thead><tbody>
          ${rows.map((x) => `<tr>
            <td>${esc(String(x.bounced_at || x.created_at || "").slice(0, 16))}</td>
            <td><b>${esc(x.recipient || "—")}</b></td>
            <td>${x.customer_id ? `<span class="who" data-open="${esc(x.customer_id)}" style="cursor:pointer">${esc(x.customer_name || x.customer_id)}</span>` : "—"}</td>
            <td>${esc(x.match_status || "—")}</td>
            <td><span class="sub">${esc([x.status_code, x.diagnostic].filter(Boolean).join(" · ") || "—")}</span></td>
            <td>${esc(x.fallback_name || x.fallback_email || "—")}</td>
          </tr>`).join("")}
        </tbody></table>` : `<div class="empty compact">尚无自动退信记录</div>`}
      </div>`;
    $("#bounceSyncNow").addEventListener("click", async () => {
      const result = await guard(() => api("/api/email-bounces/sync", { method: "POST" }));
      toast(`退信扫描完成：检查 ${result.checked || 0} 封，关联 ${result.applied || 0} 个地址`, "ok");
      await draw();
    });
    bindMailboxPreview("bounces",r);
    $$("[data-open]").forEach((el) => el.addEventListener("click", () => {
      openCustomerFromAnywhere(el.dataset.open);
    }));
  };
  await draw();
}

async function loadToolReplies() {
  const draw = async () => {
    const r = await guard(() => api("/api/email-replies/status"));
    if (currentView !== "tools" || currentTool !== "replies") return;
    const state = r.state || {};
    const counts = r.counts || {};
    const rows = r.recent || [];
    $("#toolsBody").innerHTML = `
      <div class="card">
        <h3>澜晶收件监控</h3>
        <div class="row-flex" style="margin-bottom:10px">
          <button class="primary" id="replySyncNow" ${r.sync_available === false ? "disabled title='本人邮箱入库同步尚未启用'" : ""}>扫描新回复</button>
          <button class="ghost" id="mailboxPreview">${r.scope === "signed_employee_mailbox_only" ? "本人邮箱信头预览" : "只读预览"}</button>
          <span class="pill ${r.enabled ? "ok" : "warn"}">${r.enabled ? `自动检索已开启 · 每 ${Number(r.interval_seconds || 360) / 60} 分钟` : "自动检索未开启"}</span>
          <span class="faint">文件夹：${esc(r.folder || "INBOX")} · UIDVALIDITY ${esc(state.uidvalidity || "—")} · 已处理至 UID ${state.last_uid || 0}${state.last_sync_at ? ` · 最近扫描 ${esc(String(state.last_sync_at).slice(0,19))}` : ""}</span>
        </div>
        <div class="faint">${r.enabled ? "本人邮箱已纳入后台独立收信，关闭页面仍运行；此面板每 6 分钟刷新。" : "本人自动收件尚未开通，请到「邮件签名」查看邮箱连接状态。"}${r.sync_available === false ? "人工立即扫描暂不开放，避免与后台收件游标冲突。" : ""}只读预览不执行客户开发；仅已核实归属的真实回复进入客户处理，外发必须另外人工批准。</div>
        ${Number(r.pending_inbound_review || 0) > 0 ? `<div class="alert warn">本人邮箱有 <b>${Number(r.pending_inbound_review)}</b> 封来信因线程/身份证据不足而暂挂。请到「工具 → 邮件签名 → 待核验来信」进行人工核对；暂挂不是已回复、已发信或已经 AI 处理。</div>` : ""}
        ${state.last_error ? `<div class="alert bad">最近同步错误：${esc(state.last_error)}</div>` : ""}
        <div class="who" style="margin-top:8px">已关联 ${counts.applied || 0} · 未匹配 ${counts.unmatched || 0} · 仅邮箱记录 ${counts.mailbox_only || 0} · 歧义 ${counts.ambiguous || 0}</div>
      </div>
      <div id="mailboxPreviewResult"></div>
      <div class="card"><h3>最近收件记录 <span class="n">${rows.length}</span></h3>
        ${rows.length ? `<table class="tbl"><thead><tr>
          <th>时间</th><th>From</th><th>主题</th><th>类型</th><th>匹配</th><th>客户</th>
        </tr></thead><tbody>
          ${rows.map((x) => `<tr>
            <td>${esc(String(x.received_at_bj || x.created_at || "").slice(0, 16))}</td>
            <td><b>${esc(x.from_addr || "—")}</b>${x.from_name ? `<div class="sub">${esc(x.from_name)}</div>` : ""}</td>
            <td>${esc(x.subject || "（无主题）")}<details><summary>查看正文 / 附件信息</summary><pre class="mail-body">${esc(x.body_text || "（无正文）")}</pre>${(x.attachments || []).map(a => `<div class="sub">附件：${esc(a.filename || "未命名")} · ${esc(a.content_type || "")}${a.downloaded === false ? "（仅元数据，文件保留在邮箱）" : ""}</div>`).join("")}</details></td>
            <td>${x.kind === "mailbox_only" ? '<span class="pill st">本邮箱 / 系统来信</span>' : x.kind === "auto_reply" ? '<span class="pill st">自动回复</span>' : x.match_status === "applied" ? '<span class="pill ok">客户来信</span>' : '<span class="pill st">普通来信</span>'}</td>
            <td>${esc(x.match_status || "—")}${x.match_method ? `<div class="sub">${esc(x.match_method)}</div>` : ""}</td>
            <td>${x.customer_id ? `<span class="who" data-open="${esc(x.customer_id)}" style="cursor:pointer">${esc(x.customer_name || x.customer_id)}</span>` : "—"}</td>
          </tr>`).join("")}
        </tbody></table>` : `<div class="empty compact">尚无普通收件同步记录</div>`}
      </div>`;
    $("#replySyncNow").addEventListener("click", async () => {
      const result = await guard(() => api("/api/email-replies/sync", { method: "POST" }));
      toast(`回复扫描完成：检查 ${result.checked || 0} 封，入库 ${result.applied || 0} 封`, "ok");
      await draw();
    });
    bindMailboxPreview("replies",r);
    $$("[data-open]").forEach((el) => el.addEventListener("click", () => {
      openCustomerFromAnywhere(el.dataset.open);
    }));
    clearTimeout(mailboxRefreshTimer);
    mailboxRefreshTimer = setTimeout(() => {
      if (currentView === "tools" && currentTool === "replies") draw().catch(() => {});
    }, 360000);
  };
  await draw();
}

async function loadToolAIReplies() {
  const draw = async () => {
    const r = await guard(() => api("/api/email-ai/status?compact=1"));
    if (currentView !== "tools" || currentTool !== "ai-replies") return;
    await loadStats();
    if (currentView !== "tools" || currentTool !== "ai-replies") return;
    const p = r.provider || {}, rows = r.recent || [], pending = r.pending || [], counts = r.counts || {};
    // The original Alex tool can retain its established routes. Signed
    // employee adapters advertise *actual* commissioned actions. Never
    // present a clickable bulk/ignore/draft button pointing to a missing API.
    const capabilities = r.action_capabilities || {};
    const canSingle = Boolean(p.callable && capabilities.single_analyze !== false);
    const canBulk = Boolean(p.callable && capabilities.bulk_analyze !== false);
    const canIgnore = capabilities.ignore !== false;
    const canReanalyze = Boolean(p.configured && capabilities.reanalyze !== false);
    const canDraft = capabilities.draft !== false;
    const intake = r.inquiry_intake || {}, intakeRows = intake.recent || [];
    $("#toolsBody").innerHTML = `
      <div class="card">
        <h3>AI 客户回复分析 <span class="faint">（工具 → AI回复分析）</span></h3>
        <div class="row-flex" style="margin-bottom:10px">
          <button class="primary" id="aiAnalyzePending" ${canBulk ? "" : "disabled title='当前未开放批量分析，请在下方逐封分析已匹配来信'"}>${r.scope === "owner_and_mailbox_scoped_shared_reply_ai" ? "批量分析本人来信（最多5封）" : "分析待处理回复"}</button>
          <span class="pill ${p.callable ? "ok" : "warn"}">${p.paused ? "AI Provider 已暂停" : p.configured ? "AI Provider 已配置" : "AI Provider 未配置"}</span>
          <span class="faint">mode：${esc(p.mode || "disabled")} · 入站自动分析：${r.enabled && r.background_authorized && r.thread_alive ? "运行中" : "未运行"} · 每 ${Math.round((r.interval_seconds || 360) / 60)} 分钟检查</span>
        </div>
        <div class="faint">只分析已唯一匹配的真实客户回复。明确询价先准备报价待审批稿：身份、国家、公共邮箱和背调疑点保留为审核提醒，缺价留空，不阻挡准备报价。不虚构价格/COA/交期，不会自动批准、排程或发送；确认禁联、排除、错配等检查继续有效。</div>
        ${capabilities.bulk_analyze === false ? '<div class="faint">当前账号仅支持对本人已匹配来信逐封发起分析；批量分析、忽略、重分析与一键回复草稿未验收，不会提供可误操作的按钮。</div>' : ""}
        <div class="who" style="margin-top:8px">待分析 ${pending.length} · 已忽略 ${r.ignored || 0} · 已分析 ${counts.analyzed || 0} · 需人工复核 ${counts.needs_review || 0} · 失败 ${counts.failed || 0}</div>
        <div class="faint">最近检查：${esc(r.last_cycle?.at || "等待本轮运行")}。收件、询盘建档和回复草稿独立运行；主动获客与实际发送仍保持安全锁。</div>
      </div>
      <div class="card"><h3>新询盘 → 客户 / 初步背调 <span class="n">${intakeRows.length}</span></h3>
        <div class="faint">真实采购询盘自动去重建档，抓取官网初步证据，再接入回复待办和 AI。身份不明、历史限制、推广及系统来信不会直接进入自动开发。联系人与 WhatsApp 仍须核验。</div>
        ${intakeRows.length ? intakeRows.map(x => `<div class="contact">
          <div class="crow"><b>${esc(x.from_addr || "")}</b><span class="pill ${x.state === "ready" ? "ok" : "warn"}">${esc(({ready:"已接入回复流程",needs_review:"需人工核实",not_inquiry:"非采购询盘",research_pending:"背调待处理",research_failed:"背调重试中",failed:"处理失败",processing:"处理中"})[x.state] || x.state)}</span></div>
          <div class="who">${esc(x.subject || "（无主题）")}</div>
          <div class="sub">${esc(x.reason || "")}</div>
          ${x.customer_id ? `<span class="who" data-open="${esc(x.customer_id)}" style="cursor:pointer">查看客户：${esc(x.customer_name || x.customer_id)}</span>` : ""}
          ${Number(x.attempts || 0) >= 3 && ["failed", "research_failed"].includes(x.state) ? `<div class="sub">已达 3 次重试上限，需排查后再处理。</div>` : x.next_retry_at ? `<div class="sub">下次可重试：${esc(x.next_retry_at)} · 已尝试 ${Number(x.attempts || 0)} / 3</div>` : ""}
        </div>`).join("") : `<div class="empty compact">尚无新询盘识别记录；内部资料邮件不会计入。</div>`}
      </div>
      <div class="card"><h3>待处理回复 <span class="n">${pending.length}</span></h3>
        ${pending.length ? pending.map((x) => `<div class="contact">
          <div class="crow"><b>${esc(x.customer_name || x.customer_id)}</b><span class="faint">${esc(String(x.received_at_bj || "").slice(0,16))}</span></div>
          <div class="who">From：${esc(x.from_name ? `${x.from_name} <${x.from_addr || ""}>` : (x.from_addr || "—"))}</div>
          <div class="sub"><b>主题：</b>${esc(x.subject || "（无主题）")}</div>
          <details class="ai-mail-preview" style="margin-top:8px">
            <summary>查看完整邮件</summary>
            <div class="mail-body" style="margin-top:8px"><pre>${esc(x.body_text || "（邮件正文为空）")}</pre></div>
          </details>
          <div class="card" style="margin-top:10px;padding:10px">
            <div class="sub"><b>我的观点 / 补充判断（可选）</b></div>
            <textarea data-ai-initial-feedback="${esc(x.inbound_id)}" rows="3" style="width:100%;margin-top:6px" placeholder="例如：请优先判断客户真实采购意向，并注意这可能只是样品数量确认。你的观点会作为业务判断交给 AI，但不会被当成客户原话。"></textarea>
            <div class="faint" style="margin-top:5px">填写后会与首次 AI 分析一起提交；留空则按现有流程分析。最多 4000 字。</div>
          </div>
          <div class="row-flex" style="margin-top:10px">
            <button class="mini primary" data-ai-one="${esc(x.inbound_id)}" ${canSingle ? "" : "disabled"}>AI 分析</button>
            <button class="mini ghost" data-ai-ignore="${esc(x.inbound_id)}" ${canIgnore ? "" : "disabled title='当前账号暂未开放忽略回复，请通过回复处理任务操作'"}>忽略</button>
            <span class="faint">建议先查看完整邮件，再分析并对照 AI 结论。</span>
          </div>
        </div>`).join("") : `<div class="empty compact">暂无待分析的已匹配客户回复</div>`}
      </div>
      <div class="card"><h3>最近 AI 分析 <span class="n">${rows.length}</span></h3>
        ${rows.length ? rows.map((x) => {
          const prods = x.requested_products || [], unsupported = x.unsupported_products || [];
          const actions = x.requested_actions || [], risks = x.risk_flags || [];
          const providerAudit = (x.provider_payload || {})._provider_audit || {};
          const skillsLoaded = Array.isArray(providerAudit.skills_loaded) ? providerAudit.skills_loaded : [];
          const skillRouting = Array.isArray(providerAudit.skill_routing) ? providerAudit.skill_routing : [];
          const manualDraftAllowed = Boolean(x.reply_body && !x.reply_outbox_id);
          const hardRiskEditableDraft = Boolean(x.reply_body && !x.reply_outbox_id && (risks.length > 0 || x.status === "needs_human" || x.status === "needs_review"));
          return `<div class="contact">
            <div class="crow"><b>${esc(x.customer_name || x.customer_id)}</b><span class="pill ${x.status === "analyzed" ? "ok" : x.status === "needs_review" ? "warn" : "bad"}">${esc(x.status || "—")}</span></div>
            <div class="who">${esc(String(x.received_at_bj || x.analyzed_at || "").slice(0,16))} · ${esc(x.from_addr || "")} · ${esc(x.inbound_subject || "（无主题）")}</div>
            <div class="who">分析版本：v${Number(x.revision_no || 1)}${x.reanalyzed_at ? ` · 最近重分析 ${esc(String(x.reanalyzed_at).slice(0,16))}` : ""}</div>
            ${skillsLoaded.length ? `<div class="who"><b>本次 Skills：</b>${skillsLoaded.map(esc).join(" → ")}${providerAudit.audit_id ? ` · ${esc(providerAudit.audit_id)}` : ""}</div>` : skillRouting.length ? `<div class="who"><b>Skill 路由：</b>${skillRouting.map(esc).join(" → ")}</div>` : ""}
            ${x.human_feedback ? `<div class="alert ok"><b>上次个人观点：</b>${esc(x.human_feedback)}</div>` : ""}
            <div class="sub"><b>摘要：</b>${esc(x.summary || "—")}</div>
            <div class="who">AI状态：${x.status === "analyzed" ? "分析完成" : x.status === "needs_review" ? "需人工复核" : x.status === "failed" ? "分析失败" : esc(x.status || "—")} · 建议意图：${esc(x.suggested_intent || "—")} · 置信度：${x.confidence == null ? "—" : `${Math.round(Number(x.confidence) * 100)}%`} · 动作：${actions.length ? actions.map(esc).join("、") : "—"}</div>
            ${prods.length ? `<div class="who tags"><span>清单内产品</span>${prods.map((v) => `<span class="tag">${esc(v)}</span>`).join("")}</div>` : ""}
            ${unsupported.length ? `<div class="alert bad">清单外/未确认产品：${unsupported.map(esc).join("、")}</div>` : ""}
            ${risks.length ? `<div class="alert warn"><b>${x.reply_outbox_id ? "原分析风险记录（草稿已准备，不代表获准发送）：" : x.quote_preparation_available ? "原分析风险记录（不再阻挡准备报价）：" : "需复核："}</b>${risks.map(esc).join(" · ")}</div>` : ""}
            ${x.error ? `<div class="alert bad"><b>AI Provider 错误：</b>${esc(x.error)}</div>` : ""}
            <div class="sub"><b>${x.quote_preparation_available ? "原 AI 建议（保留供参考，准备报价已按新规则放行）：" : "建议下一步："}</b>${esc(x.suggested_next_step || "—")}</div>
            ${x.reply_body ? `<details class="ai-mail-preview" style="margin-top:8px"><summary>查看 AI 建议回复（仅建议）</summary><div class="mail-body" style="margin-top:8px"><b>${esc(x.reply_subject || "（无主题）")}</b><pre>${esc(x.reply_body)}</pre></div></details>` : ""}
            <div class="card" style="margin-top:10px;padding:10px">
              <div class="sub"><b>我的观点 / 补充判断</b></div>
              <textarea data-ai-feedback="${esc(x.inbound_id)}" rows="3" style="width:100%;margin-top:6px" placeholder="例如：我认为客户不是明确拒绝，而是在强调直接向厂家采购的价格优势。请结合这个判断重新分析，但不要把我的观点当成客户事实。"></textarea>
              <div class="row-flex" style="margin-top:8px">
                <button class="mini" data-ai-reanalyze="${esc(x.inbound_id)}" ${canReanalyze ? "" : "disabled title='当前账号尚未开放重分析'"}>结合我的观点重新分析</button>
                <span class="faint">会保留旧分析版本；若已有待审批草稿，会以当前草稿为基础生成修订版并重新进入审批，不会直接发送。</span>
              </div>
            </div>
            ${x.reply_outbox_id ? `<div class="alert ok">已生成待批准邮件草稿：<b>${esc(x.reply_outbox_id)}</b>。必须人工批准后才能进入发送流程。 <button class="mini primary" data-ai-approval="${esc(x.reply_outbox_id)}">去邮件审核</button></div>` : !canDraft ? '<div class="faint">可在本人客户详情的邮件草稿区创建待审批回复；此工具的一键生成入口尚未正式验收。</div>' : x.quote_preparation_available ? `<div class="row-flex" style="margin-top:8px"><button class="mini primary" data-ai-draft="${esc(x.inbound_id)}">生成报价草稿</button><span class="faint">查共享报价历史，缺价留空；保留原邮件线程，只进待审批，不发送。</span></div>` : (x.reply_body) ? `<div class="row-flex" style="margin-top:8px"><button class="mini primary" data-ai-manual-draft="${esc(x.inbound_id)}">一键生成待审核稿件</button><span class="faint">直接以 AI 建议回复生成待审批草稿（风险提示会一并保留供审核），不会自动发送。</span></div>${hardRiskEditableDraft ? `<details style="margin-top:8px"><summary class="faint">或先在线编辑后再生成待审核稿件</summary><div class="card" style="margin-top:8px;padding:10px" data-ai-hard-risk-editor="${esc(x.inbound_id)}"><label class="faint">主题</label><input data-ai-hard-risk-subject value="${esc(x.reply_subject || x.inbound_subject || "")}" style="width:100%;margin:4px 0 8px"><label class="faint">正文</label><textarea data-ai-hard-risk-body rows="9" style="width:100%;margin-top:4px">${esc(x.reply_body)}</textarea><div class="row-flex" style="margin-top:8px"><button class="mini primary" data-ai-hard-risk-draft="${esc(x.inbound_id)}">保存并生成待审核稿件</button><span class="faint">不会批准、排程或发送。</span></div></div></details>` : ""}` : ""}
          </div>`;
        }).join("") : `<div class="empty compact">尚无 AI 分析记录</div>`}
      </div>`;
    const runOne = async (id, button) => {
      if (button?.disabled) return;
      const feedbackEl = document.querySelector(`[data-ai-initial-feedback="${CSS.escape(id)}"]`);
      const feedback = (feedbackEl?.value || "").trim();
      if (feedback.length > 0 && feedback.length < 3) {
        toast("个人观点如填写，请至少输入 3 个字符", "bad");
        feedbackEl?.focus();
        return;
      }
      if (feedback.length > 4000) {
        toast("个人观点过长，请控制在 4000 字符以内", "bad");
        feedbackEl?.focus();
        return;
      }
      const oldText = button?.textContent || "AI 分析";
      if (button) { button.disabled = true; button.textContent = "AI 分析中…"; }
      const status = document.createElement("span");
      status.className = "faint";
      status.textContent = "正在调用 Codex 分析客户邮件，请稍候…";
      button?.parentElement?.appendChild(status);
      toast("AI 分析已开始，请等待结果…", "ok");
      try {
        const result = await post(`/api/email-inbound/${id}/analyze`, { create_draft: true, feedback: feedback || null });
        const a = result.analysis || {};
        status.textContent = "分析完成，正在刷新结果…";
        toast(a.reply_outbox_id ? `分析完成，已生成待批准草稿 ${a.reply_outbox_id}` : `分析完成：${a.status || "unknown"}`, a.status === "needs_review" ? "bad" : "ok");
        await draw();
      } catch (e) {
        status.textContent = `分析失败：${e?.message || e}`;
        status.className = "faint bad";
        if (button) { button.disabled = false; button.textContent = "重新分析"; }
        toast(`AI 分析失败：${e?.message || e}`, "bad");
      }
    };
    $("#aiAnalyzePending").addEventListener("click", async (ev) => {
      const button = ev.currentTarget, oldText = button.textContent;
      button.disabled = true; button.textContent = "批量分析中…";
      toast("批量 AI 分析已开始，请等待结果…", "ok");
      try {
        const result = await post("/api/email-ai/analyze-pending", {});
        toast(`AI分析完成：${result.analyzed || 0} 条，需复核 ${result.needs_review || 0} 条，草稿 ${result.drafts_created || 0} 封`, result.failed ? "bad" : "ok");
        await draw();
      } catch (e) {
        button.disabled = false; button.textContent = oldText;
        toast(`批量 AI 分析失败：${e?.message || e}`, "bad");
      }
    });
    $$("[data-ai-one]").forEach((b) => b.addEventListener("click", () => runOne(b.dataset.aiOne, b)));
    $$("[data-ai-reanalyze]").forEach((b) => b.addEventListener("click", async () => {
      if (b.disabled) return;
      const id = b.dataset.aiReanalyze;
      const ta = document.querySelector(`[data-ai-feedback="${CSS.escape(id)}"]`);
      const feedback = (ta?.value || "").trim();
      if (feedback.length < 3) {
        toast("请先填写你的观点或补充判断", "bad");
        ta?.focus();
        return;
      }
      const oldText = b.textContent;
      b.disabled = true;
      b.textContent = "重新分析中…";
      toast("正在结合你的观点重新分析…", "ok");
      try {
        const res = await post(`/api/email-inbound/${encodeURIComponent(id)}/reanalyze`, { feedback });
        const a = res.analysis || {};
        toast(a.revised_draft_id ? `重新分析完成：v${Number(a.revision_no || 1)} · 新审核稿 ${a.revised_draft_id}` : `重新分析完成：v${Number(a.revision_no || 1)} · ${a.status || "unknown"}`, a.status === "needs_review" ? "bad" : "ok");
        await draw();
      } catch (e) {
        b.disabled = false;
        b.textContent = oldText;
        toast(`重新分析失败：${e?.message || e}`, "bad");
      }
    }));
    $$("[data-ai-ignore]").forEach((b) => b.addEventListener("click", async () => {
      if (!confirm("确认忽略这封邮件的 AI 分析？邮件和 CRM 时间线会保留，只从待分析列表移除。")) return;
      b.disabled = true;
      try {
        await post(`/api/email-inbound/${encodeURIComponent(b.dataset.aiIgnore)}/ignore-ai`, {
          reason: "用户确认该邮件为测试内容或无需 AI 分析"
        });
        toast("已从 AI 待分析列表忽略", "ok");
        await draw();
      } catch (e) {
        b.disabled = false;
        toast(`忽略失败：${e?.message || e}`, "bad");
      }
    }));
    $$("[data-ai-draft]").forEach((b) => b.addEventListener("click", async () => {
      if (b.disabled) return;
      const oldText = b.textContent;
      b.disabled = true; b.textContent = "生成中…";
      try {
        const res = await post(`/api/email-inbound/${encodeURIComponent(b.dataset.aiDraft)}/analysis-draft`, {});
        const a = res.analysis || {};
        if (!a.reply_outbox_id) {
          toast(a.status === "needs_review" ? "该分析存在风险，未生成审核回复" : "未生成审核回复，请查看分析结果", "bad");
          b.disabled = false; b.textContent = oldText;
          await draw();
          return;
        }
        toast(`已生成待审批回复 ${a.reply_outbox_id}`, "ok");
        approvalFocus = { channel: "email", id: a.reply_outbox_id, sourceTaskId: null };
        setView("approvals");
      } catch (e) {
        b.disabled = false; b.textContent = oldText;
        toast(`生成审核回复失败：${e?.message || e}`, "bad");
      }
    }));
    $$("[data-ai-manual-draft]").forEach((b) => b.addEventListener("click", async () => {
      if (b.disabled) return;
      if (!confirm("把 AI 建议回复作为人工审核草稿加入原邮件线程？不会直接发送，仍需你在待审批页核对并批准。")) return;
      const oldText = b.textContent;
      b.disabled = true; b.textContent = "加入中…";
      try {
        const res = await post(`/api/email-inbound/${encodeURIComponent(b.dataset.aiManualDraft)}/manual-review-draft`, {
          reason: "用户在 AI 分析页主动选择将建议回复加入人工审核队列"
        });
        const a = res.analysis || {};
        if (!a.reply_outbox_id) throw new Error("未返回待审批邮件 ID");
        toast(`已加入待审批邮件 ${a.reply_outbox_id}`, "ok");
        approvalFocus = { channel: "email", id: a.reply_outbox_id, sourceTaskId: null };
        setView("approvals");
      } catch (e) {
        b.disabled = false; b.textContent = oldText;
        toast(`加入审核邮件失败：${e?.message || e}`, "bad");
      }
    }));
    $$("[data-ai-hard-risk-draft]").forEach((b) => b.addEventListener("click", async () => {
      if (b.disabled) return;
      const editor = b.closest("[data-ai-hard-risk-editor]");
      const subject = editor?.querySelector("[data-ai-hard-risk-subject]")?.value?.trim() || "";
      const bodyText = editor?.querySelector("[data-ai-hard-risk-body]")?.value?.trim() || "";
      if (!bodyText) {
        toast("请先填写并核对回复正文", "bad");
        return;
      }
      if (!confirm("确认已人工核对产品、数量、价格和收货信息，并将当前正文加入原邮件线程的待审批队列？")) return;
      const oldText = b.textContent;
      b.disabled = true; b.textContent = "生成中…";
      try {
        const res = await post(`/api/email-inbound/${encodeURIComponent(b.dataset.aiHardRiskDraft)}/manual-review-draft`, {
          reason: "用户在 AI 分析页人工核对并编辑硬风险回复后生成审核版本",
          subject,
          body_text: bodyText
        });
        const a = res.analysis || {};
        if (!a.reply_outbox_id) throw new Error("未返回待审批邮件 ID");
        toast(`已生成待审批邮件 ${a.reply_outbox_id}`, "ok");
        approvalFocus = { channel: "email", id: a.reply_outbox_id, sourceTaskId: null };
        setView("approvals");
      } catch (e) {
        b.disabled = false; b.textContent = oldText;
        toast(`生成审核版本失败：${e?.message || e}`, "bad");
      }
    }));
    $$("[data-ai-approval]").forEach((b) => b.addEventListener("click", () => {
      approvalFocus = { channel: "email", id: b.dataset.aiApproval, sourceTaskId: null };
      setView("approvals");
    }));
    $$("[data-open]").forEach((el) => el.addEventListener("click", () => {
      openCustomerFromAnywhere(el.dataset.open);
    }));
    clearTimeout(mailboxRefreshTimer);
    mailboxRefreshTimer = setTimeout(() => {
      const hasUnsavedFeedback = Array.from(document.querySelectorAll("#toolsBody textarea")).some(el => el.value.trim());
      if (currentView === "tools" && currentTool === "ai-replies" && !hasUnsavedFeedback && !$("#toolsBody textarea:focus")) draw().catch(() => {});
    }, 360000);
  };
  await draw();
}

async function loadToolFollowups() {
  const draw = async () => {
    const r = await guard(() => api("/api/email-followups/status"));
    const p = r.provider || {}, rows = r.recent || [], candidates = r.candidates || [], counts = r.counts || {};
    $("#toolsBody").innerHTML = `
      <div class="card">
        <h3>半自动客户跟进</h3>
        <div class="row-flex" style="margin-bottom:10px">
          <button class="primary" id="followupGenerateDue" ${p.configured ? "" : "disabled"}>为到期任务生成跟进草稿</button>
          <span class="pill ${p.configured ? "ok" : "warn"}">${p.configured ? "AI Provider 已配置" : "AI Provider 未配置"}</span>
          <span class="faint">后台生成：${r.enabled ? "已开启" : "默认关闭"} · 候选 ${candidates.length}</span>
        </div>
        <div class="faint">只处理已到期、open、明确为 Email 的发送待办。生成前会再次检查：客户未回复、未暂停/排除/合并、联系人可发送、没有其他待处理邮件、任务未过期且时间/渠道不歧义。安全结果只创建 email_outbox.awaiting_approval；绝不会自动批准、排程、发送，也不会发送 WhatsApp。</div>
        <div class="who" style="margin-top:8px">已生成 ${counts.generated || 0} · 需复核 ${counts.needs_review || 0} · 已阻止 ${counts.blocked || 0} · 失败 ${counts.failed || 0}</div>
      </div>
      <div class="card"><h3>到期候选 <span class="n">${candidates.length}</span></h3>
        ${candidates.length ? `<table class="tbl"><thead><tr><th>到期</th><th>客户</th><th>动作</th><th>生成状态</th><th></th></tr></thead><tbody>
          ${candidates.map((x) => `<tr>
            <td>${esc(String(x.due_date || "").slice(0,16))}</td>
            <td><span class="who" data-open="${esc(x.customer_id)}" style="cursor:pointer">${esc(x.customer_name || x.customer_id)}</span></td>
            <td>${esc(x.action || "—")}</td>
            <td>${esc(x.generation_status || "未生成")}${x.block_reason ? `<div class="sub">${esc(x.block_reason)}</div>` : ""}</td>
            <td><button class="mini" data-followup-one="${esc(x.task_id)}" ${p.configured ? "" : "disabled"}>生成</button></td>
          </tr>`).join("")}
        </tbody></table>` : `<div class="empty compact">当前没有到期 Email 跟进候选</div>`}
      </div>
      <div class="card"><h3>最近生成记录 <span class="n">${rows.length}</span></h3>
        ${rows.length ? rows.map((x) => {
          const prods = x.focus_products || [], unsupported = x.unsupported_products || [], risks = x.risk_flags || [];
          return `<div class="contact">
            <div class="crow"><b>${esc(x.customer_name || x.customer_id)}</b><span class="pill ${x.status === "generated" ? "ok" : x.status === "needs_review" ? "warn" : "bad"}">${esc(x.status || "—")}</span></div>
            <div class="who">待办 ${esc(x.task_id)} · 到期 ${esc(String(x.due_date || "").slice(0,16))} · ${esc(x.contact_email || "")}</div>
            <div class="sub"><b>动作：</b>${esc(x.action || "—")}</div>
            ${x.summary ? `<div class="sub"><b>AI摘要：</b>${esc(x.summary)}</div>` : ""}
            ${prods.length ? `<div class="who tags"><span>产品</span>${prods.map((v) => `<span class="tag">${esc(v)}</span>`).join("")}</div>` : ""}
            ${unsupported.length ? `<div class="alert bad">清单外/未确认产品：${unsupported.map(esc).join("、")}</div>` : ""}
            ${x.block_reason ? `<div class="alert warn">已阻止：${esc(x.block_reason)}</div>` : ""}
            ${risks.length ? `<div class="alert warn">需人工复核：${risks.map(esc).join(" · ")}</div>` : ""}
            ${x.outbox_id ? `<div class="alert ok">已创建待批准草稿 ${esc(x.outbox_id)}；仍需人工批准并再次确认发送/排程。</div>` : ""}
          </div>`;
        }).join("") : `<div class="empty compact">尚无半自动跟进生成记录</div>`}
      </div>`;
    const runOne = async (taskId) => {
      const result = await guard(() => post(`/api/tasks/${taskId}/generate-followup`, { create_draft: true }));
      const g = result.generation || {};
      const kind = g.status === "blocked" || g.status === "needs_review" ? "bad" : "ok";
      toast(g.outbox_id ? `已生成待批准草稿 ${g.outbox_id}` : `跟进生成结果：${g.status || "unknown"}${g.block_reason ? " · " + g.block_reason : ""}`, kind);
      await draw();
    };
    $("#followupGenerateDue").addEventListener("click", async () => {
      const result = await guard(() => post("/api/email-followups/generate-due", {}));
      toast(`跟进生成完成：草稿 ${result.drafts_created || 0} · 阻止 ${result.blocked || 0} · 需复核 ${result.needs_review || 0}`, result.failed ? "bad" : "ok");
      await draw();
    });
    $$("[data-followup-one]").forEach((b) => b.addEventListener("click", () => runOne(b.dataset.followupOne)));
    $$("[data-open]").forEach((el) => el.addEventListener("click", () => {
      openCustomerFromAnywhere(el.dataset.open);
    }));
  };
  await draw();
}

async function loadToolBackups() {
  const r = await guard(() => api("/api/backups"));
  if (!r) return;
  if (r.admin_only) {
    $("#toolsBody").innerHTML = `<div class="card"><h3>数据库备份</h3>
      <div class="alert warn">数据库备份、恢复和重建索引属于公司管理员权限。普通员工无权查看备份目录或操作正式数据库。</div></div>`;
    return;
  }
  $("#toolsBody").innerHTML = `<div class="card"><h3>数据库备份</h3>
      <div class="row-flex" style="margin-bottom:10px">
        <button class="primary" id="bkgo">立即备份</button>
        <button class="ghost" id="rkgo">重建全文索引</button>
        <span class="faint">备份用 VACUUM INTO，保证是完整一致的文件；默认保留最近 14 份</span>
      </div>
      <div class="faint">目录：${esc(r.dir)}</div>
      <div id="bklist">${r.count ? `<table class="tbl"><thead><tr>
        <th>文件</th><th>大小</th><th>时间</th></tr></thead><tbody>
        ${r.items.map((x) => `<tr><td>${esc(x.name)}</td><td>${x.size_kb} KB</td><td>${esc(x.mtime)}</td></tr>`).join("")}
      </tbody></table>` : `<div class="empty compact">还没有备份</div>`}</div></div>`;
  $("#bkgo").addEventListener("click", async () => {
    const rr = await guard(() => api("/api/backups", { method: "POST" }), "备份完成");
    toast(`已备份 ${rr.file}（${rr.size_kb} KB）`, "ok");
    loadToolBackups();
  });
  $("#rkgo").addEventListener("click", async () => {
    const rr = await guard(() => api("/api/reindex", { method: "POST" }));
    toast(`索引已重建：${rr.indexed} 条`, "ok");
  });
}

/* ============================================================
 * 启动
 * ============================================================ */
function nowLocalInput() {
  return beijingDateTimeInput(new Date());
}
const toTS = (v) => (v ? v.replace("T", " ") : null);
function closeModal() { $("#modal").className = "modal hidden"; $("#modal").innerHTML = ""; }

/* All CRM dialogs require an explicit close action. Legacy per-dialog
   backdrop/Escape listeners must never discard an edited form. */
function installExplicitModalClosePolicy() {
  const modal = $("#modal");
  if (!modal || modal.dataset.explicitCloseOnly === "1") return;
  modal.dataset.explicitCloseOnly = "1";
  modal.addEventListener("click", (event) => {
    if (event.target !== modal) return;
    event.preventDefault();
    event.stopImmediatePropagation();
  }, true);
  window.addEventListener("keydown", (event) => {
    if (event.key !== "Escape" || modal.classList.contains("hidden")) return;
    event.preventDefault();
    event.stopImmediatePropagation();
  }, true);

  const ensureCloseButton = () => {
    if (modal.classList.contains("hidden")) return;
    const card = modal.querySelector(".modal-card");
    if (!card || card.querySelector(".modal-dismiss-top")) return;
    const button = document.createElement("button");
    button.type = "button";
    button.className = "modal-dismiss-top";
    button.textContent = "×";
    button.title = "关闭弹框";
    button.setAttribute("aria-label", "关闭弹框");
    button.addEventListener("click", () => {
      // Use the dialog's own cancel path where one exists: confirmation
      // promises must resolve, and AI clarification must save its local draft.
      const dedicated = card.querySelector(
        "#actionConfirmCancel, #timePickerCancel, [data-ai-close]"
      );
      const cancel = dedicated && !dedicated.disabled ? dedicated :
        Array.from(card.querySelectorAll("button")).find((candidate) =>
          candidate !== button && !candidate.disabled &&
          ["取消", "关闭", "关闭预览", "关闭 ×", "稍后回答", "返回"].includes(
            candidate.textContent.trim()
          )
        );
      if (cancel) cancel.click();
      else closeModal();
    });
    card.prepend(button);
  };
  new MutationObserver(ensureCloseButton).observe(modal, {
    childList: true, subtree: true, attributes: true, attributeFilter: ["class"],
  });
  ensureCloseButton();
}

// Human stop-development record. The reason is controlled; the note stores
// the operator's evidence. This never creates an event or outbound message.
function openStopDevelopmentForm(customer, { setStatus = false } = {}) {
  const c = customer || currentCustomer;
  if (!c?.id) return;
  const reasons = Array.isArray(TAX.stop_development_reasons) && TAX.stop_development_reasons.length
    ? TAX.stop_development_reasons
    : ["行业不匹配", "重复客户", "无业务相关性", "明确拒绝", "无采购需求", "联系人无效", "竞争对手/同行", "合规/风险限制", "其他"];
  const options = [`<option value="">请选择停止开发原因</option>`]
    .concat(reasons.map(reason => `<option value="${esc(reason)}"${reason === c.stop_reason ? " selected" : ""}>${esc(reason)}</option>`)).join("");
  $("#modal").className = "modal";
  $("#modal").innerHTML = `<div class="modal-card detail-card stop-development-modal">
    <h3>${setStatus ? "停止开发确认" : "编辑停止开发记录"} · ${esc(c.name)}</h3>
    <div class="alert warn">停止开发后，CRM 不应再为该客户安排自动开发。历史邮件、回复和互动记录都会保留；这里仅保存内部判断，不会发送邮件或 WhatsApp。</div>
    <label>停止开发原因<select id="sd_reason" required>${options}</select></label>
    <label>停止开发备注<textarea id="sd_note" rows="5" maxlength="2000" placeholder="记录人工判断依据，例如官网主营业务、客户明确拒绝、重复客户编号或合规风险。">${esc(c.stop_note || "")}</textarea></label>
    <div class="hint" id="sd_hint">请选择原因。建议写明可复核的判断依据，方便以后避免 AI 或其他员工重新误判。</div>
    <div class="modal-actions"><button id="sd_cancel" class="ghost" type="button">取消</button><button id="sd_save" class="primary" type="button">${setStatus ? "确认停止开发并保存" : "保存停止开发记录"}</button></div>
  </div>`;
  $("#sd_cancel").addEventListener("click", closeModal);
  $("#modal").onclick = event => { if (event.target.id === "modal") closeModal(); };
  $("#sd_save").addEventListener("click", async event => {
    const reason = $("#sd_reason").value.trim();
    const note = $("#sd_note").value.trim();
    if (!reason) { $("#sd_hint").textContent = "请先选择停止开发原因。"; return; }
    const fields = { stop_reason: reason, stop_note: note };
    if (setStatus) fields.status = "不再开发";
    const button = event.currentTarget;
    button.disabled = true;
    try {
      await guard(() => patch(`/api/customers/${c.id}/fields`, {
        fields,
        reason: `${setStatus ? "人工停止开发" : "人工维护停止开发记录"}：${reason}${note ? "；" + note.slice(0, 120) : ""}`,
        human_approval: setStatus,
      }), setStatus ? "客户已停止开发并保存原因" : "停止开发记录已更新");
      closeModal();
      await loadList();
      await selectCustomer(c.id, { keepScroll: true });
    } catch (error) {
      button.disabled = false;
      const hint = $("#sd_hint");
      if (hint) hint.textContent = "保存失败：" + error.message;
    }
  });
}

// Customer-owned location correction. Deliberately no legal-entity research
// gate: this drives working-hour calculations, not verified buyer identity.
function openCustomerLocationForm(customer, options = {}) {
  const c = customer || currentCustomer;
  if (!c?.id) return;
  const suggestedCountry = !c.country ? String(options.suggestedCountry || "") : "";
  const suggestedTimezone = !c.tz && suggestedCountry ? String(options.suggestedTimezone || "") : "";
  const countries = [
    "中国", "中国台湾", "中国香港", "俄罗斯", "印度", "土耳其", "印度尼西亚", "泰国", "越南",
    "马来西亚", "巴西", "墨西哥", "美国", "加拿大", "英国", "荷兰",
    "德国", "法国", "西班牙", "阿联酋", "沙特阿拉伯", "埃及", "南非",
  ];
  const zones = [
    ["Asia/Yekaterinburg", "俄罗斯 · 乌法／叶卡捷琳堡（UTC+5）"],
    ["Europe/Moscow", "俄罗斯 · 莫斯科（UTC+3）"],
    ["Europe/Samara", "俄罗斯 · 萨马拉（UTC+4）"],
    ["Asia/Omsk", "俄罗斯 · 鄂木斯克（UTC+6）"],
    ["Asia/Novosibirsk", "俄罗斯 · 新西伯利亚（UTC+7）"],
    ["Asia/Krasnoyarsk", "俄罗斯 · 克拉斯诺亚尔斯克（UTC+7）"],
    ["Asia/Irkutsk", "俄罗斯 · 伊尔库茨克（UTC+8）"],
    ["Asia/Vladivostok", "俄罗斯 · 海参崴（UTC+10）"],
    ["Asia/Kamchatka", "俄罗斯 · 堪察加（UTC+12）"],
    ["Asia/Shanghai", "中国"],
    ["Asia/Taipei", "中国台湾"],
    ["Asia/Hong_Kong", "中国香港"],
    ["Asia/Kolkata", "印度"],
    ["Europe/Istanbul", "土耳其"],
    ["Asia/Jakarta", "印尼西部"],
    ["Asia/Makassar", "印尼中部"],
    ["Asia/Jayapura", "印尼东部"],
    ["Asia/Bangkok", "泰国／越南"],
    ["Asia/Kuala_Lumpur", "马来西亚"],
    ["Europe/London", "英国"],
    ["Europe/Amsterdam", "荷兰"],
    ["Europe/Berlin", "德国"],
    ["America/Sao_Paulo", "巴西 · 圣保罗"],
    ["America/Mexico_City", "墨西哥 · 墨西哥城"],
    ["America/Lima", "秘鲁 · 利马"],
    ["America/Bogota", "哥伦比亚 · 波哥大"],
    ["America/Santiago", "智利 · 圣地亚哥"],
    ["America/Argentina/Buenos_Aires", "阿根廷 · 布宜诺斯艾利斯"],
    ["America/New_York", "美国／加拿大 · 东部"],
    ["America/Chicago", "美国 · 中部"],
    ["America/Denver", "美国 · 山区"],
    ["America/Los_Angeles", "美国 · 西部"],
    ["Asia/Dubai", "阿联酋"],
    ["Asia/Riyadh", "沙特阿拉伯"],
    ["Asia/Seoul", "韩国"],
    ["Asia/Tokyo", "日本"],
    ["Asia/Ho_Chi_Minh", "越南"],
    ["Asia/Tashkent", "乌兹别克斯坦"],
    ["Asia/Beirut", "黎巴嫩"],
    ["Africa/Algiers", "阿尔及利亚"],
    ["Africa/Cairo", "埃及"],
    ["Africa/Johannesburg", "南非"],
    ["Europe/Rome", "意大利"],
    ["Europe/Paris", "法国"],
    ["Europe/Madrid", "西班牙"],
    ["Europe/Warsaw", "波兰"],
    ["Europe/Stockholm", "瑞典"],
    ["Europe/Minsk", "白俄罗斯"],
  ];
  const foldCountry = value => String(value || "").trim().normalize("NFKD").replace(/[\u0300-\u036f]/g, "").toLowerCase();
  const oneZone = {
    "中国": "Asia/Shanghai", "china": "Asia/Shanghai",
    "中国台湾": "Asia/Taipei", "台湾": "Asia/Taipei", "taiwan": "Asia/Taipei",
    "中国香港": "Asia/Hong_Kong", "香港": "Asia/Hong_Kong", "hong kong": "Asia/Hong_Kong",
    "印度": "Asia/Kolkata", "india": "Asia/Kolkata",
    "韩国": "Asia/Seoul", "south korea": "Asia/Seoul", "korea": "Asia/Seoul",
    "日本": "Asia/Tokyo", "japan": "Asia/Tokyo",
    "土耳其": "Europe/Istanbul", "turkey": "Europe/Istanbul", "turkiye": "Europe/Istanbul",
    "泰国": "Asia/Bangkok", "thailand": "Asia/Bangkok",
    "越南": "Asia/Ho_Chi_Minh", "vietnam": "Asia/Ho_Chi_Minh", "viet nam": "Asia/Ho_Chi_Minh",
    "马来西亚": "Asia/Kuala_Lumpur", "malaysia": "Asia/Kuala_Lumpur",
    "新加坡": "Asia/Singapore", "singapore": "Asia/Singapore",
    "菲律宾": "Asia/Manila", "philippines": "Asia/Manila",
    "巴基斯坦": "Asia/Karachi", "pakistan": "Asia/Karachi",
    "孟加拉": "Asia/Dhaka", "bangladesh": "Asia/Dhaka",
    "乌兹别克斯坦": "Asia/Tashkent", "uzbekistan": "Asia/Tashkent",
    "黎巴嫩": "Asia/Beirut", "lebanon": "Asia/Beirut",
    "英国": "Europe/London", "united kingdom": "Europe/London", "uk": "Europe/London",
    "荷兰": "Europe/Amsterdam", "netherlands": "Europe/Amsterdam",
    "德国": "Europe/Berlin", "germany": "Europe/Berlin", "deutschland": "Europe/Berlin",
    "法国": "Europe/Paris", "france": "Europe/Paris",
    "意大利": "Europe/Rome", "italy": "Europe/Rome", "italia": "Europe/Rome",
    "西班牙": "Europe/Madrid", "spain": "Europe/Madrid", "espana": "Europe/Madrid",
    "波兰": "Europe/Warsaw", "poland": "Europe/Warsaw", "polska": "Europe/Warsaw",
    "瑞典": "Europe/Stockholm", "sweden": "Europe/Stockholm",
    "瑞士": "Europe/Zurich", "switzerland": "Europe/Zurich",
    "比利时": "Europe/Brussels", "belgium": "Europe/Brussels",
    "白俄罗斯": "Europe/Minsk", "belarus": "Europe/Minsk", "беларусь": "Europe/Minsk",
    "科索沃": "Europe/Belgrade", "kosovo": "Europe/Belgrade",
    "阿联酋": "Asia/Dubai", "uae": "Asia/Dubai", "united arab emirates": "Asia/Dubai",
    "沙特": "Asia/Riyadh", "沙特阿拉伯": "Asia/Riyadh", "saudi arabia": "Asia/Riyadh",
    "秘鲁": "America/Lima", "peru": "America/Lima",
    "哥伦比亚": "America/Bogota", "colombia": "America/Bogota",
    "智利": "America/Santiago", "chile": "America/Santiago",
    "阿根廷": "America/Argentina/Buenos_Aires", "argentina": "America/Argentina/Buenos_Aires",
    "厄瓜多尔": "America/Guayaquil", "ecuador": "America/Guayaquil",
    "墨西哥": "America/Mexico_City", "mexico": "America/Mexico_City",
    "巴西": "America/Sao_Paulo", "brazil": "America/Sao_Paulo", "brasil": "America/Sao_Paulo",
    "阿尔及利亚": "Africa/Algiers", "algeria": "Africa/Algiers", "algerie": "Africa/Algiers",
    "埃及": "Africa/Cairo", "egypt": "Africa/Cairo",
    "摩洛哥": "Africa/Casablanca", "morocco": "Africa/Casablanca",
    "南非": "Africa/Johannesburg", "south africa": "Africa/Johannesburg",
  };
  const russian = value => /^(?:俄罗斯|russia|russian federation)$/i.test(value.trim());
  const recommend = (country, region) => {
    if (russian(country)) {
      if (/乌法|ufa|уфа|bashkort|巴什科尔/i.test(region)) return "Asia/Yekaterinburg";
      if (/莫斯科|moscow|москва/i.test(region)) return "Europe/Moscow";
      if (/叶卡捷琳堡|yekaterinburg|ekaterinburg/i.test(region)) return "Asia/Yekaterinburg";
      if (/萨马拉|samara/i.test(region)) return "Europe/Samara";
      if (/鄂木斯克|omsk/i.test(region)) return "Asia/Omsk";
      if (/新西伯利亚|novosibirsk/i.test(region)) return "Asia/Novosibirsk";
      if (/海参崴|vladivostok/i.test(region)) return "Asia/Vladivostok";
      return "";
    }
    const key = foldCountry(country);
    return oneZone[key] || oneZone[key.split("/")[0].trim()] || "";
  };
  $("#modal").className = "modal";
  $("#modal").innerHTML = `
    <div class="modal-card">
      <h3>${options.afterSave ? "确认客户国家／时区并重排邮件" : "设置客户国家／地区与时区"}</h3>
      <div class="hint">${esc(c.name)} · ${esc(c.id)}。由你直接修正地理资料，不需要工商主体核验。保存后推荐发送时间将重新计算，已有待审批邮件仍须你审核。</div>
      ${options.suggestionReason ? `<div class="alert warn">${esc(options.suggestionReason)}</div>` : ""}
      <label class="full">国家（可手动输入）<input id="locCountry" list="locCountryOptions" value="${esc(c.country || suggestedCountry)}" placeholder="例如：中国台湾" autocomplete="off"></label>
      <datalist id="locCountryOptions">${countries.map(x => `<option value="${esc(x)}"></option>`).join("")}</datalist>
      <label class="full">城市／地区（选填）<input id="locRegion" value="${esc(c.region || "")}" placeholder="例如：乌法（Ufa）"></label>
      <label class="full">客户时区（IANA，${options.afterSave ? "本次重排必填" : "俄罗斯等跨时区国家请填写"}）
        <input id="locTimezone" list="locTimezoneOptions" value="${esc(c.tz || suggestedTimezone)}" placeholder="例如：Asia/Yekaterinburg" autocomplete="off">
      </label>
      <datalist id="locTimezoneOptions">${zones.map(([id,description]) => `<option value="${esc(id)}" label="${esc(description)}"></option>`).join("")}</datalist>
      <div class="hint" id="locHint">时区用于计算当地工作日 09:00–16:00 的发信窗口，不用于认定企业法律主体或交易合规资格。</div>
      <div class="modal-actions">
        <button id="locCancel" class="ghost">取消</button>
        <button id="locSave" class="primary">${options.afterSave ? "确认保存并更新邮件时间" : "保存国家／时区"}</button>
      </div>
    </div>`;
  const country = $("#locCountry"), region = $("#locRegion"), zone = $("#locTimezone");
  let autoZone = !c.tz;
  const showHint = () => {
    const cc=country.value.trim(), rr=region.value.trim(), zz=zone.value.trim();
    const box=$("#locHint");
    if (russian(cc) && !zz) {
      box.textContent = "俄罗斯横跨多个时区，请输入城市并选择对应时区。乌法应选择 Asia/Yekaterinburg（UTC+5），不是莫斯科时间。";
      return;
    }
    if (!zz) {
      box.textContent = "未指定时区时，系统将根据国家推算；跨时区国家建议填写精确城市和时区。";
      return;
    }
    try {
      const local = new Intl.DateTimeFormat("zh-CN", {
        timeZone:zz, hour:"2-digit", minute:"2-digit",hour12:false,
      }).format(new Date());
      box.textContent = `当前客户当地时间约 ${local}（${zz}）。保存后按该时区计算推荐发送时间。`;
    } catch {
      box.textContent = "时区名称无效；请从建议列表中选择 IANA 时区。";
    }
  };
  const infer = () => {
    const suggested=recommend(country.value,region.value);
    if (suggested && (autoZone || !zone.value.trim())) {
      zone.value=suggested;
      autoZone=true;
    } else if (!suggested && autoZone) {
      zone.value="";
    }
    showHint();
  };
  country.addEventListener("input",()=>{autoZone=true;zone.value="";infer();});
  region.addEventListener("input",infer);
  zone.addEventListener("input",()=>{autoZone=false;showHint();});
  $("#locCancel").addEventListener("click",closeModal);
  $("#modal").addEventListener("click",e=>{if(e.target.id==="modal")closeModal();});
  $("#locSave").addEventListener("click",async()=>{
    const countryValue=country.value.trim(), regionValue=region.value.trim();
    const tzValue=zone.value.trim() || recommend(countryValue, regionValue);
    if (!countryValue) { toast("请填写客户国家","bad");return; }
    if (options.afterSave && !tzValue) {
      toast("为确保邮件可以正确重排，请选择客户所在的 IANA 时区","bad");return;
    }
    if (tzValue && !zone.value.trim()) zone.value = tzValue;
    if (russian(countryValue) && !tzValue) {
      toast("俄罗斯有多个时区，请先选择客户所在城市的时区","bad");return;
    }
    if (tzValue) try {
      new Intl.DateTimeFormat("zh-CN",{timeZone:tzValue});
    } catch { toast("时区无效，请从建议列表选择","bad");return; }
    const save=$("#locSave");save.disabled=true;
    try {
      await patch(`/api/customers/${encodeURIComponent(c.id)}/fields`,{
        fields:{country:countryValue,region:regionValue||null,tz:tzValue||null},
        reason:options.afterSave ? "邮件审批页负责人确认国家／地区／时区（用于当地工作时间）" : "客户资料页人工设置国家／地区／时区（用于当地工作时间）",
      });
      closeModal();
      if (typeof options.afterSave === "function") {
        await options.afterSave();
      } else {
        await selectCustomer(c.id,{keepScroll:true});
        await loadList();
        toast("客户国家与时区已保存，推荐发送时间已重新计算；邮件不会自动发送","ok");
      }
    } catch(e) {
      toast("保存失败："+e.message,"bad");
      save.disabled=false;
    }
  });
  if (!zone.value.trim() && country.value.trim()) infer();
  else showHint();
}

function openCustomerForm() {
  $("#modal").className = "modal";
  $("#modal").innerHTML = `
    <div class="modal-card">
      <h3>快速添加客户</h3>
      <div class="hint">主动筛选过的客户直接建档，优先进入首封准备。系统只补查重复、官网、官方邮箱及禁联门禁；完整采购背调可在首次联系之后继续。任何发信仍须人工审批。</div>
      <label class="full">公司官网 / 网址<input id="n_domain" placeholder="https://www.example.com" autocomplete="url"></label>
      <div class="grid2">
        <label>公司名称<input id="n_name" placeholder="选填；尚未核实可只输入官网"></label>
        <label>国家<input id="n_country" placeholder="选填"></label>
      </div>
      <label class="full">备注 / 客户需求<textarea id="n_notes" rows="2" placeholder="来源、相关产品、客户需求"></textarea></label>
      <details style="margin:10px 0">
        <summary>已有官网联系信息（选填 · 减少重复背调）</summary>
        <label class="full">官网公开邮箱<input id="n_official_email" type="email" placeholder="例如 info@客户官网域名"></label>
        <label class="full">显示该邮箱的官网页面<input id="n_official_url" type="url" placeholder="https://客户官网域名/contact"></label>
        <div class="hint">不确定就留空。填写的邮箱与页面只是研究线索，Worker 会验证官网实际内容及邮箱 MX，不能直接当成已核验联系人。</div>
      </details>
      <div class="hint" id="n_preview">官网只解析域名，不会将网页标题冒充已核验的公司名称。</div>
      <div class="modal-actions">
        <button id="n_cancel" class="ghost">取消</button>
        <button id="n_save" class="primary">添加到 CRM</button>
      </div>
    </div>`;
  $("#n_cancel").addEventListener("click", closeModal);
  $("#modal").addEventListener("click", (e) => { if (e.target.id === "modal") closeModal(); });
  async function previewQuickCustomer() {
    const website = $("#n_domain").value.trim();
    const name = $("#n_name").value.trim();
    if (!website && !name) return;
    try {
      const r = await api("/api/intake/preview?" + new URLSearchParams({ website, name }));
      $("#n_preview").textContent = r.existing_customer_id
        ? "已在 CRM 存在：" + r.existing_customer_id + "。提交不会重复创建。"
        : r.domain ? "识别官网域名：" + r.domain + "。公司名称仍需核实。"
        : "公司名称待核验；提交后会暂时禁止发信。";
    } catch (e) {
      $("#n_preview").textContent = "请检查官网地址：" + e.message;
    }
  }
  $("#n_domain").addEventListener("blur", previewQuickCustomer);
  $("#n_name").addEventListener("blur", previewQuickCustomer);
  $("#n_save").addEventListener("click", async () => {
    const name = $("#n_name").value.trim();
    const website = $("#n_domain").value.trim();
    if (!name && !website) { toast("请填写公司名或官网", "bad"); return; }
      const body = {
      company_name: name || null,
      website: website || null,
      country: $("#n_country").value.trim() || null,
        notes: $("#n_notes").value.trim() || null,
        official_contact_email: $("#n_official_email").value.trim() || null,
        official_contact_url: $("#n_official_url").value.trim() || null,
    };
    try {
      $("#n_save").disabled = true;
      const r = await post("/api/intake/quick", body);
      closeModal();
      await loadStats(); await loadList();
      if (r.customer_id) {
        toast(r.status === "existing" ? "已命中已有客户" : "已筛选客户建档成功，进入首封安全核验（暂禁发）", "ok");
        selectCustomer(r.customer_id);
      } else {
        toast("线索已接收，待核验后建档", "ok");
        setView("tools"); renderTool("customer-intake");
      }
    } catch (e) {
      $("#n_save").disabled = false;
      toast("创建失败：" + e.message, "bad");
    }
  });
}

// ============================================================ 潜客候选 MVP
const DISCOVERY_PRODUCT_PRESETS = {
  ao: ["AO-1010", "AO-1076", "AO-168"],
  hals: ["HALS-770", "HALS-944", "HALS-622"],
  uv: ["UV-531", "UV-328", "UV-329", "UV-P", "UV-234"],
  fr: ["BDP", "DBDPE", "BDDP", "FR-245", "BPS"],
  cable: ["AO-1010", "AO-168", "HALS-770", "HALS-944"],
  dbdpe: ["DBDPE"],
  ao168: ["AO-168"],
  hals770: ["HALS-770"],
};
function syncDiscoveryProductPresetState() {
  const sel = $("#prospectProducts"); if (!sel) return;
  const chosen = Array.from(sel.selectedOptions).map(o => o.value).sort();
  $$(".discovery-product-preset").forEach(btn => {
    const preset = (DISCOVERY_PRODUCT_PRESETS[btn.dataset.productPreset] || []).slice().sort();
    btn.classList.toggle("active", preset.length === chosen.length && preset.every((v, i) => v === chosen[i]));
  });
}
function applyDiscoveryProductPreset(key) {
  const sel = $("#prospectProducts"), preset = DISCOVERY_PRODUCT_PRESETS[key] || [];
  if (!sel || !preset.length) return;
  const available = new Set(Array.from(sel.options).map(o => o.value));
  Array.from(sel.options).forEach(o => { o.selected = preset.includes(o.value); });
  const missing = preset.filter(v => !available.has(v));
  syncDiscoveryProductPresetState();
  sel.dispatchEvent(new Event("change", { bubbles: true }));
  const hint = $("#prospectProductPresetHint");
  if (hint) hint.textContent = missing.length
    ? "已选择可用牌号；当前 Discovery 产品配置缺少：" + missing.join("、")
    : "已选择 " + preset.join(" + ") + "；可继续手工增减";
}
function bindDiscoveryProductPresets() {
  $$(".discovery-product-preset").forEach(btn => {
    if (btn.dataset.bound) return;
    btn.dataset.bound = "1";
    btn.addEventListener("click", () => applyDiscoveryProductPreset(btn.dataset.productPreset));
  });
  const sel = $("#prospectProducts");
  if (sel && !sel.dataset.presetBound) {
    sel.dataset.presetBound = "1";
    sel.addEventListener("change", syncDiscoveryProductPresetState);
  }
  syncDiscoveryProductPresetState();
}

async function loadDiscoveryProducts() {
  const productSel = $("#prospectProducts"), countrySel = $("#prospectCountry");
  if (productSel && !productSel.options.length) {
    const d = await api("/api/discovery/products?compact=1");
    const groups = new Map();
    (d.items || []).forEach((p) => {
      const category = p.category || "Other";
      if (!groups.has(category)) groups.set(category, []);
      groups.get(category).push(p);
    });
    productSel.innerHTML = Array.from(groups.entries()).map(([category, items]) =>
      '<optgroup label="' + esc(category) + '">' +
      items.map((p) => '<option value="' + esc(p.product_code) + '">' + esc(p.display_label || p.product_code) + '</option>').join("") +
      '</optgroup>'
    ).join("");
  }
  if (countrySel && !countrySel.dataset.loaded)
  bindDiscoveryProductPresets();
  if (countrySel && !countrySel.dataset.loaded) {
    const d = await api("/api/discovery/countries");
    countrySel.innerHTML = (d.groups || []).map((g) =>
      '<optgroup label="' + esc(g.region) + '">' +
      (g.countries || []).map((c) => '<option value="' + esc(c) + '">' + esc(c) + '</option>').join("") +
      '</optgroup>'
    ).join("");
    countrySel.dataset.loaded = "1";
  }
  await loadDiscoveryMarketReference();
  await loadDiscoverySourceRoi();
  await loadTradeDataDecision();
  await loadStrategyProgress();
}

async function loadDiscoverySettings(force=false) {
  const panel=$("#discoverySettingsPanel"), box=$("#discoverySettingsBody");
  if (!panel || !box || (!force && panel.dataset.loaded)) return;
  try {
    const d=await api('/api/discovery/settings'); panel.dataset.loaded='1';
    const prodGroups=new Map(); (d.products||[]).forEach(p=>{const k=p.category||'Other';if(!prodGroups.has(k))prodGroups.set(k,[]);prodGroups.get(k).push(p);});
    const countryGroups=new Map(); (d.countries||[]).forEach(c=>{const k=c.region||'Other';if(!countryGroups.has(k))countryGroups.set(k,[]);countryGroups.get(k).push(c);});
    const core=d.core||{};
    const coreHtml=`<div class="card"><h4>Core thresholds <span class="faint">新 Run 创建时快照；已有 Run 不受后续修改影响</span></h4><div class="row-flex">
      <label>Qualified threshold <input data-setting-core="qualified_threshold" type="number" min="40" max="90" value="${Number(core.qualified_threshold||60)}" style="width:80px"></label>
      <label>Review threshold <input data-setting-core="review_threshold" type="number" min="20" max="80" value="${Number(core.review_threshold||45)}" style="width:80px"></label>
      <label>Website research budget/query <input data-setting-core="website_research_budget" type="number" min="1" max="8" value="${Number(core.website_research_budget||3)}" style="width:80px"></label>
      <span class="faint">这是基础预算；商业结果密集时会自动扩展，最高 8。分数仍是 deterministic；设置不会触发自动重算、Promotion 或外联。</span></div></div>`;
    const productsHtml='<div class="card"><h4>Products</h4>'+Array.from(prodGroups.entries()).map(([cat,items])=>`<details><summary><b>${esc(cat)}</b> · ${items.filter(x=>x.is_active).length}/${items.length} enabled</summary><div class="row-flex">${items.map(p=>`<label class="pill"><input type="checkbox" data-setting-product="${esc(p.product_code)}" ${p.is_active?'checked':''}> ${esc(p.product_code)}</label>`).join('')}</div><div class="faint">关键词配置保持只读，避免误改匹配逻辑：${items.map(p=>esc(p.product_code)+' exact '+((p.exact_keywords||[]).length||0)+' / generic '+((p.generic_keywords||[]).length||0)).join(' · ')}</div></details>`).join('')+'</div>';
    const countriesHtml='<div class="card"><h4>Countries</h4>'+Array.from(countryGroups.entries()).map(([region,items])=>`<details><summary><b>${esc(region)}</b> · ${items.filter(x=>x.is_enabled).length}/${items.length} enabled</summary>${items.map(c=>`<div class="row-flex"><label><input type="checkbox" data-setting-country="${esc(c.country)}" ${c.is_enabled?'checked':''}> ${esc(c.country)}</label><select data-setting-country-priority="${esc(c.country)}"><option value="high" ${c.priority==='high'?'selected':''}>high</option><option value="normal" ${c.priority==='normal'?'selected':''}>normal</option><option value="low" ${c.priority==='low'?'selected':''}>low</option></select></div>`).join('')}</details>`).join('')+'</div>';
    const providersHtml='<div class="card"><h4>Providers</h4>'+(d.providers||[]).map(pr=>{
      const fixed=!!pr.fixed, urls=((pr.config||{}).directory_urls||[]).join('\n');
      if(fixed) return `<div><b>${esc(pr.display_name)}</b> · <span class="pill">${esc(pr.mode||'fixed')}</span> <span class="faint">${pr.provider_type==='web_search'?'基础发现来源，不能在这里关闭':pr.mode==='manual'?'人工证据，不是自动 Provider':'市场参考，不创建公司候选'}</span></div>`;
      return `<div class="card"><div class="row-flex"><label><input type="checkbox" data-setting-provider="${esc(pr.provider_id)}" ${pr.is_enabled?'checked':''}> <b>${esc(pr.display_name)}</b></label><span class="faint">${esc(pr.provider_type)}</span></div><label>公开目录 URLs（每行一个）<textarea data-setting-provider-urls="${esc(pr.provider_id)}" rows="3" style="width:100%">${esc(urls)}</textarea></label></div>`;
    }).join('')+'</div>';
    const registry=d.source_registry||{}, rs=registry.summary||{}, sourceItems=registry.items||[];
    const sourceRows=sourceItems.map(s=>`<tr><td><b>${esc(s.source_name||s.id)}</b><div class="faint">${esc(s.entry_url||'')}</div></td><td>${esc(s.source_type||'—')}<div class="faint">${esc(s.provider_type||'')}</div></td><td>${esc(s.country||'—')}<div class="faint">${esc((s.industry_tags||[]).join(' · ')||s.region||'')}</div></td><td>${esc(s.access_mode||'—')}</td><td>${esc(s.priority||'normal')} / ${esc(s.quality_tier||'C')}</td><td><span class="pill">${esc(s.crawl_health||'unknown')}</span><div class="faint">${s.last_success_at?'成功 '+esc(s.last_success_at):s.last_checked_at?'检查 '+esc(s.last_checked_at):'尚未检查'}${s.last_error?' · '+esc(s.last_error):''}</div></td><td>${s.is_enabled?'enabled':'disabled'}</td></tr>`).join('');
    const sourceRegistryHtml=`<div class="card"><h4>Source Registry <span class="pill">DS-04 Pilot</span></h4><div class="faint">只读 Source Health · 具体数据源与 Provider 分离。仅 enabled 且通过兼容性审计的 Source 参与当前小流量 Pilot；每个 Source 每 Run 最多 5 个公司域名，Source 本体永远不能成为 Prospect。</div><div class="row-flex"><span class="pill">总数 ${Number(rs.total||0)}</span><span class="pill">enabled ${Number(rs.enabled||0)}</span><span class="pill">国家 ${Number(rs.countries||0)}</span><span class="faint">health: ${esc(Object.entries(rs.by_health||{}).map(([k,v])=>k+' '+v).join(' · ')||'暂无数据')}</span></div>${sourceRows?`<div style="overflow:auto"><table><thead><tr><th>Source</th><th>Type / Provider</th><th>Country / Industry</th><th>Access</th><th>Priority / Tier</th><th>Health</th><th>State</th></tr></thead><tbody>${sourceRows}</tbody></table></div>`:'<div class="empty">尚未登记 Source。DS-02A 将建立首批 Exhibition / Association / Public Directory 来源池。</div>'}</div>`;
    box.innerHTML=coreHtml+productsHtml+countriesHtml+providersHtml+sourceRegistryHtml+'<div class="row-flex"><button class="primary" id="btnSaveDiscoverySettings">保存 Discovery Settings</button><span class="faint" id="discoverySettingsStatus"></span></div>';
    $("#btnSaveDiscoverySettings")?.addEventListener('click',saveDiscoverySettings);
  } catch(e) { box.innerHTML='<div class="alert bad">Settings 加载失败：'+esc(e.message)+'</div>'; }
}

async function saveDiscoverySettings() {
  const box=$("#discoverySettingsBody"), status=$("#discoverySettingsStatus"), btn=$("#btnSaveDiscoverySettings"); if(!box)return;
  const core={}; $$('[data-setting-core]',box).forEach(x=>core[x.dataset.settingCore]=Number(x.value));
  const products=$$('[data-setting-product]',box).map(x=>({product_code:x.dataset.settingProduct,is_enabled:x.checked}));
  const countries=$$('[data-setting-country]',box).map(x=>({country:x.dataset.settingCountry,is_enabled:x.checked,priority:box.querySelector(`[data-setting-country-priority="${x.dataset.settingCountry}"]`)?.value||'normal'}));
  const providers=$$('[data-setting-provider]',box).map(x=>{const ta=box.querySelector(`[data-setting-provider-urls="${x.dataset.settingProvider}"]`);return {provider_id:x.dataset.settingProvider,is_enabled:x.checked,config:{directory_urls:(ta?.value||'').split(/\n+/).map(v=>v.trim()).filter(Boolean)}};});
  btn.disabled=true; if(status)status.textContent='保存中…';
  try {
    const d=await api('/api/discovery/settings',{method:'PUT',headers:{'Content-Type':'application/json'},body:JSON.stringify({core,products,countries,providers})});
    toast('Discovery Settings 已保存','ok'); if(status)status.textContent='已保存 · changed '+Number(d.changed||0)+' · 只影响新 Run';
    const ps=$("#prospectProducts"), cs=$("#prospectCountry"); if(ps)ps.innerHTML=''; if(cs){cs.innerHTML='';delete cs.dataset.loaded;}
    delete $("#discoverySettingsPanel").dataset.loaded; await loadDiscoveryProducts(); await loadDiscoverySettings(true);
  } catch(e) { toast('Settings 保存失败：'+e.message,'bad'); if(status)status.textContent='保存失败：'+e.message; }
  finally { const b=$("#btnSaveDiscoverySettings");if(b)b.disabled=false; }
}

async function loadTradeDataDecision() {
  // Paid-provider evaluation stays separate from free public enrichment.
  const box=$("#tradeDataDecisionSummary"); if(!box)return;
  const country=$("#prospectCountry")?.value || "";
  const products=Array.from($("#prospectProducts")?.selectedOptions || []).map(o=>o.value);
  const code=products.length===1 ? products[0] : "";
  try {
    const q=`?country=${encodeURIComponent(country)}${code ? '&product_code='+encodeURIComponent(code) : ''}`;
    const d=await api('/api/discovery/trade-data-decision'+q), rates=d.current_rates||{}, gate=d.threshold||{};
    const pct=v=>v==null?'—':Math.round(Number(v)*100)+'%';
    const statusLabel={defer_insufficient_data:'暂缓：数据不足',evaluate_paid_trade_data:'可进入付费贸易数据评估',keep_free_sources:'继续免费来源'}[d.status]||d.status;
    const cls=d.status==='evaluate_paid_trade_data'?'warn':d.status==='defer_insufficient_data'?'muted':'ok';
    const thresholds=['discovered','qualified','promoted','real_replies'].map(k=>{const x=gate[k]||{};return `${k} ${Number(x.actual||0)}/${Number(x.required||0)}`;}).join(' · ');
    const criteria=(d.criteria||[]).map(c=>`<div class="faint">${c.met?'✓':'○'} ${esc(c.key)} · ${esc(c.rule)} · ${esc(c.meaning)}</div>`).join('');
    const next=(d.next_data_needed||[]).length ? '<div><b>下一次重评前需补：</b>'+d.next_data_needed.map(esc).join('；')+'</div>' : '<div class="faint">当前没有额外样本门槛缺口。</div>';
    const providers=((d.provider_candidates||{}).names||[]).map(esc).join(' / ') || 'Volza / Panjiva / ImportGenius';
    box.innerHTML=`<details class="trade-data-decision"><summary><b>Trade Data Decision</b> · <span class="pill ${cls}">${esc(statusLabel)}</span></summary>
      <div class="faint">决策门槛：${esc(thresholds)}</div>
      <div>当前免费来源：qualification ${pct(rates.qualification_rate)} · promotion ${pct(rates.promotion_rate)} · reply ${pct(rates.reply_rate)} · quote ${pct(rates.quote_rate)}</div>
      <div class="faint">付费候选仅作为评估对象：${providers}。系统不会自动购买、启用或抓取。</div>
      ${(d.reasons||[]).map(x=>'<div>'+esc(x)+'</div>').join('')}${criteria}${next}
      <div class="faint">Trade evidence touches ${Number(d.trade_evidence?.distinct_candidate_touches||0)} · Market references ${Number(d.market_reference?.count||0)} · Comparable free primary sources ${Number(d.free_source_coverage?.comparable_primary_sources||0)}</div>
    </details>`;
  } catch(e) { box.innerHTML='<div class="faint">Trade Data Decision 加载失败：'+esc(e.message)+'</div>'; }
}


async function loadStrategyProgress() {
  const box=$("#strategyProgressSummary"); if(!box)return;
  const country=$("#prospectCountry")?.value || "";
  const products=Array.from($("#prospectProducts")?.selectedOptions || []).map(o=>o.value);
  const code=products.length===1 ? products[0] : "";
  const q=`?country=${encodeURIComponent(country)}${code ? '&product_code='+encodeURIComponent(code) : ''}`;
  try {
    const [allocation,enrichment,tradeFirst,growth]=await Promise.all([
      api('/api/discovery/source-allocation'),
      api('/api/discovery/trade-enrichment?limit=10'),
      api('/api/discovery/trade-first'+q),
      api('/api/discovery/growth-readiness'),
    ]);
    const as=allocation.summary||{}, tf=tradeFirst.evidence||{}, la=growth.lookalike||{}, ti=growth.timing||{};
    const allocationLabel={
      locked_insufficient_maturity:'锁定：样本未成熟',
      advisory_ready:'Advisory Ready',
      runtime_active:'Runtime Active'
    }[allocation.status]||allocation.status;
    const sourceRows=(allocation.plan||[]).map(s=>
      '<div class="faint">'+
      (s.allocation_advisory_ready?'✓':'○')+' '+esc(s.source_name||s.source_id)+
      ' · '+esc(s.roi_stage||'insufficient_data')+
      (s.stable_direction?' · '+esc(s.stable_direction):'')+
      ' · D/Q/P/R '+Number(s.discovered||0)+'/'+Number(s.qualified||0)+'/'+Number(s.promoted||0)+'/'+Number(s.replied||0)+
      '</div>'
    ).join('');
    const enrichBtn=Number(enrichment.count||0)>0
      ? '<button class="mini" id="btnRunTradeEnrichment">运行一次 Enrichment（最多3家）</button>'
      : '';
    const blocked=(tradeFirst.blocked_by||[]).length
      ? '<div class="faint">锁定原因：'+tradeFirst.blocked_by.map(esc).join('；')+'</div>'
      : '<div class="faint">Gate 已满足，但仍需人工启动 Trade-first Pilot。</div>';
    box.innerHTML=
      '<details class="strategy-progress"><summary><b>DS-07/08 · Growth Strategy Gates</b> · '+
      '<span class="pill '+(allocation.status==='runtime_active'?'ok':'warn')+'">'+esc(allocationLabel)+'</span> '+
      '<span class="pill">Trade enrich queue '+Number(enrichment.count||0)+'</span></summary>'+
      '<div class="card"><b>DS-07 Source Allocation</b><div class="faint">必须同时满足 Mature ROI + 3 个成熟窗口同方向；单周期最大 ±20%，保留探索流量和 Web Search fallback。</div>'+
      '<div>成熟 Source '+Number(as.mature_sources||0)+'/'+Number(as.enabled_sources||0)+' · allocation advisory '+Number(as.allocation_advisory_ready||0)+' · runtime '+(allocation.runtime_enabled?'enabled':'off')+'</div>'+sourceRows+'</div>'+
      '<div class="card"><b>DS-08 Trade Evidence 自动 Enrichment</b><div>当前待 enrichment '+Number(enrichment.count||0)+' 家 · 每批最多 '+Number(enrichment.rules?.max_batch||3)+' · '+Number(enrichment.rules?.recheck_days||14)+' 天内不重复查。</div>'+
      '<div class="faint">Daily Acquisition 的 Research lane 会自动做最多 2 家公开贸易线索 enrichment；只写 evidence + V3 Shadow，不 Promotion、不外发。</div>'+enrichBtn+'</div>'+
      '<div class="card"><b>Trade-first Acquisition</b> <span class="pill '+(tradeFirst.pilot_ready?'ok':'warn')+'">'+(tradeFirst.pilot_ready?'Pilot Ready':'Locked')+'</span>'+
      '<div>trade-assisted sample '+Number(tf.trade_assisted_sample||0)+' · comparable free sources '+Number(tf.comparable_primary_sources||0)+' · lift '+(tf.trade_lift_signal?'yes':'no')+'</div>'+blocked+
      '<div class="faint">只有 qualification lift ≥10% 或 promotion lift ≥5% 后才允许人工启动；不会自动启用付费 provider。</div></div>'+
      '<div class="card"><b>HQ-04 Lookalike / HQ-05 Timing</b>'+
      '<div>Lookalike：<span class="pill '+(la.ready?'ok':'warn')+'">'+esc(la.status||'locked')+'</span> · V3 A/B '+Number(la.threshold?.v3_ab?.actual||0)+'/'+Number(la.threshold?.v3_ab?.required||10)+' · confirmed purchase '+Number(la.threshold?.strong_purchase?.actual||0)+'/'+Number(la.threshold?.strong_purchase?.required||3)+' · replies '+Number(la.threshold?.real_replies?.actual||0)+'/'+Number(la.threshold?.real_replies?.required||3)+'</div>'+
      '<div>Timing：<span class="pill '+(ti.ready?'ok':'warn')+'">'+esc(ti.status||'locked')+'</span> · dated signals '+Number(ti.threshold?.dated_timing_signals?.actual||0)+'/'+Number(ti.threshold?.dated_timing_signals?.required||5)+'</div>'+
      '<div class="faint">样本未成熟时只显示 readiness，不扩张 Lookalike；Timing 最高 5 分，不能把低 fit 候选抬成 A。</div>'+
      '<div>独立合格种子 '+Number(la.seed_count||0)+' 家 · 匿名画像 '+Number((la.profiles||[]).length)+' 组 · 7天最多1次试点，每次最多2个查询、5家候选，单查询最多2家官网研究；不加分、不自动晋级。</div>'+
      ((la.profiles||[]).length?'<div><select id="lookalikeProfile">'+(la.profiles||[]).map(p=>'<option value="'+esc(p.profile_id)+'">'+esc(p.scene)+' / '+esc(p.region)+' / '+esc(p.size)+' ('+Number(p.seed_count||0)+' seeds)</option>').join('')+'</select> <button class="mini" id="btnLookalikePreview">预览当前国家的相似客户试点</button></div>':'<div class="faint">暂无真实商业证据支持的画像。</div>')+
      '<div id="lookalikePreview"></div></div>'+
      '<div class="card"><b>V3 采购联系人研究质量</b><details><summary>展开采购联系人研究漏斗与待办</summary><div id="procurementFirstV3" class="faint">展开读取…</div></details></div>'+
      '<div class="card"><b>V3-11 成熟商业转化反馈</b><div id="v311Feedback" class="faint">读取成熟队列…</div></div>'+
      '<div class="card"><b>V3-12 自主获客健康</b><div id="v312Health" class="faint">读取健康状态…</div></div>'+

      '</details>';
    const procurementEl=$("#procurementFirstV3");
    procurementEl?.closest("details")?.addEventListener("toggle",async()=>{
      if(!procurementEl.closest("details").open||procurementEl.dataset.loaded==="1")return;
      try{
        const d=await api('/api/discovery/procurement-first-v3'),c=d.counts||{};
        const se=d.shared_business_evidence||{};
        const ac=d.account_conversion||{};
        const accountDetailRows=(ac.accounts||[]).map(a=>'<div class="faint"><b>'+esc(a.display_name||a.owner_user_id)+'</b> · 潜客研究 '+Number(a.prospect_research||0)+'（不同潜客 '+Number(a.distinct_prospects_researched||0)+'） · 联系人结果 '+Number(a.prospect_accepted_contact_events||0)+' · 晋升 '+Number(a.promotions||0)+' · 采购完成 '+Number(a.procurement_calls||0)+' · 首封 '+Number(a.first_touch||0)+' · 跟进 '+Number(a.followup||0)+' · 待审 '+Number(a.pending_email||0)+'，剩余 '+Number(a.remaining_email||0)+'</div>').join("");
        const accountRows=d.account_conversion?.accounts||[];
        const conversionHtml=accountRows.length?'<div style="margin:8px 0"><b>按业务账号 · 今日全系统开发转化</b>'+accountRows.map(a=>'<div><b>'+esc(a.display_name||a.owner_user_id)+'</b> · 潜客研究 '+Number(a.prospect_research||0)+'（剩余 '+Number(a.prospect_remaining||0)+(a.prospect_budget_scope==="company"?'，公司共享':'')+'） · 入 CRM '+Number(a.promotions||0)+' · 采购研究完成 '+Number(a.procurement_calls||0)+' · 首封 '+Number(a.first_touch||0)+' · 跟进 '+Number(a.followup||0)+' · 待审 '+Number(a.pending_email||0)+'/'+Number(a.email_cap||0)+' · Email 可用 '+Number(a.remaining_email||0)+'</div>').join('')+'<div class="faint">按当日事件统计，并非同一批潜客的因果转化；待审上限不是产出目标。</div></div>':'';
        const evidenceMetric=(k,label)=>{const x=se.rates?.[k]||{};return label+" "+Number(x.numerator||0)+"/"+Number(x.denominator||0)+(x.rate==null?"（暂无样本）":"（"+(100*x.rate).toFixed(1)+"%）");};
        const labels={v3_business_evidence_due:"企业证据补研待执行",v3_business_evidence_running:"企业证据补研中",v3_business_evidence_review:"企业证据待人工复核",buyer_route_ready:"采购入口就绪",related_route_ready:"相关联系人就绪",referral_ready:"深研后公共转介",research_due:"待研究",research_deferred:"延期/额度等待",research_retry:"等待重试",researching:"研究中",identity_hold:"身份待核",buyer_verification_pending:"采购邮箱待核验",buyer_evidence_review:"采购证据待复核",coverage_or_contact_review:"覆盖不足/待人工复核",human_contact_review:"无适合邮箱/待人工"};
        const metric=(k,label)=>{const x=d.rates?.[k]||{};return label+' '+Number(x.numerator||0)+'/'+Number(x.denominator||0)+(x.rate==null?'':'（'+(x.rate*100).toFixed(1)+'%）');};
        procurementEl.innerHTML='<div>已入库 '+Number(c.customers||0)+' 家 · '+esc(d.checked_at||"")+' · 采购研究前置 '+(d.enabled?"启用":"未启用")+'</div>'+
          '<div>'+[metric("named_buyer_discovery","具名采购线索"),metric("verified_buyer_route","有证据采购入口"),metric("technical_email","技术核验邮箱"),metric("qev_eligible_email","地址级可投递核验"),metric("human_reply_after_email","发送后真人回复")].join(" · ")+'</div>'+
          '<div style="margin:8px 0"><b>企业证据补研（Intake / V3 共用）</b><div>已入队 '+Number(se.queued||0)+' · 已完成 '+Number(se.finished||0)+' · 业务证据充分 '+Number(se.business_ready||0)+' · 来源待复核 '+Number(se.publisher_review_customers||0)+'</div><div>'+[evidenceMetric("research_success","补研成功率"),evidenceMetric("independent_source_reuse","独立来源复用率"),evidenceMetric("draft_after_recovery","补研后出稿率")].join(" · ")+'</div><div class="faint">补研后出稿为时间关联，不代表因果或回复；暂无样本不显示0%。独立原文不等同官网、采购事实或邮箱核验。</div></div>'+
          conversionHtml+
          (accountDetailRows?'<div style="margin:8px 0"><b>业务账号当日转化 · '+esc(ac.day||"")+'</b>'+accountDetailRows+'<div class="faint">晋升及采购为当日业务事件，非同批研究因果转化；首封含挂起及已发。</div></div>':'')+
          '<div>具名采购证据完整 '+Number(c.named_buyer_verified||0)+' 家；可准备 '+Number(c.ready||0)+' 家（仍需原产品、发送与审批检查）</div>'+
          '<div>'+Object.entries(d.states||{}).map(([k,n])=>esc(labels[k]||k)+' '+Number(n)).join(' · ')+'</div>'+
          '<div class="faint">学习仅建议，按成熟正向/真实回复证据复核；'+esc(d.role_learning?.status||"样本待积累")+'；不自动调整权重。技术核验不等于采购身份。</div>'+
          '<details><summary>逐家研究状态</summary>'+ (d.items||[]).map(r=>'<div class="faint">'+esc(r.customer_id)+' · '+esc(r.company)+' · '+esc(labels[r.state]||r.state)+' · '+esc(r.state?.startsWith("v3_business_")?(r.business_reason||""):(r.last_error||""))+' · 下次 '+esc(r.business_next_due_at||r.next_due_at||"—")+'</div>').join("")+'</details>';
        procurementEl.dataset.loaded="1";
      }catch(err){procurementEl.textContent="采购研究质量读取失败："+err.message;}
    });
    api('/api/acquisition/health-v3').then(h=>{
      const el=$("#v312Health");if(!el)return;
      el.innerHTML='<div>状态 '+esc(h.status)+' · '+esc(h.checked_at||'')+'</div>'+
        (h.issues||[]).map(i=>'<div><b>'+esc(i.title)+'</b> · '+esc(i.body)+'</div>').join('')+
        (h.waiting||[]).map(v=>'<div class="faint">等待：'+esc(v)+'</div>').join('')+
        '<div class="faint">推送订阅 '+Number((h.push||{}).enabled_subscriptions||0)+'；传输接受 '+esc((h.push||{}).latest_transport_accepted_at||'尚无')+'（不代表设备已显示）。</div>';
    }).catch(err=>{const el=$("#v312Health");if(el)el.textContent='健康读取失败：'+err.message;});
    api('/api/discovery/commercial-feedback-v3').then(f=>{
      const el=$("#v311Feedback"); if(!el)return;
      const rows=(f.windows||[]).map(w=>'<div>'+esc(w.start.slice(0,10))+' 至 '+esc(w.end_exclusive.slice(0,10))+'（不含末日） · 候选 '+Number(w.total.candidates||0)+' / 发送 '+Number(w.total.sent||0)+' / 正向 '+Number(w.total.positive_reply||0)+' / 报价 '+Number(w.total.quoted||0)+' / 寄样 '+Number(w.total.sample_shipped||0)+' / 成交 '+Number(w.total.won||0)+' · 自动回复 '+Number(w.total.automatic_reply||0)+' / 退信 '+Number(w.total.bounce||0)+'</div>').join('');
      el.innerHTML='<div>'+esc(f.status)+' · 运行调整 '+(f.runtime_enabled?'已授权':'关闭，仅建议')+' · 未成熟 D30 '+Number(f.immature_d30_candidates||0)+'</div>'+rows+
       '<div>稳定建议 '+Number((f.recommendations||[]).length)+' 条；主来源互斥，辅助来源不重复计入总量。</div>'+
       (f.recommendations||[]).map(r=>'<div>'+esc(r.dimension)+' / '+esc(r.value)+' / '+esc(r.direction)+'</div>').join('');
    }).catch(err=>{const el=$("#v311Feedback");if(el)el.textContent='反馈读取失败：'+err.message;});
    $("#btnLookalikePreview")?.addEventListener("click", async(e)=>{
      const profile=$("#lookalikeProfile")?.value, market=$("#prospectCountry")?.value||"";
      const target=$("#lookalikePreview");
      if(!profile||!market||!target)return;
      try{
        const plan=await api('/api/discovery/lookalike/preview?profile_id='+encodeURIComponent(profile)+'&country='+encodeURIComponent(market));
        target.innerHTML='<div class="faint">'+(plan.blocked_by||[]).map(esc).join('；')+'</div>'+
          (plan.queries||[]).map(q=>'<div class="faint">'+esc(q.query)+'</div>').join('')+
          (plan.eligible?'<button class="mini" id="btnLookalikeStart">明确确认并启动有限试点</button>':'');
        $("#btnLookalikeStart")?.addEventListener("click",async(ev)=>{
          if(!confirm("仅创建隔离的相似客户发现试点，不自动晋级或外发。确认启动？"))return;
          const button=ev.currentTarget;button.disabled=true;
          try{const r=await post('/api/discovery/lookalike/start',{profile_id:profile,country:market,confirm:true});toast('试点已建立：'+r.run_id,'ok');await renderProspects();}
          catch(err){toast('试点未启动：'+err.message,'bad');ev.currentTarget.disabled=false;}
        });
      }catch(err){target.textContent='预检失败：'+err.message;}
    });
    $("#btnRunTradeEnrichment")?.addEventListener("click", async(e)=>{
      const b=e.currentTarget, old=b.textContent; b.disabled=true;b.textContent='运行中…';
      try {
        const out=await post('/api/discovery/trade-enrichment/run?limit=3',{});
        toast('Trade enrichment：处理 '+Number(out.completed||0)+'，确认采购 '+Number(out.verified||0),'ok');
        await renderProspects(); await loadStrategyProgress();
      } catch(err) { toast('Trade enrichment 失败：'+err.message,'bad'); b.disabled=false;b.textContent=old; }
    });
  } catch(e) {
    box.innerHTML='<div class="faint">Strategy Gates 加载失败：'+esc(e.message)+'</div>';
  }
}

async function loadDiscoverySourceRoi() {
  // DS-06 keeps mature ROI statistics separate from DS-05 upstream Source Quality.
  // This panel never selects a winner or changes source allocation.
  const box=$("#discoveryRoiSummary"); if (!box) return;
  const country=$("#prospectCountry")?.value || "";
  const products=Array.from($("#prospectProducts")?.selectedOptions || []).map(o=>o.value);
  const code=products.length===1 ? products[0] : "";
  try {
    const q=`?country=${encodeURIComponent(country)}${code ? '&product_code='+encodeURIComponent(code) : ''}`;
    const d=await api('/api/discovery/roi'+q), t=d.totals||{}, rows=d.primary_attribution||[], assisted=d.assisted_attribution||[];
    const pct=(v)=>v==null?'—':Math.round(Number(v)*100)+'%';
    const threshold=d.threshold||{}, maturity=d.roi_maturity||{};
    const v2=d.v2_validation||{}, v2t=v2.threshold||{};
    const v2Gate='<div class="faint" style="margin-top:6px"><b>V2复核验证：</b>'+(v2.operational_ready?'✓':'○')+' reviewed qualified '+Number(v2t.reviewed_qualified?.actual||0)+'/'+Number(v2t.reviewed_qualified?.required||30)+' · promoted '+Number(v2t.promoted?.actual||0)+'/'+Number(v2t.promoted?.required||15)+' · real replies '+Number(v2t.real_replies?.actual||0)+'/'+Number(v2t.real_replies?.required||1)+' <span class="pill '+(v2.operational_ready?'ok':'warn')+'">'+(v2.operational_ready?'复核样本已达标':'复核样本未达标')+'</span><br><span class="faint">仅用于 V2 运营验证；不会替代 Discovery Qualified，也不会触发 Source 调流量。</span></div>';
    const matureGate=d.decision_ready
      ? '<span class="pill ok">成熟 ROI 总样本门槛已达到</span>'
      : '<span class="pill warn">成熟 ROI 样本不足</span> <span class="faint">总样本：discovered '+Number(threshold.discovered?.actual||0)+'/100 · qualified '+Number(threshold.qualified?.actual||0)+'/30 · promoted '+Number(threshold.promoted?.actual||0)+'/15 · real replies '+Number(threshold.real_replies?.actual||0)+'/1</span>';
    const maturitySummary='<div class="faint" style="margin-top:6px"><b>逐 Source 成熟度：</b>可 Early Comparison '+Number(maturity.comparable_source_count||0)+'/'+Number(maturity.primary_source_count||0)+' · Mature ROI '+Number(maturity.mature_source_count||0)+'/'+Number(maturity.primary_source_count||0)+' · Early Comparison 至少 '+Number(maturity.early_comparison_min_discovered||10)+' discovered / Source。<b>仅做统计观察，不自动调整流量。</b></div>';
    const stageLabel=(m)=>{
      const stage=String(m?.stage||'insufficient_data');
      if(stage==='mature_roi') return '<span class="pill ok">Mature ROI</span>';
      if(stage==='early_comparison') return '<span class="pill">Early Comparison</span>';
      const early=m?.early_comparison||{};
      return '<span class="pill warn">insufficient data '+Number(early.actual_discovered||0)+'/'+Number(early.required_discovered||10)+'</span>';
    };
    const sampleDetail=(m)=>{
      const mt=m?.mature_threshold||{};
      return 'Q '+Number(mt.qualified?.actual||0)+'/'+Number(mt.qualified?.required||30)+
        ' · P '+Number(mt.promoted?.actual||0)+'/'+Number(mt.promoted?.required||15)+
        ' · Reply '+Number(mt.real_replies?.actual||0)+'/'+Number(mt.real_replies?.required||1);
    };
    const table=rows.length ? '<div style="overflow:auto"><table><thead><tr><th>Source / Provider</th><th>Stage</th><th>Found</th><th>Qualified</th><th>Promoted</th><th>Contacted</th><th>Replied</th><th>Quoted</th><th>Won</th><th>Qual%</th><th>Prom%</th><th>Reply%</th><th>Quote%</th></tr></thead><tbody>' + rows.map(r=>'<tr><td>'+esc(r.source_label)+'<div class="faint">'+esc(r.source_key)+'</div></td><td>'+stageLabel(r.maturity)+'<div class="faint">'+esc(sampleDetail(r.maturity))+'</div></td><td>'+Number(r.discovered||0)+'</td><td>'+Number(r.qualified||0)+'</td><td>'+Number(r.promoted||0)+'</td><td>'+Number(r.contacted||0)+'</td><td>'+Number(r.replied||0)+'</td><td>'+Number(r.quoted||0)+'</td><td>'+Number(r.won||0)+'</td><td>'+pct(r.rates?.qualification_rate)+'</td><td>'+pct(r.rates?.promotion_rate)+'</td><td>'+pct(r.rates?.reply_rate)+'</td><td>'+pct(r.rates?.quote_rate)+'</td></tr>').join('') + '</tbody></table></div>' : '<div class="faint">当前筛选暂无可归因候选。</div>';
    const assistedLine=assisted.length ? '<div class="faint" style="margin-top:6px"><b>Assisted attribution：</b>'+assisted.map(r=>esc(r.source_label)+' / '+esc(r.source_key)+' '+Number(r.discovered||0)+' touched').join(' · ')+'</div>' : '';
    box.innerHTML='<details class="prospect-source-roi"><summary><b>DS-06 Source ROI</b> · '+Number(t.discovered||0)+' discovered · '+Number(t.promoted||0)+' promoted · <span class="pill">仅统计</span></summary><div style="margin:8px 0">'+matureGate+maturitySummary+v2Gate+'</div>'+table+assistedLine+'<div class="faint">Primary attribution：每个候选只计一个发现来源；Assisted attribution 可多来源。<10 discovered / Source 只显示 insufficient data；≥10 进入 Early Comparison；成熟 ROI 还要求更大量 qualified、promoted 和真实回复。当前不会输出 winner、不会自动开关 Source、不会调整流量。Draft/Pending 不算 contacted，退信不算 reply；Trade Map/Comtrade 市场参考不计公司来源 ROI。</div></details>';
  } catch (e) { box.innerHTML='<div class="faint">Source ROI 加载失败：'+esc(e.message)+'</div>'; }
}


let sourceQualityLoadedAt = 0;

function sourceQualityPct(v) {
  return v == null ? "—" : Math.round(Number(v) * 100) + "%";
}

function sourceQualityLossHtml(losses) {
  const specs = [
    ["country_reject", "国家不匹配"],
    ["supplier_peer_reject", "同行供应商"],
    ["nonbuyer_reject", "非买家"],
    ["product_signal_reject", "产品/应用不相关"],
    ["duplicate", "重复/已存在"],
    ["identity_reject", "主体/平台异常"],
    ["website_fetch_reject", "企业官网抓取失败"],
    ["source_identity_unresolved", "来源身份未核实"],
    ["source_buyer_gate_reject", "来源买家角色未通过"],
    ["other_reject", "历史原因未细分"],
  ];
  const items = specs
    .filter(([key]) => Number((losses || {})[key] || 0) > 0)
    .map(([key, label]) => '<span class="source-quality-loss' + (key === "other_reject" ? " neutral" : "") + '">' +
      esc(label) + " " + Number(losses[key] || 0) + "</span>");
  return items.length ? items.join("") : '<span class="faint">当前没有记录到明确淘汰项</span>';
}

function sourceQualityRunHtml(run) {
  const losses = run.losses || {};
  const topLoss = [
    ["国家", losses.country_reject],
    ["同行", losses.supplier_peer_reject],
    ["非买家", losses.nonbuyer_reject],
    ["产品", losses.product_signal_reject],
    ["重复", losses.duplicate],
    ["主体", losses.identity_reject],
    ["官网失败", losses.website_fetch_reject],
    ["身份未核实", losses.source_identity_unresolved],
    ["买家角色未通过", losses.source_buyer_gate_reject],
  ].filter(([,v]) => Number(v || 0) > 0)
   .map(([k,v]) => k + " " + Number(v))
   .join(" / ") || "无明确淘汰";
  return '<div class="source-quality-run-row">' +
    '<span><b>' + esc(run.run_id || "Run") + '</b><br><span class="faint">' + esc(String(run.started_at || "").slice(0,16)) + '</span></span>' +
    '<span>扫描<br><b>' + Number(run.scanned || 0) + '</b></span>' +
    '<span>预筛<br><b>' + Number(run.prefilter_pass || 0) + '</b></span>' +
    '<span>官网<br><b>' + Number(run.resolved || 0) + '</b></span>' +
    '<span>Research<br><b>' + Number(run.researched || 0) + '</b></span>' +
    '<span>' + esc(topLoss) + '<br><span class="faint">' + esc(run.attempt_kind||"未分类") +
    ((run.errors||[]).length?' · '+(run.errors||[]).map(esc).join("；"):'')+'</span></span>' +
  '</div>';
}

async function loadAq03ConversionDashboard() {
  const box = $("#aq03ConversionDashboard");
  if (!box) return;
  if (currentSignedActorId && currentSignedActorId !== "usr_alex") {
    const sec = box.closest("section");
    if (sec) sec.style.display = "none";
    return;
  }
  const selectedDate = $("#aq03ConversionDate")?.value || "";
  try {
    const url = "/api/discovery/conversion-funnel" +
      (selectedDate ? "?business_date=" + encodeURIComponent(selectedDate) : "");
    const d = await api(url);
    const all = d.source_cohort || {}, today = d.new_candidate_cohort_today || {};
    const operations = d.operations_not_attributed || {};
    const activity = d.activity_on_day || {};
    const chips = [
      ["累计发现", all.discovered], ["买家ICP候选", all.buyer_icp_candidate],
      ["A/B评分", all.grade_ab], ["官方邮箱入口", all.verified_official_channel],
      ["人工晋升", all.human_promoted], ["已发送", all.sent],
      ["真实回复", all.replied], ["已录报价", all.quoted], ["样品记录", all.sampled],
    ].map(([k,v]) => '<span class="pill">' + esc(k) + ' <b>' + Number(v||0) + '</b></span>').join(" ");
    const cols = (d.sources || []).map(s => {
      const v=s.all_time||{};
      return '<div class="source-quality-run-row">' +
        '<span><b>' + esc(s.name || s.id) + '</b><br><span class="faint">' +
          esc(s.attribution==="explicit_source_id"?"确切来源ID":"来源类型/Provider归因") +
          ' · ' + esc(s.origin||"unknown") + '</span></span>' +
        '<span>发现 <b>' + Number(v.discovered||0) + '</b></span>' +
        '<span>官方邮箱 <b>' + Number(v.verified_official_channel||0) + '</b></span>' +
        '<span>人工晋升 <b>' + Number(v.human_promoted||0) + '</b></span>' +
        '<span>回复 <b>' + Number(v.replied||0) + '</b> · 报价 <b>' +
          Number(v.quoted||0) + '</b> · 样品 <b>' + Number(v.sampled||0) + '</b></span></div>';
    }).join("");
    box.innerHTML =
      '<div class="source-quality-head"><div><b>AQ-03C · 真实获客转化</b><span class="pill">只读</span></div>' +
      '<span class="faint">北京时间 ' + esc(d.business_date||"") + '</span></div>' +
      '<div class="source-quality-overview">' + chips + '</div>' +
      '<p class="faint">所选日新发现：' + Number(today.discovered||0) +
        ' 家；其中官方邮箱入口 ' + Number(today.verified_official_channel||0) +
        ' 家。累计漏斗按候选去重；A/B和类别证据不代表买家真实采购。</p>' +
      '<p class="faint">所选日可追溯的实际事件：人工晋升 ' + Number(activity.human_promoted||0) +
        ' · 已发邮件 ' + Number(activity.sent||0) + ' · 有效回复 ' + Number(activity.replied||0) +
        ' · 报价 ' + Number(activity.quoted||0) + ' · 样品记录 ' + Number(activity.sampled||0) + '</p>' +
      '<details><summary>来源与转化归因（' + (d.sources||[]).length + ' 类）</summary>' +
         (cols || '<div class="faint">暂无可归因来源</div>') +
      '</details>' +
      '<p class="faint">独立运营账本（不计入上述来源转化）：CRM 客户 ' +
       Number(operations.all_customers||0) + '，其中历史知识迁入 ' +
       Number(operations.historical_knowledge_customers||0) + '；已发送 ' +
       Number(operations.sent_outbox_total||0) + '，真实回复 ' +
       Number(operations.confirmed_replies_total||0) + '，报价记录 ' +
       Number(operations.quotes_total||0) + '，样品 ' +
       Number(operations.samples_total||0) +
       '。无候选与客户可审计关联时，不把这些销售结果归功于潜客发现。</p>' +
      '<p class="faint">来源概览按候选首次来源证据归属；未有 Source ID 的按 Provider / 来源类型汇总，仅作诊断，不能用于源头ROI决策。所选日期是候选创建日，不是回复发生日。</p>';
  } catch(e) {
    if (String(e?.message || "").includes("Not Found") || String(e?.message || "").includes("404")) {
      const sec = box.closest("section");
      if (sec) sec.style.display = "none";
      return;
    }
    box.innerHTML='<div class="alert bad">AQ-03C 读取失败：'+esc(e.message)+'</div>';
  }
}

async function loadSourceQualityDashboard(force=false) {
  const box = $("#sourceQualityDashboard");
  if (!box) return;
  if (currentSignedActorId && currentSignedActorId !== "usr_alex") {
    box.style.display = "none";
    return;
  }
  const now = Date.now();
  if (!force && box.dataset.loaded === "1" && now - sourceQualityLoadedAt < 15000) return;
  try {
    const d = await api("/api/discovery/source-quality");
    sourceQualityLoadedAt = Date.now();
    box.dataset.loaded = "1";
    const t = d.totals || {};
    const noPromotion = Number(t.promoted || 0) === 0;
    const overview = [
      ["Source", Number(t.enabled_sources||0) + "/" + Number(t.sources||0)],
      ["可执行渠道", t.ready_sources],
      ["累计扫描记录", t.scanned],
      ["已记录去重域名（下限）", t.unique_observed_domains],
      ["跳过/未就绪", t.skipped_runs],
      ["预筛通过", t.prefilter_pass],
      ["官网", t.resolved],
      ["Research", t.researched],
      ["Buyer ICP", t.buyer_icp],
      ["候选", t.candidate_created],
      ["Promoted", t.promoted],
    ].map(([label,value]) => '<span class="pill">' + esc(label) + ' <strong>' + esc(label==="Source"?value:Number(value || 0)) + '</strong></span>').join("");

    const cards = (d.sources || []).map((s) => {
      const f = s.funnel || {}, l = s.losses || {}, r = s.rates || {}, q = s.early_quality || {};
      const sample = q.threshold?.discovered || {};
      const gradeLabel = String(q.display_grade || q.grade || "insufficient data");
      const scoreStatus = q.status === "graded"
        ? '<span class="pill ok">等级 ' + esc(gradeLabel) + '</span>'
        : '<span class="pill">样本不足 · ' + Number(sample.actual || 0) + '/' + Number(sample.required || 10) + '</span>';
      const health=s.operational_health||{}, lifecycle=health.lifecycle||{}, attempt=s.last_attempt||{};
      const status=s.readiness?.ready===false?"not_ready":s.crawl_health||"unobserved";
      const healthLabels={healthy:"近期运行正常",error:"最近运行失败",degraded:"近期连续异常",cooldown:"暂时冷却",identity_unresolved:"身份待核实",not_ready:"渠道未就绪",unobserved:"近期无运行",empty:"最近无结果",partial_coverage:"覆盖未完成"};
      const healthClass = status==="healthy"?"ok":status==="error"||status==="degraded"?"bad":status==="not_ready"||status==="cooldown"||status==="identity_unresolved"?"warn":"";
      const lifeLabels={new:"暂无近期自动运行",failure:"抓取失败",productive:"有新增",observed:"已观察",coverage_unknown:"覆盖未知",partial_coverage:"分批扫描中",repeated_result:"重复结果冷却",partial_window_retry:"同批未消费完，稍后续扫"};
      const stages = [
        ["累计扫描记录", f.scanned],
        ["去重域名下限", s.unique_observed_domains],
        ["预筛通过", f.prefilter_pass],
        ["官网解析", f.resolved],
        ["Research", f.researched],
        ["Buyer ICP", f.buyer_icp],
        ["Contactable", f.contactable],
        ["Qualified", f.qualified],
        ["Promoted", f.promoted],
      ].map(([label,value]) =>
        '<div class="source-quality-stage"><span class="num">' + Number(value || 0) + '</span><span class="label">' + esc(label) + '</span></div>'
      ).join("");
      const currentFailure=(s.current_errors||[]).length&&["error","degraded","cooldown"].includes(status);
      const errors = (currentFailure?'<div class="alert warn">最近实际运行异常（'+esc(attempt.at||"时间未知")+'）：'+(s.current_errors||[]).map(esc).join("；")+'</div>':'')+
        (status==="identity_unresolved"?'<div class="faint">最近运行已读取目录，但企业身份或买家角色核验未完整通过；不属于服务崩溃。</div>':'')+
        (status==="not_ready"?'<div class="alert warn">未就绪：调度器跳过该渠道，保留登记与历史。'+esc(s.readiness?.reason||"")+'</div>':'')+
        (s.historical_failure_count?'<details class="source-quality-runs"><summary>历史异常 '+Number(s.historical_failure_count)+' 次（最近 '+esc(s.last_failure?.at||"—")+'）</summary><div class="faint">'+(s.last_failure?.errors||[]).map(esc).join("；")+'</div></details>':'');
      const recent = (s.recent_runs || []).length
        ? '<details class="source-quality-runs"><summary>最近 ' + (s.recent_runs || []).length + ' 次实际来源运行</summary>' +
            (s.recent_runs || []).map(sourceQualityRunHtml).join("") + '</details>'
        : '';
      return '<article class="source-quality-card">' +
        '<div class="source-quality-card-head">' +
          '<div class="source-quality-card-title"><b>' + esc(s.source_name || s.source_id) + '</b>' +
            '<div class="faint">' + esc(s.country || "—") + ' · ' + esc(s.source_type || "—") + ' · ' +
            Number(s.run_count || 0) + ' 次实际运行 · <span class="pill ' + healthClass + '">' + esc(healthLabels[status]||status) + '</span>' +
            (s.enabled ? ' · 已登记启用' : ' · 未启用') + '</div><div class="faint">最近运行：'+esc(attempt.at||"暂无")+
            ' · V3 生命周期：'+esc(lifeLabels[lifecycle.state]||lifecycle.state||"未知")+
            (lifecycle.active?' · 下次复扫 '+esc(lifecycle.next_scan_after||""):'')+
            ' · 本轮可调度：'+(health.eligible_now?"是":"否")+' · 跳过记录 '+Number(s.skipped_runs||0)+'</div></div>' +
          '<div class="source-quality-score"><span class="pill">#' + Number(q.rank || 0) + '</span><span class="score">' + Number(q.score || 0).toFixed(1) + '</span><span class="faint">排序分</span>' + scoreStatus + '</div>' +
        '</div>' +
        '<div class="source-quality-funnel">' + stages + '</div>' +
        '<div class="source-quality-losses"><b class="faint">损耗：</b>' + sourceQualityLossHtml(l) + '</div>' +
        '<div class="source-quality-explain">' + esc(s.explanation || "") + '</div>' +
        '<div class="source-quality-rates">' +
          '<span>Identity ' + sourceQualityPct(r.identity_pass_rate) + '</span>' +
          '<span>ICP ' + sourceQualityPct(r.buyer_icp_pass_rate) + '</span>' +
          '<span>产品/应用 ' + sourceQualityPct(r.product_application_rate) + '</span>' +
          '<span>Contactable ' + sourceQualityPct(r.contactable_rate) + '</span>' +
          '<span>历史去重通过率 ' + sourceQualityPct(r.unique_company_rate) + '</span>' +
          '<span>False positive ' + sourceQualityPct(r.source_false_positive_rate) + '</span>' +
          '<span>候选 ' + Number(f.candidate_created || 0) + '</span>' +
        '</div>' + errors + recent +
      '</article>';
    }).join("");

    box.innerHTML =
      '<div class="source-quality-head"><div><b>来源质量与运行状态</b><span class="pill">V3</span></div>' +
      '<span class="faint">历史来源漏斗仅作参考；运行状态复用 V3 调度；成熟商业反馈与健康监控见下方策略进度</span></div>' +
      '<div class="source-quality-overview">' + overview + '</div>' +
      '<div class="faint">累计扫描是目录记录的累计观察次数，包含重复；去重域名仅统计已记录的官网域名，不能代表全部不同企业。仅含登记来源，不含 Web Search 全部获客。</div>'+
      (noPromotion
        ? '<div class="faint">当前这些登记来源尚无正式入库客户；属于商业产出状态，不是系统异常。</div>'
        : '<div class="faint">已入库 ' + Number(t.promoted || 0) + ' 个候选；成熟转化请看 V3-11。</div>') +
      '<div class="row-flex"><button class="ghost mini" id="sourceQualityV3Link">查看 V3 商业反馈与健康监控</button></div>'+
      '<div class="source-quality-grid">' + (cards || '<div class="source-quality-empty">暂无已登记来源实际运行数据。</div>') + '</div>';
    $("#sourceQualityV3Link")?.addEventListener("click",()=>{
      const target=$("#v311Feedback")||$("#strategyProgressSummary");
      if(target){for(let el=target.parentElement;el;el=el.parentElement)if(el.tagName==="DETAILS")el.open=true;
        target.scrollIntoView({block:"start",behavior:"smooth"});}
    });
  } catch (e) {
    if (String(e?.message || "").includes("Not Found") || String(e?.message || "").includes("404")) {
      box.style.display = "none";
      return;
    }
    box.innerHTML =
      '<div class="source-quality-head"><div><b>来源质量与运行状态</b><span class="pill">V3</span></div></div>' +
      '<div class="alert bad">Source Quality 加载失败：' + esc(e.message) + '</div>';
  }
}

async function loadDiscoveryMarketReference() {
  const box=$("#prospectMarketReference"), country=$("#prospectCountry")?.value;
  if (!box || !country) return;
  const products=Array.from($("#prospectProducts")?.selectedOptions || []).map(o=>o.value);
  const code=products.length===1 ? products[0] : "";
  try {
    const q=`?country=${encodeURIComponent(country)}${code ? '&product_code='+encodeURIComponent(code) : ''}&limit=5`;
    const d=await api('/api/discovery/market-references'+q), x=d.summary||{};
    if (!x.count) { box.textContent='市场参考：暂无（仅辅助选市场，不影响候选评分）'; return; }
    const val=x.value ? `${x.value}${x.unit ? ' '+x.unit : ''}` : '';
    box.textContent=`市场参考：${x.count} 条 · ${x.source_name||'公开贸易统计'}${x.latest_period?' · '+x.latest_period:''}${x.metric?' · '+x.metric:''}${val?' '+val:''} · 仅供选市场`;
  } catch (e) { box.textContent='市场参考：加载失败'; }
}

function buyerFitLabel(fit) {
  return ({
    target_buyer: "下游潜在买家",
    distributor_buyer: "分销/贸易买家",
    mixed_peer_buyer: "混合型：同行 + 潜在买家",
    supplier_peer: "同行供应商",
    unknown: "角色待确认"
  })[fit] || "角色待确认";
}

let latestDiscoveryRunId = null;
let latestDiscoveryRun = null;
let discoveryResultsMode = "current";
let discoveryAchievementView = "all";
let discoveryResultsLastKey = "";
let discoveryResultsLastLoadedAt = 0;

function discoveryTierLabel(value) {
  return ({high:"High · 高价值",medium:"Medium · 中等",low:"Low · 一般"})[String(value || "").toLowerCase()] || "待判断";
}

function discoveryResultStatusLabel(p) {
  const status = String(p.discovery_status || "");
  if (status === "promoted_to_crm") return "已转 CRM";
  if (status === "rejected") return "已排除";
  if (status === "on_hold") return "待复查";
  if (String(p.review_tier || "").toLowerCase() === "high") return "高价值候选";
  if (status === "qualified") return "已通过筛选";
  return "待研究";
}

function discoveryResultNextAction(p) {
  if (p.discovery_status === "promoted_to_crm") return "已进入正式 CRM，后续开发在客户页面继续。";
  if (p.discovery_status === "rejected") return "已排除，不再进入开发队列。";
  if (String(p.review_tier || "").toLowerCase() === "high") {
    return "高价值候选：优先核对主体、联系人并推进加入 CRM。";
  }
  const research = String(p.contact_research_status || "");
  if (research === "not_started" || !research) return "继续研究公司与采购 / 技术联系人。";
  if (research === "general_contact_only") return "已有普通入口，继续寻找采购 / 技术负责人或做转介。";
  if (research === "needs_manual_review") return "证据需要人工复核后再决定是否开发。";
  return "继续补充产品需求和联系人证据。";
}

function setDiscoveryResultsMode(mode) {
  discoveryResultsMode = mode === "history" ? "history" : "current";
  $$("#discoveryResultsPanel [data-discovery-results-mode]").forEach((b) => {
    const active = b.dataset.discoveryResultsMode === discoveryResultsMode;
    b.classList.toggle("primary", active);
    b.classList.toggle("ghost", !active);
  });
  const filters = $("#discoveryAchievementFilters");
  if (filters) filters.hidden = discoveryResultsMode !== "history";
}

function setDiscoveryAchievementView(view) {
  discoveryAchievementView = ["all","high","promoted","research","excluded"].includes(view) ? view : "all";
  $$("#discoveryAchievementFilters [data-discovery-achievement-view]").forEach((b) => {
    const active = b.dataset.discoveryAchievementView === discoveryAchievementView;
    b.classList.toggle("primary", active);
    b.classList.toggle("ghost", !active);
  });
}

function renderDiscoveryResultCards(data) {
  const body = $("#discoveryResultsBody");
  const summary = $("#discoveryResultsSummary");
  const scope = $("#discoveryResultsScope");
  const headline = $("#discoveryResultsHeadline");
  if (!body || !summary) return;
  const counts = data.counts || {};
  $$("[data-discovery-achievement-count]").forEach((el) => {
    el.textContent = Number(counts[el.dataset.discoveryAchievementCount] || 0);
  });

  if (discoveryResultsMode === "current") {
    const runLabel = data.run_id || latestDiscoveryRunId || "—";
    if (scope) scope.textContent = "当前 Run：" + runLabel;
    if (headline) headline.textContent = "这次到底筛出了谁；已转 CRM 的客户仍保留";
    summary.textContent = "本次共 " + Number(counts.all || 0) + " 个候选 · 高价值 " + Number(counts.high || 0) +
      " · 已转 CRM " + Number(counts.promoted || 0) + " · 待研究 " + Number(counts.research || 0) +
      " · 已排除 " + Number(counts.excluded || 0);
  } else {
    if (scope) scope.textContent = "全部历史 Discovery";
    if (headline) headline.textContent = "长期汇总：高价值、已转 CRM、待研究和已排除";
    summary.textContent = "历史成果 " + Number(counts.all || 0) + " 个 · 高价值 " + Number(counts.high || 0) +
      " · 已转 CRM " + Number(counts.promoted || 0) + " · 待研究 " + Number(counts.research || 0) +
      " · 已排除 " + Number(counts.excluded || 0);
  }

  const items = data.items || [];
  if (!items.length) {
    body.innerHTML = '<div class="empty compact">' +
      (discoveryResultsMode === "current" ? "这个 Run 暂时还没有筛出候选；服务器继续运行时这里会自动更新。" : "当前筛选条件下没有成果。") +
      '</div>';
    return;
  }

  body.innerHTML = items.map((p) => {
    const bucket = String(p.achievement_bucket || "research");
    const matches = p.matches || [];
    const productTags = matches.slice(0,5).map((m) => {
      const type = m.match_type === "strong" ? "明确" : (m.match_type === "medium" ? "较强" : "同类");
      return '<span class="tag">' + esc(m.product_code) + ' · ' + type + '</span>';
    }).join("");
    const statusLabel = discoveryResultStatusLabel(p);
    const tierLabel = discoveryTierLabel(p.review_tier);
    const reason = p.buyer_fit_reason || p.review_priority_reason || (matches[0] && matches[0].reason) || "等待进一步证据";
    const runInfo = p.discovery_run_id ? (" · " + p.discovery_run_id) : "";
    const crmAction = p.crm_customer_id
      ? '<button type="button" class="mini primary discovery-result-open-crm" data-customer="' + esc(p.crm_customer_id) + '">打开客户</button>'
      : '<button type="button" class="mini ghost discovery-result-open-prospect" data-candidate="' + esc(p.id) + '" data-company="' + esc(p.company_name || "") + '" data-run="' + esc(p.discovery_run_id || "") + '">在潜客候选中查看</button>';
    return '<div class="discovery-result-card ' + esc(bucket) + '">' +
      '<div class="discovery-result-head">' +
        '<div><div class="discovery-result-company">' + esc(p.company_name || p.domain || p.id) + '</div>' +
        '<div class="discovery-result-meta">' + esc(p.country || p.target_country || "国家待确认") + runInfo + (p.domain ? " · " + esc(p.domain) : "") + '</div></div>' +
        '<div class="discovery-result-badges"><span class="pill">' + esc(tierLabel) + '</span><span class="pill ' + (bucket === "promoted" ? "ok" : bucket === "high" ? "ok" : "") + '">' + esc(statusLabel) + '</span></div>' +
      '</div>' +
      '<div class="discovery-result-meta">Review Priority <b>' + Number(p.review_priority || 0) + '</b> · Score <b>' + Number(p.total_score || 0) + '</b> · ' + esc(buyerFitLabel(p.buyer_fit)) + '</div>' +
      (productTags ? '<div class="discovery-result-products">' + productTags + '</div>' : '<div class="discovery-result-products"><span class="tag">产品证据待补</span></div>') +
      '<div class="discovery-result-reason">' + esc(reason) + '</div>' +
      '<div class="discovery-result-actions">' + crmAction + '<span class="faint">' + esc(discoveryResultNextAction(p)) + '</span></div>' +
    '</div>';
  }).join("");

  $$(".discovery-result-open-crm", body).forEach((b) => b.addEventListener("click", async () => {
    if (!b.dataset.customer) return;
    try { await openCustomerFromAnywhere(b.dataset.customer); }
    catch (e) { toast("打开客户失败：" + e.message, "bad"); }
  }));
  $$(".discovery-result-open-prospect", body).forEach((b) => b.addEventListener("click", async () => {
    if (b.dataset.run) {
      latestDiscoveryRunId = b.dataset.run;
      $("#prospectRunScope").value = "current";
    }
    $("#prospectWorkView").value = "all";
    $("#prospectQ").value = b.dataset.company || "";
    await renderProspects();
    $("#prospectsBody")?.scrollIntoView({behavior:"smooth",block:"start"});
  }));
}

async function loadDiscoveryResults(force = false) {
  const body = $("#discoveryResultsBody");
  if (!body) return;
  setDiscoveryResultsMode(discoveryResultsMode);
  setDiscoveryAchievementView(discoveryAchievementView);
  if (discoveryResultsMode === "current" && !latestDiscoveryRunId) {
    renderDiscoveryResultCards({run_id:null,counts:{all:0,high:0,promoted:0,research:0,excluded:0},items:[]});
    return;
  }
  const key = discoveryResultsMode + "|" + (latestDiscoveryRunId || "") + "|" + discoveryAchievementView;
  const now = Date.now();
  if (!force && discoveryResultsLastKey === key && now - discoveryResultsLastLoadedAt < 1500) return;
  discoveryResultsLastKey = key;
  discoveryResultsLastLoadedAt = now;
  try {
    let url = "/api/discovery/achievements?limit=200&compact=1";
    if (discoveryResultsMode === "current") {
      url += "&run_id=" + encodeURIComponent(latestDiscoveryRunId) + "&view=all";
    } else {
      url += "&view=" + encodeURIComponent(discoveryAchievementView);
    }
    const data = await api(url);
    renderDiscoveryResultCards(data);
  } catch (e) {
    body.innerHTML = '<div class="alert bad">Discovery 结果加载失败：' + esc(e.message) + '</div>';
  }
}


function renderDiscoveryRunSummary(run) {
  const el = $("#discoveryRunSummary");
  if (!el || !run) return;
  const p = run.progress || {}, s = run.summary || {}, rb = s.rejection_breakdown || {};
  const top = Object.entries(rb).sort((a,b) => b[1] - a[1]).slice(0, 4)
    .map(([k,v]) => `${k} ${v}`).join(" · ");
  const queries = run.queries || [];
  const strategyCount = queries.filter((q) => q.query_type === "buyer_strategy").length;
  const strategyExamples = queries.filter((q) => q.query_type === "buyer_strategy").slice(0, 2)
    .map((q) => q.query).join("；");
  el.textContent = `Run ${run.id} · ${p.processed_queries || p.next_query_index || 0}/${p.total_queries || queries.length || 0}` +
    ` · 新候选 ${s.new_candidates || 0} · 已有潜客新增产品机会 ${s.existing_prospect_enriched || 0}` +
    ` · qualified ${s.qualified_created || 0} · filtered ${s.filtered_count || 0}` +
    (strategyCount ? ` · 买家/应用策略 ${strategyCount} 条：${strategyExamples}` : "") +
    (top ? ` · 主要过滤：${top}` : "");
}

async function ensureLatestDiscoveryRun() {
  if (latestDiscoveryRunId) return latestDiscoveryRun;
  try {
    const d = await api("/api/discovery/runs?limit=1");
    const run = (d.items || [])[0];
    if (run) {
      latestDiscoveryRunId = run.id;
      latestDiscoveryRun = run;
      renderDiscoveryRunSummary(run);
    }
    return run || null;
  } catch (_) { return null; }
}

function prospectHasSpecificProductEvidence(p) {
  if (Number(p.product_match_count || 0) > 0) return true;
  return Array.isArray(p.matches) && p.matches.length > 0;
}

function prospectSourceKey(p) {
  const s = p.source_summary || {};
  return String(s.source_key || s.source_id || s.source_type || "unknown");
}

function prospectSourceTypeLabel(value) {
  return ({
    exhibition_directory:"展会",
    association_directory:"协会",
    web_search_result:"Web Search",
    public_directory:"公开目录",
    unknown:"来源待确认",
  })[String(value || "unknown")] || String(value || "来源待确认");
}

function prospectSourceLabel(p) {
  const s = p.source_summary || {};
  return String(s.source_name || prospectSourceTypeLabel(s.source_type));
}

function syncProspectSourceFilter(items) {
  const sel = $("#prospectSourceFilter");
  if (!sel) return;
  const current = sel.value || "all";
  const choices = new Map();
  (items || []).forEach((p) => {
    const key = prospectSourceKey(p);
    if (!key || key === "unknown") return;
    if (!choices.has(key)) choices.set(key, prospectSourceLabel(p));
  });
  const options = ['<option value="all">全部来源</option>'].concat(
    Array.from(choices.entries())
      .sort((a,b) => String(a[1]).localeCompare(String(b[1]), "zh-CN"))
      .map(([key,label]) => '<option value="' + esc(key) + '">' + esc(label) + '</option>')
  );
  sel.innerHTML = options.join("");
  sel.value = choices.has(current) || current === "all" ? current : "all";
}

function prospectBusinessState(p) {
  const status = String(p.discovery_status || "");
  if (["promoted_to_crm", "rejected"].includes(status)) return "processed";
  // A review date being due does NOT release AQ-03 holds. Only a verified
  // evidence-change reassessment can authorize the next safe research lane.
  if (status === "on_hold") return "deferred";
  const fit = String(p.buyer_fit || "");
  const validBuyer = ["target_buyer", "distributor_buyer"].includes(fit);
  const countryOk = String(p.country_validation_status || "") !== "mismatch";
  const buyerIcpRetained = !!(p.buyer_icp_signal || {}).retained;
  const hasProductEvidence = prospectHasSpecificProductEvidence(p);
  const score = p.v2_score || {};
  const v2 = Number(score.total_score || 0);
  const productScore = Number(score.product_score || 0);
  const industryScore = Number(score.industry_score || 0);
  const acceptedRelevant = Number((p.contact_summary || {}).accepted_relevant || 0);
  const acceptedGateway = Number((p.contact_summary || {}).accepted_gateway || 0);

  // DS-04C: audited Buyer ICP without a concrete product match is valuable,
  // but must not be shown as "recommended" or sent to contact-first work.
  if (validBuyer && countryOk && buyerIcpRetained && !hasProductEvidence) return "buyer_evidence";
  if (validBuyer && countryOk && acceptedRelevant > 0 && v2 >= 45) return "recommended";
  if (validBuyer && countryOk && acceptedRelevant === 0 && acceptedGateway > 0 && v2 >= 40 && productScore > 0 && industryScore > 0) return "gateway";
  // Contact=0 itself depresses V2 score. If buyer/product/industry evidence is
  // already meaningful, make the missing contact the user's next action instead
  // of sending the company back to a generic "manual review" bucket.
  if (validBuyer && countryOk && acceptedRelevant === 0 && v2 >= 40 && productScore > 0 && industryScore > 0) return "contacts";
  return "review";
}

function prospectBusinessMeta(state) {
  return {
    recommended: {label:"推荐开发", desc:"客户、具体产品证据和联系人基础都已成立。"},
    gateway: {label:"可转介开发", desc:"产品证据基本成立，已有官网公开且人工接受的转介入口。"},
    buyer_evidence: {label:"买家明确 · 待产品证据", desc:"Buyer ICP 已成立，但具体牌号/类别采购证据不足；先验证应用和采购需求，不要硬推产品。"},
    contacts: {label:"待找联系人", desc:"买家和产品证据基本成立，当前主要缺采购/技术入口。"},
    review: {label:"待人工判断", desc:"买家属性、产品证据、国家或同行风险还需要确认。"},
    deferred: {label:"待复查", desc:"本轮已处理，无需今天继续；到复查日期会自动重新进入需要处理的队列。"},
    processed: {label:"已处理", desc:"已加入 CRM 或已排除。"},
  }[state] || {label:"待判断", desc:"需要人工确认。"};
}

function prospectRecommendationLabel(vs) {
  return ({A:"很高",B:"高",C:"可开发",D:"待判断"})[String((vs || {}).grade || "D")] || "待判断";
}

function prospectResearchOutcomeLabel(value) {
  return ({
    researching:"研究中",
    target_candidates_found:"找到目标角色候选",
    gateway_found:"找到官网转介入口",
    historical_candidates_found:"历史研究已有候选",
    general_contact_only:"只有普通联系方式",
    no_contact_found:"未找到联系人",
    needs_manual_review:"需要人工补查",
  })[String(value || "")] || "";
}

function prospectBusinessGap(p, state) {
  const gaps = [];
  if (String(p.country_validation_status || "") === "mismatch") gaps.push("国家不匹配");
  else if (!["confirmed","likely"].includes(String(p.country_validation_status || ""))) gaps.push("国家仍待确认");
  const ep = p.evidence_profile || {}, app = ep.application || {}, purchase = ep.purchase || {};
  if (state === "buyer_evidence" || !prospectHasSpecificProductEvidence(p)) {
    if (app.strength === "strong" && ["P1","P2","P3"].includes(String(purchase.level || ""))) {
      gaps.push(["P2","P3"].includes(String(purchase.level || "")) ? "HQ-03 采购信号待原始贸易证据核验；具体牌号未确认" : "应用适配推断已形成；缺真实采购/进口证据");
    } else {
      gaps.push("缺具体牌号/类别采购证据");
    }
  }
  const cs = p.contact_summary || {};
  if (Number(cs.accepted_relevant || 0) === 0) {
    gaps.push(Number(cs.accepted_gateway || 0) > 0 ? "无采购/技术联系人，仅有转介入口" : "缺采购/技术联系人");
  }
  if (String(p.buyer_fit || "") === "supplier_peer") gaps.push("同行风险");
  return gaps.length ? gaps.join("；") : "当前主要证据链已齐";
}

function prospectWhyKeep(p) {
  const icp = p.buyer_icp_signal || {};
  if (icp.retained && icp.reason) return icp.reason;
  const s = p.source_summary || {};
  if (s.source_context_text) return s.source_context_text;
  return p.buyer_fit_reason || p.review_priority_reason || "等待进一步证据";
}

function focusProspectTarget(id, opts = {}) {
  if (!id) return false;
  const body = $("#prospectsBody");
  const target = body && body.querySelector(`[data-prospect-card="${CSS.escape(String(id))}"]`);
  if (!target) { toast(`潜客 ${id} 暂不可用，请返回潜客列表核对`, "bad"); return false; }
  if (opts.history !== false && !routeRestoring) updateRoute("prospects", { prospect: id });
  $$("[data-prospect-card].prospect-targeted",body).forEach(x=>x.classList.remove("prospect-targeted"));
  target.classList.add("prospect-targeted");
  target.tabIndex=-1;
  // The card can be taller than the visible pane. Centering the entire card
  // scrolls to its middle, hiding its title and the '加入 CRM' action.
  // Scroll to the short heading, within the actual .wide-pane scroll container.
  const heading=target.querySelector(".prospect-business-title")||target;
  heading.scrollIntoView({ behavior: opts.instant ? "auto" : "smooth", block: "start", inline: "nearest" });
  target.focus({preventScroll:true});
  return true;
}

async function openProspectForCategoryReview(id) {
  if(!id)return;
  for(const selector of ["#prospectWorkView","#prospectRunScope","#prospectBuyerFitFilter","#prospectSourceFilter"]){
    const select=$(selector);
    if(select) select.value="all";
  }
  const q=$("#prospectQ");
  if(q)q.value="";
  // setView normally starts an unawaited render. Suppress it so a stale
  // response cannot overwrite the exact target after we have scrolled.
  setView("prospects",{renderProspects:false});
  await renderProspects({focusId:id});
  await new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
  if(currentView==="prospects")focusProspectTarget(id,{instant:true});
}

// A single read-model request exposes the production category-review queue.
// It is not an approval: POST /promote-category rechecks the locked evidence,
// identity, buyer, country, official contact and duplicate rules on every click.
let categoryReviewReadyCache={expires:0, ids:new Set(), pending:null};
function invalidateCategoryReviewReadyCache(){
  categoryReviewReadyCache.expires=0;
}
async function loadCategoryReviewReadyIds(){
  if(Date.now()<categoryReviewReadyCache.expires)return categoryReviewReadyCache.ids;
  if(categoryReviewReadyCache.pending)return categoryReviewReadyCache.pending;
  categoryReviewReadyCache.pending=api("/api/daily-acquisition/report-snapshots?kind=qualification")
    .then(data=>{
      const report=data?.reports?.qualification;
      const ids=report?.status==="ready"?report.data?.ids||[]:[];
      categoryReviewReadyCache.ids=new Set(ids.map(x=>String(x||"")).filter(Boolean));
      categoryReviewReadyCache.expires=Date.now()+30000;
      return categoryReviewReadyCache.ids;
    }).catch(()=>{
      // Fail closed; the normal "类别资格预检" operation remains available.
      categoryReviewReadyCache.ids=new Set();
      categoryReviewReadyCache.expires=Date.now()+5000;
      return categoryReviewReadyCache.ids;
    }).finally(()=>{categoryReviewReadyCache.pending=null;});
  return categoryReviewReadyCache.pending;
}

// Promotion receipt is independent of the workbench rendering lifecycle.
const prospectPromotionReceipts=new Map();
function prospectPromotionKey(actor,id){return JSON.stringify([actor,id]);}
function prospectPromotionState(id,actor=currentSignedActorId){
  const key=prospectPromotionKey(actor,id), state=prospectPromotionReceipts.get(key);
  if(state?.phase==="success" && Date.now()-state.at>120000){
    prospectPromotionReceipts.delete(key);return null;
  }
  return state;
}
function applyProspectPromotionReceipt(id,actor){
  if(actor!==currentSignedActorId || currentView!=="prospects")return;
  const state=prospectPromotionState(id,actor);
  if(!state)return;
  const cards=$$("[data-prospect-card]",$("#prospectsBody")).filter(c=>c.dataset.prospectCard===id);
  for(const card of cards){
    if(state.phase==="pending"){
      card.querySelectorAll(".prospect-category-promote,.prospect-category-human-review,.prospect-promote").forEach(b=>{
        if(!b.dataset.promotionOldLabel)b.dataset.promotionOldLabel=b.textContent;
        b.disabled=true;b.textContent="正在加入 CRM…";
      });
      continue;
    }
    const zone=card.querySelector(".prospect-action-zone");
    if(!zone)continue;
    if(state.phase==="success"){
      card.classList.remove(...Array.from(card.classList).filter(x=>x.startsWith("state-")));
      card.classList.add("state-processed");
      const badge=card.querySelector(".prospect-state");
      if(badge){badge.className="pill prospect-state processed";badge.textContent="已加入 CRM";}
      const next=card.querySelector(".prospect-decision-cell:nth-child(4) .value");
      if(next)next.textContent="已加入正式 CRM，后续请到客户页面继续。";
      zone.innerHTML='<div class="prospect-action-main"><span class="prospect-action-label">入库结果</span>'+
        '<span class="pill ok">已加入 CRM · '+esc(state.customerId)+'</span>'+
        '<button class="primary" data-promotion-open>打开 CRM 客户</button>'+
        '<span class="faint">入库已成功；未发送邮件。</span></div>';
      zone.querySelector("[data-promotion-open]").onclick=()=>openCustomerFromAnywhere(state.customerId).catch(e=>toast("打开客户失败："+e.message,"bad"));
    }else if(state.phase==="unknown"){
      zone.innerHTML='<div class="prospect-action-main"><span class="prospect-action-label">入库结果待核实</span>'+
        '<span class="faint">请求结果未确认，可能已经入库。请先核对，不要重复提交。</span>'+
        '<button class="primary" data-promotion-check>核对入库结果</button></div>';
      zone.querySelector("[data-promotion-check]").onclick=()=>void checkProspectPromotionReceipt(id,actor);
    }
  }
}
async function checkProspectPromotionReceipt(id,actor){
  if(actor!==currentSignedActorId)return;
  const key=prospectPromotionKey(actor,id), state=prospectPromotionReceipts.get(key);
  if(state?.phase!=="unknown" || state.checking)return;
  state.checking=true;
  try{
    const read=await readTodayModule("/api/prospects?compact=1&limit=1&ids="+encodeURIComponent(id),api,undefined,8000);
    if(read.error)throw read.error;
    if(actor!==currentSignedActorId)return;
    const row=(read.value?.items||[]).find(x=>String(x.id)===id);
    if(row?.discovery_status==="promoted_to_crm" && row.crm_customer_id){
      prospectPromotionReceipts.set(key,{phase:"success",customerId:row.crm_customer_id,at:Date.now()});
      invalidateCategoryReviewReadyCache();
      applyProspectPromotionReceipt(id,actor);
      toast("已核实入库："+row.crm_customer_id,"ok");
    }else if(row?.discovery_status==="promoted_to_crm"){
      toast("潜客已入库，请刷新列表确认客户归属。","ok");
    }else{
      toast("暂未读取到入库成功记录，请稍后核对或刷新页面。","bad");
    }
  }catch(e){if(actor===currentSignedActorId)toast("暂无法核实入库结果："+e.message,"bad");}
  finally{state.checking=false;}
}
async function submitProspectPromotion(b,id,path,payload){
  const actor=currentSignedActorId,key=prospectPromotionKey(actor,id);
  if(!actor||prospectPromotionState(id,actor))return;
  const old=b.textContent;
  prospectPromotionReceipts.set(key,{phase:"pending"});
  b.dataset.promotionOldLabel=old;
  b.disabled=true;b.textContent="正在加入 CRM…";
  const controller=new AbortController();
  const timer=setTimeout(()=>controller.abort(),30000);
  try{
    const result=await api(path,{method:"POST",headers:{"Content-Type":"application/json"},
      body:JSON.stringify(payload||{}),signal:controller.signal});
    if(!result?.customer_id)throw new Error("未返回客户编号");
    prospectPromotionReceipts.set(key,{phase:"success",customerId:result.customer_id,at:Date.now()});
    invalidateCategoryReviewReadyCache();
    if(actor!==currentSignedActorId)return;
    applyProspectPromotionReceipt(id,actor);
    toast((result.created?"已加入 CRM：":"客户已在 CRM：")+result.customer_id+"（未发送邮件）","ok");
    // Never await a whole prospect render or unrelated statistics after commit.
    void loadStats().catch(()=>{});
  }catch(e){
    if(!e.status||e.status>=500||e.status===408){
      prospectPromotionReceipts.set(key,{phase:"unknown"});
      if(actor===currentSignedActorId){
        applyProspectPromotionReceipt(id,actor);
        toast("入库结果待核实："+e.message,"bad");
        void checkProspectPromotionReceipt(id,actor);
      }
    }else{
      prospectPromotionReceipts.delete(key);
      if(actor===currentSignedActorId){
        b.disabled=false;b.textContent=old;delete b.dataset.promotionOldLabel;
        for(const card of $$("[data-prospect-card]",$("#prospectsBody")).filter(c=>c.dataset.prospectCard===id)){
          card.querySelectorAll("[data-promotion-old-label]").forEach(x=>{
            x.disabled=false;x.textContent=x.dataset.promotionOldLabel;delete x.dataset.promotionOldLabel;
          });
        }
        toast("入库失败："+e.message,"bad");
      }
    }
  }finally{clearTimeout(timer);}
}
let prospectRenderSerial=0;
// Explicit, separate diagnostics action. Today never invokes these reports.
let prospectDiagnosticsBusy=false;
async function renderProspectAcquisitionDiagnostics() {
  const body=$("#prospectDiagnosticsBody"),button=$("#btnProspectDiagnostics");
  if(!body||!button||prospectDiagnosticsBusy||currentView!=="prospects")return;
  prospectDiagnosticsBusy=true;
  const actor=currentSignedActorId;
  button.disabled=true;
  body.textContent="正在读取获客诊断与商业资格复核…";
  try {
    const entries=[
      ["status","获客状态"],["supply-slo","供应时效"],["pool-research","客户池研究"],
      ["source-effectiveness","来源效果"],["quality-conversion","质量转化"],
      ["commercial-priority","商业优先级"],["development-readiness","开发准备"],
      ["source-quality","来源质量"],["strategy-feedback","策略反馈"],
      ["search-novelty","搜索去重"],["commercial-review","商业复核"],
      ["ai-action-routing","AI 路由"],["independent-evidence","独立证据"],
      ["source-verification","来源核验"],["buyer-supply","买家供应"],
      ["candidate-conversion","候选转化"],["held-independent-watch","暂停观察"],
    ];
    const [snapshot, roPending]=await Promise.all([
      api("/api/daily-acquisition/report-snapshots"),
      api("/api/daily-acquisition/research-only/pending-review").catch(e=>({items:[],count:0,error:e.message||String(e)})),
    ]);
    if(currentView!=="prospects"||currentSignedActorId!==actor)return;
    const reports=snapshot.reports||{};
    const [da,supplySlo,poolResearch,sourceAudit,qualityConversion,commercialPriority,readiness,qg04Quality,qg05Feedback,qg06Novelty,qg07Review,qg08Routing,qg09Evidence,qg10Checks,qg11Supply,qg12Conversion,qg13Held]=entries.map(([key])=>reports[key]?.data);
    const cohort=reports.cohort;
    const metadata=[...entries,["cohort","D7 / D30 / D60 历史转化"],["qualification","产品及资格"],["outcomes","Worker 成果"],["conversion-summary","转化总览"],["autonomy-audit","自主获客质量审计"]].filter(([key])=>reports[key]);
    body.innerHTML=`<div class="faint">后台自动计算 · 本按钮仅重新读取已保存的结果，不触发计算。<br>
      ${metadata.map(([key,label])=>{const r=reports[key];return esc(label)+"："+esc(r.status==="missing"?"尚未计算":r.updated_at||"未知时间")+(r.status==="stale"?"（旧结果）":"")+(r.last_error?" · 上次计算失败":"");}).join("<br>")}
    </div>`+`
    <details class="today-automation" id="prospectAcquisitionEngineDiagnostics" open>
      <summary><span><b>获客引擎诊断与商业资格复核</b></span><span class="faint">搜索策略、证据来源、Provider 用量与历史研究 · 仅需要时展开</span></summary>
      <div class="today-automation-body">
      ${reports["conversion-summary"]?.data?`<section class="today-pool-card"><h3>潜客转化总览</h3><div class="faint">公司级开发结果 · 更新 ${esc(reports["conversion-summary"].updated_at||"")}</div>
      <div class="today-pool-metrics">${[["晋升","promoted_customers"],["待审批","promoted_customer_waiting_approval"],["已发出","promoted_customer_sent"],["真实回复","promoted_customer_with_real_reply"],["退信待核查","promoted_customer_bounce_pending"]].map(([label,k])=>`<div><b>${esc(reports["conversion-summary"].data.discovery_outreach?.[k]??"—")}</b><span>${label}</span></div>`).join("")}</div></section>`:""}
      ${reports["autonomy-audit"]?.data?`<section class="today-pool-card"><h3>自主获客质量 · 24小时</h3><div class="faint">更新 ${esc(reports["autonomy-audit"].updated_at||"")}</div>
      <div class="today-pool-metrics">${[["后台周期",reports["autonomy-audit"].data.orchestration?.background_cycles],["候选发现",reports["autonomy-audit"].data.crm_sourced_24h?.crm_controller_discovered_candidates],["身份／买家／国家通过",reports["autonomy-audit"].data.crm_sourced_24h?.identity_buyer_country_verified],["官网联系人核验",reports["autonomy-audit"].data.crm_sourced_24h?.official_domain_verified_contact],["Provider 调用",reports["autonomy-audit"].data.provider?.total_audited_calls_24h]].map(([label,v])=>`<div><b>${esc(v??"—")}</b><span>${label}</span></div>`).join("")}</div></section>`:""}
      ${cohort?.data?`<section class="today-pool-card"><h3>D7 / D30 / D60 历史转化审计</h3>
        <div class="faint">仅成熟样本 · 更新 ${esc(cohort.updated_at||"")} · 不包含人工发现</div>
        <div class="today-pool-metrics">${Object.entries(cohort.data.windows||{}).map(([name,w])=>`<div><b>${esc(name)}</b><span>成熟样本 ${esc(w.mature_candidates)} · 晋升 ${esc(w.metrics?.promoted?.numerator??"—")} · 草稿 ${esc(w.metrics?.drafted?.numerator??"—")} · 发出 ${esc(w.metrics?.sent?.numerator??"—")} · 回复 ${esc(w.metrics?.replied?.numerator??"—")}</span></div>`).join("")}</div></section>`:""}

    ${poolResearch ? `<section class="today-pool-card" aria-label="澜晶客户池AI自动研究">
      <div class="today-pool-title"><div><b>客户池 AI 自动研究</b> <span class="pill ok">独立后台队列</span>
        <p>按历史采购证据优先研究官网及联系人；不占人工待办，不自动发信。</p></div>
        <span class="faint">每天最多 ${Number(poolResearch.daily_limit || 0)} 家 · 每轮 ${Number(poolResearch.batch_limit || 0)} 家</span></div>
      <div class="today-pool-metrics">
        <div><b>${Number(poolResearch.researched_today || 0)}</b><span>今日完成研究</span></div>
        <div><b>${Number(poolResearch.researched_total || 0)}</b><span>累计完成</span></div>
        <div><b>${Number(poolResearch.planned_open || 0)}</b><span>AI 待研究队列</span></div>
        <div><b>${Number(poolResearch.research_due_now || 0)}</b><span>当前可执行</span></div>
      </div><div class="faint">研究不等于客户合格。新公司联系权、邮箱验证和发送审批仍需独立通过。</div>
    </section>` : ""}

    ${reports["supply-slo"]?supplySloCardHtml(supplySlo):""}

    ${reports.status?dailyAcquisitionCardHtml(da):""}
    ${qg13Held ? `<details class="today-pool-card">
      <summary><b>QG-13 暂停潜客独立补证</b> ·
        搜寻 ${Number(qg13Held.total_runs||0)} 轮 ·
        新待核实来源 ${Number(qg13Held.new_unverified_leads||0)} 条
      </summary>
      <div class="faint">针对已暂停但行业关联明确的潜客，按证据缺口自动检索企业登记、行业协会、展会和公开贸易线索。搜索结果仍为“待核实”，不能证明采购或解除暂停。</div>
      <div class="today-pool-metrics">
        ${[
          ["今日检索企业",qg13Held.today_searches],
          ["每日额度",qg13Held.daily_limit],
          ["新增未核实线索",qg13Held.new_unverified_leads],
          ["核实的独立企业登记",qg13Held.independent_registrations_verified],
          ["核实的具体交易记录",qg13Held.new_confirmed_trade_records],
          ["自动解除暂停",qg13Held.automatic_hold_releases],
        ].map(([label,v])=>`<div><b>${Number(v||0)}</b><span>${esc(label)}</span></div>`).join("")}
      </div>
      ${(qg13Held.targets||[]).map(x=>`
        <div class="faint"><b>${esc(x.name)}</b> · ${esc(x.status)}
          · 官网研究 ${Number(x.research_attempts||0)}/2
          · ${esc(({
            legal_identity_country:"需要独立确认企业主体及所在国家",
            official_contact_source:"需要独立核实联系渠道",
            buyer_application_or_trade:"需要独立采购或应用证据"
          })[x.independent_gap]||"进一步补证")}
          <div>累计新线索 ${Number(x.new_unverified_hints||0)} 条 · 复核日期 ${esc(x.next_review||"未指定")}
          · ${esc(x.recovery?.state||"保持原有安全门槛")}</div>
        </div>`).join("")}
      ${(qg13Held.recent_runs||[]).slice(0,5).map(x=>`
        <div class="faint">${esc(x.name)} · ${esc(x.status)}
           · 本轮搜索 ${Number(x.query_count||0)} 条
           · 新待核实线索 ${Number(x.new_unverified_hints||0)} 条</div>`).join("")}
      ${(qg13Held.recent_unverified_sources||[]).slice(0,8).map(x=>`
        <div class="faint"><b>${esc(x.company_name)}</b> ·
          <a href="${esc(x.source_url)}" target="_blank" rel="noopener">
            ${esc(x.source_title||x.source_url)}</a>
          <div>${esc(x.raw_text||"")}</div>
          <span>${x.source_class==="company_self_published_officiality_unproven"?
            "第三方托管的自发布资料，独立性未证实":"搜索摘要，来源内容未核实"}</span>
        </div>`).join("")}
      <div class="faint">每轮最多2家、每日最多2家、每家14天冷却；不新增AI调用、不消耗官网研究次数、不自动晋升或发送邮件。</div>
    </details>` : ""}
    ${qg12Conversion ? `<details class="today-pool-card">
      <summary><b>QG-12 新潜客自动补证与资格转化</b> ·
        ${Number(qg12Conversion.cohort_count||0)} 家近期候选 ·
        ${Number(qg12Conversion.accepted_official_channels||0)} 家具备已核验官网渠道
      </summary>
      <div class="faint">基于官网已保存的原始页面，自动核对已有邮箱是否真实出现在企业官网。公司同域且明确属于业务/采购部门的公共别名，可标为已核验官方转介渠道；并不证明邮箱可送达、采购了某个型号或允许自动发送。</div>
      <div class="today-pool-metrics">
        ${[
          ["近期新增候选",qg12Conversion.cohort_count],
          ["正常活跃候选",qg12Conversion.cohort_active],
          ["暂停研究候选",qg12Conversion.cohort_held],
          ["已核验官方渠道",qg12Conversion.accepted_official_channels],
          ["自动核实业务转介",qg12Conversion.auto_accepted_gateways],
          ["免费邮箱需人工确认",qg12Conversion.external_mailbox_manual_review],
          ["类别复核条件满足",qg12Conversion.candidate_category_review_ready],
          ["具体牌号官网证明",qg12Conversion.actual_sku_verified],
        ].map(([label,v])=>`<div><b>${Number(v||0)}</b><span>${esc(label)}</span></div>`).join("")}
      </div>
      ${(qg12Conversion.items||[]).slice(0,10).map(x=>`
        <div class="faint"><b>${esc(x.company_name)}</b>
          · ${esc(x.country_state||"国家未核验")}
          · 官网研究 ${Number(x.research_attempts||0)}/2
          · ${x.has_accepted_official_contact?"已核验官网渠道":"未取得足够安全联系渠道"}
          <div>${esc(x.next_action||"等待独立证据")}</div>
        </div>`).join("")}
      <div class="faint">本模块不重复抓取官网、无需新增 Provider 调用，也不解除现有暂停；对外联系和正式客户晋升继续遵守原审批门槛。</div>
    </details>` : ""}
    ${qg11Supply ? `<details class="today-pool-card">
      <summary><b>QG-11 新买家稳定供给</b> ·
        近12轮新增 ${Number(qg11Supply.last_12_new_candidates||0)} 家 ·
        连续零产出 ${Number(qg11Supply.consecutive_zero_yield_runs||0)} 轮
      </summary>
      <div class="faint">从真实获客转化率而不是搜索次数判断质量。连续多轮零新增时，保持国家、产品和查询上限不变，自动改用当地语言查询母粒厂、配混企业与塑料助剂分销商；后续仍须验证官网、买家资格和联系渠道。</div>
      <div class="today-pool-metrics">
        ${[
          ["近12轮结果",qg11Supply.last_12_results],
          ["近12轮新企业",qg11Supply.last_12_new_candidates],
          ["QG-11 实际试验",qg11Supply.qg11_probes_executed],
          ["试验整轮新增",qg11Supply.qg11_trial_whole_run_new],
          ["已匹配老潜客事件",qg11Supply.existing_prospect_match_events],
          ["重复域名事件",qg11Supply.duplicate_domain_events],
          ["第三方网页可核对",qg11Supply.independent_source_verification?.company_profile_matched],
          ["已验证采购记录",qg11Supply.independent_source_verification?.confirmed_purchase],
        ].map(([label,v])=>`<div><b>${Number(v||0)}</b><span>${esc(label)}</span></div>`).join("")}
      </div>
      <div class="faint">当前搜索策略：
        ${qg11Supply.retrieval_stagnant?"低新增触发本地化下游买家探索":"正常观察现有搜索质量"} ·
        最多替换 1 条搜索词，不额外增加 Provider 调用或重复抓取。
      </div>
      ${(qg11Supply.recent_qg11_trials||[]).slice(0,4).map(x=>`
        <div class="faint">${esc(x.id)} · ${x.probe_executed?"已执行":"未执行"}
          · 整轮搜索结果 ${Number(x.whole_run_results||0)} 条
          · 整轮新企业 ${Number(x.whole_run_new_candidates||0)} 家
          <div>查询：${esc(x.query||"无")}</div>
        </div>`).join("")}
      <div class="faint">试验轮次的新客户数包含该轮其他查询结果，不能直接归功于本地化查询。</div>
      <div class="faint">第三方网页入口的可访问性已纳入反馈，但贸易平台公司页不等于实际采购事实。现有 QG-04～QG-10 限流、证据等级、客户晋升和发信审批全部保留。</div>
    </details>` : ""}
    ${qg10Checks ? `<details class="today-pool-card">
      <summary><b>QG-10 第三方来源自动核验</b> ·
        已检查 ${Number(qg10Checks.total_checked||0)} 条 ·
        网页主体符合 ${Number(qg10Checks.company_pages_matched||0)} 条
      </summary>
      <div class="faint">QG-09 提供搜索摘要，QG-10 限量检查第三方原始网页。只有网页上确实出现对应企业名称才记为网页主体符合；贸易平台公司介绍不能证明存在具体采购或海关报关单。</div>
      <div class="today-pool-metrics">
        ${[
          ["今日网页核验",qg10Checks.today_checks],
          ["原始网页主体符合",qg10Checks.company_pages_matched],
          ["贸易门户企业页面",qg10Checks.trade_portal_pages_matched],
          ["证实具体采购记录",qg10Checks.confirmed_customs_shipments],
          ["打不开或不匹配",qg10Checks.unverified_or_inaccessible],
          ["待核验",qg10Checks.eligible_now],
        ].map(([label,v])=>`<div><b>${Number(v||0)}</b><span>${esc(label)}</span></div>`).join("")}
      </div>
      ${(qg10Checks.recent||[]).slice(0,6).map(x=>`
        <div class="faint">
          <a href="${esc(x.url)}" target="_blank" rel="noopener">${esc(x.source_title||x.url)}</a>
          · ${esc(({
            company_page_matched:"网页主体已核对，但未证实采购",
            blocked_url:"来源不在安全白名单",
            fetch_failed:"页面获取失败",
            company_mismatch:"网页企业主体未核实",
            unavailable_page:"源网页打不开/需要登录",
            insufficient_page_text:"网页原文不足",
            access_challenge:"源站反爬或要求真人验证"
          })[x.status]||x.status)}
          ${x.excerpt?`<div>原文：${esc(x.excerpt)}</div>`:""}
        </div>`).join("")}
      <div class="faint">每日最多 ${Number(qg10Checks.daily_cap||6)} 次原始网页访问，独立于 AI Provider，不增加 AI Token 调用；不自动新增联系人、客户或发送邮件。</div>
    </details>` : ""}
    ${qg09Evidence ? `<details class="today-pool-card">
      <summary><b>QG-09 动态搜索预算与 Provider 使用监控</b> ·
        ${Number(qg09Evidence.metrics?.new_unverified_hints||0)} 条新线索 ·
        今日搜索 ${Number(qg09Evidence.metrics?.today_attempts||0)} /
        ${Number(qg09Evidence.daily_cap||0)} 家</summary>
      <div class="faint">北京时间计日：工作日基线 8 家、周末 12 家，每轮最多 2 家、每家最多 3 次搜索，7 天内不重复。低效来源或连续失败自动限流；这些是配额上限，不代表会虚构候选凑满额度。</div>
      <div class="today-pool-metrics">
        ${[
          ["今天额度剩余",qg09Evidence.budget?.daily_remaining],
          ["累计搜索企业",qg09Evidence.metrics?.total_attempts],
          ["新增第三方线索",qg09Evidence.metrics?.new_unverified_hints],
          ["符合条件待搜索",qg09Evidence.eligible_now],
          ["来源不可用",qg09Evidence.metrics?.source_unavailable],
          ["今日预留搜索查询",qg09Evidence.budget?.query_slots_reserved_today],
        ].map(([label,v])=>`<div><b>${Number(v||0)}</b><span>${esc(label)}</span></div>`).join("")}
      </div>
      <div class="faint">当前搜索策略：${esc(({
        initial_controlled_expansion:"正常受控加量",
        repeated_zero_new_hints:"持续零新增：自动降为每日最多4家",
        third_party_source_error_circuit:"来源连续失败：暂时熔断",
        source_error_recovery_probe:"熔断冷却结束：只执行1家恢复探测"
      })[qg09Evidence.budget?.circuit_reason]||"额度保护")}</div>
      <div class="faint"><b>AI Provider 独立预算：</b>
        今日已审计 ${Number(qg09Evidence.provider_usage?.today_calls||0)} 次，
        成功 ${Number(qg09Evidence.provider_usage?.today_completed||0)} 次，
        失败 ${Number(qg09Evidence.provider_usage?.today_failed||0)} 次 ·
        最近7天 ${Number(qg09Evidence.provider_usage?.last_7d_calls||0)} 次 ·
        模型 ${esc(qg09Evidence.provider_usage?.latest_model||"暂无记录")} ·
        平均响应 ${qg09Evidence.provider_usage?.avg_duration_seconds==null?"未知":Number(qg09Evidence.provider_usage.avg_duration_seconds)+" 秒"}
      </div>
      <div class="faint">可选后台 AI 商业分类：
        ${qg09Evidence.provider_usage?.background_classification_allowed?
           "可运行":"因 Provider 审计/额度或失败率，已暂缓"} ·
        ${esc(({
            within_background_budget:"审计正常",
            audit_unavailable:"调用审计不可用",
            background_global_soft_limit:"CRM 今日调用已达后台分类软阈值",
            recent_provider_failures:"Provider 近期失败较多"
          })[qg09Evidence.provider_usage?.background_gate_reason]||"等待监控")}
        （不停止真实客户回复、报价审批等其他 Provider 业务）
      </div>
      <div class="faint">Provider 审计只覆盖 CRM 已记录的调用，<b>当前不包含真实 token 和计费金额</b>。无法据此计算准确费用；不能以“0元”冒充未知成本。</div>
      ${(qg09Evidence.new_leads||[]).slice(0,8).map(x=>`
        <div class="faint"><b>${esc(x.company_name)}</b> ·
          <a href="${esc(x.source_url)}" target="_blank" rel="noopener">
            ${esc(x.source_title||x.source_url)}
          </a>
          <div>${esc(x.raw_text||"")}</div>
          <span>第三方搜索摘要 · 未验证</span>
        </div>`).join("")}
      <div class="faint">线索仍标记为未核实；每企业至少间隔 ${Number(qg09Evidence.candidate_recheck_days||7)} 天，30 天最多 2 次。不自动创建联系人、改变客户资格或发信。</div>
    </details>` : ""}
    ${qg08Routing ? `<details class="today-pool-card">
      <summary><b>QG-08 AI 判断后的自动研究</b> ·
        ${qg08Routing.real_research_assigned==null?"真实队列数量未记录":Number(qg08Routing.real_research_assigned)+" 家已进入真实 Agent 研究队列"} ·
        ${Number(qg08Routing.grounded_actions||0)} 条有效 AI 建议</summary>
      <div class="faint">高置信度建议直接用于安排额外官网证据/联系渠道研究；只有通过原有研究次数及冷却限制的任务才进入 Agent。低置信度保留人工例外处理。AI 判断不能授权晋升正式客户或发信。</div>
      <div class="today-pool-metrics">
        ${[
          ["已分配真实研究任务",qg08Routing.real_research_assigned],
          ["实际已执行研究",qg08Routing.research_executions],
          ["AI 有效建议",qg08Routing.grounded_actions],
          ["需人工核对",qg08Routing.human_required],
          ["临时降频",qg08Routing.cooldown],
        ].map(([label,val])=>`<div><b>${val==null?"—":esc(val)}</b><span>${esc(label)}</span></div>`).join("")}
      </div>
      ${(qg08Routing.real_agent_research_queue||[]).slice(0,7).map(x=>`
        <div class="faint"><b>${esc(x.company_name)}</b> · 已分配到 ${esc(x.state)} ·
        ${esc(x.next_action||"由原有 Agent 执行官网补证")}</div>`).join("")}
      ${(qg08Routing.research_events||[]).slice(0,5).map(x=>`
        <div class="faint"><b>${esc(x.company_name||x.candidate_id)}</b> ·
          ${esc(x.status)} · 研究日志 ${esc(x.agent_run_id)}
          ${esc(x.finished_at||"")} · 未自动发信</div>`).join("")}
      ${(qg08Routing.items||[]).filter(x=>!x.research_ready).slice(0,6).map(x=>`
        <div class="faint">${esc(x.name)} · ${esc(x.recommended_action||"保留现有资格门槛")}</div>`).join("")}
      <div class="faint">2 次官网研究上限、暂停保护、证据核验、AQ-02C 晋升规则与邮件审批全部保持不变。</div>
    </details>` : ""}
    <details class="today-pool-card" id="researchOnlyCommercialReviewBoard" ${(roPending.items||[]).length?"open":""}>
      <summary><b>类别研究入库 · 人工商业审核放行</b> ·
        ${Number(roPending.count||0)} 家待商业审核</summary>
      <div class="faint">经官网类别证据进入研究型入库（research_only）的客户，完成采购背调与官网证据核验后进入此队列；人工确认后仅转换为待审批首轮开发任务（不自动审批、不自动发送、不宣称已采购具体 SKU）。</div>
      ${roPending.error?`<div class="alert warn">当前会话无法读取待商业审核队列：${esc(roPending.error)}</div>`:""}
      ${(roPending.items||[]).map(x=>`
        <div class="card" data-ro-card="${esc(x.customer_id)}" style="margin:8px 0">
          <div><b>${esc(x.customer_name||x.customer_id)}</b> · ${esc(x.country||"国家待核实")} · ${esc(x.domain||"")}
            <span class="pill ok">${esc(x.procurement_state||"ready")}</span>
            ${x.candidate_id?`<span class="faint">来源 ${esc(x.candidate_id)}</span>`:""}
          </div>
          <div class="faint"><b>采购背调结果：</b>
            ${x.selected_contact?`${esc(x.selected_contact.email||"无邮箱")}（${esc(x.contact_purpose||x.selected_contact.role||"已核验通道")} · 校验：${esc(x.selected_contact.verify_result||"待核验")}）`:"暂无已选联系人"}
          </div>
          <div class="faint"><b>产品/类别适配证据：</b>${esc(x.evidence_reason||"")}
            ${(x.evidence_refs||[]).slice(0,3).map(ref=>`
              <div>依据：${esc(ref.category||ref.product_code||"官网证据")} · <a href="${esc(ref.source_url)}" target="_blank" rel="noopener">${esc(ref.source_url)}</a></div>`).join("")}
          </div>
          <textarea rows="2" data-ro-note placeholder="填写商业审核意见（至少4字，说明适配理由与开发策略）"></textarea>
          <div class="row-flex">
            <button class="mini primary" data-ro-release="${esc(x.customer_id)}">确认商业放行（生成待审批开发信）</button>
            <span class="faint">仅放行进入待审批草稿流程，不会自动审批或发送。</span>
          </div>
        </div>`).join("")||'<div class="faint">当前没有已完成采购背调、等待商业审核放行的类别入库客户。</div>'}
    </details>
    ${qg07Review ? `<details class="today-pool-card" id="qg07ReviewBoard">
      <summary><b>QG-07 AI 自动商业资格评估</b> ·
        ${Number(qg07Review.candidate_count||0)} 家待分类 ·
        ${Number(qg07Review.ai_summary?.classified||0)} 家已自动判断 ·
        ${Number(qg07Review.ai_summary?.needs_human||0)} 家需人工处理</summary>
      <div class="faint">AI Provider + 已接入的 JEV 技能路由依据官网原文自动判断；每日最多 ${Number(qg07Review.ai_summary?.daily_provider_cap||5)} 次 Provider 调用，每轮最多 1 家。你只需要处理证据不足、矛盾或重大商业授权。AI 判断不代表客户已采购特定产品，也不会自行入库和发信。</div>
      <div class="today-pool-metrics">
        ${[
          ["已自动判断",qg07Review.ai_summary?.classified],
          ["证据不足待复核",qg07Review.ai_summary?.needs_human],
          ["当日调用 / 配额",`${Number(qg07Review.ai_summary?.today_provider_attempts||0)} / ${Number(qg07Review.ai_summary?.daily_provider_cap||5)}`],
          ["错误冷却",qg07Review.ai_summary?.errors],
        ].map(([label,n])=>`<div><b>${esc(String(n??0))}</b><span>${esc(label)}</span></div>`).join("")}
      </div>
      ${(qg07Review.candidates||[]).slice(0,8).map(x=>`
        <div class="card" data-qg07-card="${esc(x.candidate_id)}" data-qg07-hash="${esc(x.review_hash)}" style="margin:8px 0">
          <div><b>${esc(x.company_name)}</b> · ${esc(x.country||"国家待核实")}
            <span class="pill ${x.category_review_ready?'ok':'warn'}">
              ${x.category_review_ready?'可以人工评价':'待补关键资料'}
            </span>
          </div>
          <div class="faint">已核验的官方邮箱：${x.accepted_official_emails.length?
            x.accepted_official_emails.map(esc).join("、"):"无"} ·
            官网页面 ${Number(x.official_page_count||0)} 条 ·
            类别线索 ${Number(x.application_clues_count||0)} 条 ·
            研究 ${Number(x.research_attempts||0)} / 2 次</div>
          ${x.blockers.length?`<div class="faint">当前缺口：${x.blockers.map(esc).join("；")}</div>`:""}
          <div class="faint">官方证据：
             ${(x.official_page_urls||[]).slice(0,2).map(u=>`<a href="${esc(u)}" target="_blank" rel="noopener">${esc(u)}</a>`).join("；") || "尚未找到"}
          </div>
          ${x.ai_review ? `<div class="faint"><b>AI 结论：</b>
            ${esc(({
              category_worth_researching:"值得继续开展类别业务研究",
              needs_official_contact:"需继续寻找/核对官方联系人",
              needs_application_proof:"应用证据不足，待复核",
              not_priority_now:"建议暂缓投入"
            })[x.ai_review.decision]||x.ai_review.status)}
            · ${x.ai_review.confidence!=null?"置信度 "+Math.round(Number(x.ai_review.confidence)*100)+"% · ":""}
            ${esc(x.ai_review.reason||x.ai_review.provider_error||"正在执行官网证据复核")}
            ${(x.ai_review.evidence_refs||[]).slice(0,3).map(ref=>`
              <div>依据：<a href="${esc(ref.source_url)}" target="_blank" rel="noopener">${esc(ref.excerpt)}</a></div>`).join("")}
          </div>`:`<div class="faint">AI 自动分析待执行；不需要人工启动。</div>`}
          ${x.latest_review_current?`<div class="faint">当前人工记录：
            ${esc(({category_worth_researching:"值得继续商业研究",needs_official_contact:"补官方联系人",needs_application_proof:"补下游应用证据",not_priority_now:"暂不优先开发"})[x.latest_review.decision]||"已记录")}
            · ${esc(x.latest_review.created_at)}</div>`:""}
          <div class="row-flex">
            <button class="mini ghost" data-qg07-open="${esc(x.candidate_id)}">查看完整潜客</button>
          </div>
          <details><summary class="faint">人工纠正 AI 结论或补充证据（可选）</summary>
          <div class="row-flex">
            <select data-qg07-decision>
              ${(x.allowed_decisions||[]).map(v=>`<option value="${esc(v)}">${esc(({
                category_worth_researching:"值得继续研究类别业务（不入库）",
                needs_official_contact:"补官方联系人/核验域名",
                needs_application_proof:"补真实下游应用证据",
                not_priority_now:"暂不作为优先开发目标"
              })[v]||v)}</option>`).join("")}
            </select>
          </div>
          <textarea rows="2" data-qg07-note placeholder="填写人工判断依据、仍需确认的问题及下一步（12–800字）"></textarea>
          <div class="row-flex"><button class="mini ghost" data-qg07-save="${esc(x.candidate_id)}">记录人工商业判断</button>
          <span class="faint">仅记录，不更改候选状态、不入库、不创建邮件。</span></div>
          </details>
        </div>`).join("")||'<div class="faint">目前没有活跃候选等待商业复核。</div>'}
      <div class="faint">暂停或研究次数耗尽的候选继续遵守原有保护；复核记录会绑定当前证据版本，资料发生变化后需要重新判断。</div>
    </details>` : ""}
    ${qg06Novelty ? `<details class="today-pool-card">
      <summary><b>QG-06 重复搜索与客户转化</b> ·
        近 ${Number(qg06Novelty.window_hours||48)} 小时重复域名事件
        ${Number(qg06Novelty.duplicate_domain_events||0)} 次 ·
        待继续研究 ${Number(qg06Novelty.candidate_states?.possible_further_research||0)} 家</summary>
      <div class="faint">只统计真正执行过的搜索词。同国家、同产品优先选择近48小时未执行关键词；已经搜索完的关键词会限流。这里的重复计数是事件数，并非重复企业的唯一数量。</div>
      <div class="today-pool-metrics">
        ${[
          ["已完成获客轮次",qg06Novelty.completed_runs],
          ["近期搜索结果",qg06Novelty.found_results],
          ["重复域名事件占比 %",qg06Novelty.duplicate_events_per_100_results],
          ["新入库潜客",qg06Novelty.new_candidates],
          ["可继续调查",qg06Novelty.candidate_states?.possible_further_research],
          ["暂停且研究次数耗尽",qg06Novelty.candidate_states?.held_exhausted],
        ].map(([label,val])=>`<div><b>${Number(val||0)}</b><span>${esc(label)}</span></div>`).join("")}
      </div>
      ${(qg06Novelty.top_research||[]).slice(0,5).map(x=>`
        <div class="faint">${esc(x.company_name)} · ${esc(x.country||"国家未核实")} ·
          已研究 ${Number(x.attempts||0)} / 2 次 ·
          建议优先核对官方应用与采购/技术联系人（需通过原有研究条件）</div>`).join("")}
      <div class="faint">历史暂停客户不自动恢复，已耗尽次数不重置；本模块不会晋升客户、批准邮件或发送邮件。</div>
    </details>` : ""}
    ${qg05Feedback ? `<details class="today-pool-card">
      <summary><b>QG-05 搜索策略效果闭环</b> ·
        新版 ${Number(qg05Feedback.qg04?.runs||0)} 轮 ·
        可比市场/产品样本 ${Number(qg05Feedback.matched_scopes||0)} 组</summary>
      <div class="faint">只对同一国家、同一产品组合做前后对照。不同国家与产品的汇总仅作背景，不是策略提升的因果证明。官网联系人反映查询时的最新状态。</div>
      <div class="today-pool-metrics">
        ${[
          ["旧策略轮数",qg05Feedback.baseline?.runs],
          ["新策略轮数",qg05Feedback.qg04?.runs],
          ["旧策略新增",qg05Feedback.baseline?.new_candidates],
          ["新策略新增",qg05Feedback.qg04?.new_candidates],
          ["新版后续有效联系人",qg05Feedback.qg04?.current_verified_contacts],
          ["满足对照样本的组合",qg05Feedback.matched_scopes],
        ].map(([label,value])=>`<div><b>${Number(value||0)}</b><span>${esc(label)}</span></div>`).join("")}
      </div>
      ${qg05Feedback.matched_scopes===0 ?
        '<div class="faint">暂无满足前后各至少 4 轮的同国家同产品样本。继续小预算验证，不提前宣称提升。</div>' : ''}
      ${(qg05Feedback.comparisons||[]).filter(x=>x.qg04?.runs).slice(0,8).map(x=>`
        <div class="faint">${esc(x.scope_key)} · 旧版 ${Number(x.baseline?.runs||0)} 轮 /
          ${Number(x.baseline?.new_candidates||0)} 家，新版 ${Number(x.qg04?.runs||0)} 轮 /
          ${Number(x.qg04?.new_candidates||0)} 家 ·
          ${x.matched_descriptive?'达到描述性样本门槛':'样本不足'} ·
          ${x.decision?.zero_value_streak?'零成果降预算':
            x.decision?.mode==='collect_matched_samples'?'交替积累样本':'受控继续探索'}
        </div>`).join("")}
      <div class="faint">同市场连续零成果触发限额；即使某方式暂时领先，仍保留探索，不改变资格、研究次数、审批和发送规则。</div>
    </details>` : ""}
    ${qg04Quality ? `<details class="today-pool-card">
      <summary><b>QG-04 来源质量与自动补量</b> ·
        ${Number(qg04Quality.sources?.length || 0)} 个国家/来源组合 ·
        ${Number((qg04Quality.sources||[]).filter(x=>x.cooldown_advisory).length)} 个限流建议</summary>
      <div class="faint">根据实际抓取、首次来源证据、官网联系人和真实客户转化评估。行业来源未获取企业时，不会把后续网页搜索成果算作行业来源的贡献。样本少于5家候选时标注为不足。</div>
      <div class="today-pool-metrics">
        ${[
          ["已完成获客轮次",qg04Quality.run_sample],
          ["来源归因新潜客",(qg04Quality.sources||[]).reduce((sum,x)=>sum+Number(x.new_candidates||0),0)],
          ["官网有效联系人",(qg04Quality.sources||[]).reduce((sum,x)=>sum+Number(x.verified_official_contacts||0),0)],
          ["正式客户转化",(qg04Quality.sources||[]).reduce((sum,x)=>sum+Number(x.human_promoted||0),0)],
        ].map(([label,value])=>`<div><b>${Number(value||0)}</b><span>${esc(label)}</span></div>`).join("")}
      </div>
      ${(qg04Quality.sources||[]).filter(x=>x.attempts).sort((a,b)=>
        Number(b.verified_official_contacts||0)-Number(a.verified_official_contacts||0))
        .slice(0,12).map(x=>`<div class="faint">
          ${esc(x.country||"未知")} · ${esc(x.source_id==='web_search'?'网页搜索':x.source_id)} ·
          执行 ${Number(x.attempts)} 次，归因新增 ${Number(x.new_candidates)} 家，
          有效联系人 ${Number(x.verified_official_contacts)} 家，
          已转客户 ${Number(x.human_promoted)} 家
          ${x.source_id!=='web_search' && x.source_id!=='unattributed' ? ' · 近'+Number(x.recent_window_runs||0)+'轮扫描 '+Number(x.recent_window_fetched||0)+' 条，新增 '+Number(x.recent_window_new_candidates||0)+' 家' : ''}
          ${x.cooldown_advisory?' · <b>建议限流</b>':''}
          ${x.fetch_not_ready?' · 来源未就绪 '+Number(x.fetch_not_ready)+' 次':''}
        </div>`).join("")}
      <div class="faint">来源仅临时降频并切换有界搜索，不永久删除。国家、产品、质量和邮件审批规则不改变。</div>
    </details>` : ""}
    ${readiness ? `<details class="today-pool-card">
      <summary><b>QG-03 潜客开发准备度</b> · 活跃 ${Number(readiness.active_count||0)} 家
        · 需人工类别核查 ${Number((readiness.stage_counts||{}).human_category_review_needed||0)} 家</summary>
      <div class="faint">企业真实应用 ≠ 已采购具体型号。只认可独立官网及已验收的同域采购/技术联系人或转介邮箱；历史暂停客户不会重新消耗已用完的研究次数。</div>
      <div class="today-pool-metrics">
        ${[
          ["可以继续深挖",readiness.stage_counts?.research_eligible],
          ["官方有效联系人",readiness.stage_counts?.has_verified_official_contact],
          ["官网明确牌号",readiness.stage_counts?.explicit_grade],
          ["人工类别审核",readiness.stage_counts?.human_category_review_needed],
          ["满足标准预检",readiness.stage_counts?.eligible_for_standard_guard_check],
          ["已研究仍暂停且次数耗尽",readiness.research_effectiveness?.held_exhausted],
        ].map(([label,n])=>`<div><b>${Number(n||0)}</b><span>${esc(label)}</span></div>`).join("")}
      </div>
      <div class="faint">研究结果基线：已研究 ${Number(readiness.research_effectiveness?.researched_candidates||0)} 家，
        官方有效邮箱覆盖 ${Number(readiness.research_effectiveness?.official_contact_rate_among_researched_pct||0)}%，
        具体牌号证据覆盖 ${Number(readiness.research_effectiveness?.specific_grade_rate_among_researched_pct||0)}%。
        此为候选快照，不代表真实采购或搜索方式因果效果。</div>
      ${(readiness.top_active||[]).slice(0,5).map(x=>`<div class="faint">
        ${esc(x.name||"未命名企业")} · ${esc(x.country||"未知国家")} ·
        ${x.official_contacts?"官网有效邮箱 "+Number(x.official_contacts):"缺官网有效邮箱"} ·
        ${x.explicit_grade_codes.length
          ? "明确牌号："+x.explicit_grade_codes.map(esc).join("、")
          : "仅应用/品类证据"} ·
        ${({
          normal_promotion_guard_review:"待标准晋升预检",
          confirm_category_development_human_only:"需要人工商业确认",
          contact_research_exhausted:"官网研究已达上限",
          find_official_contact:"继续研究联系人",
          verify_company_identity:"待核实企业主体",
          verify_buyer_role:"待核实买家属性",
          verify_country:"待确认国家",
        })[x.next_action]||esc(x.next_action)}
      </div>`).join("")}
      <div class="faint">只有标准晋升预检通过后才能走原有 CRM 流程；此处不批准发信或证明客户采购。</div>
    </details>` : ""}
    ${commercialPriority ? `<details class="today-pool-card">
      <summary><b>QG-02 高价值潜客研究方向</b>
        · ${commercialPriority.lanjing_focus_codes?.length || 0} 个澜晶报价产品
        · ${Number(commercialPriority.research_eligible_count||0)} 家可继续调查</summary>
      <div class="faint">真实澜晶询价优先，历史客户资料仅作参考。每 4 次 Discovery 至多 3 次聚焦报价产品、至少 1 次探索；自动搜索不是客户采购证明，不更改联系人核验和发送审批。</div>
      <div class="today-pool-metrics">
        ${(commercialPriority.signals || []).slice(0,6).map(x=>`
          <div><b>${esc(x.product_code)}</b><span>${x.lanjing_quotes
            ? "澜晶直接报价 " + Number(x.lanjing_quotes) + " 条"
            : "历史客户报价 " + Number(x.legacy_quotes) + " 条（低权重）"}</span></div>`).join("")}
      </div>
      <div class="faint">部分可继续调查的企业（排序仅帮助研究，不等于合格客户）：</div>
      ${(commercialPriority.top_candidates||[]).filter(x=>x.ready_for_auto_research).slice(0,5).map(x=>`
        <div class="faint">${esc(x.company_name)} · ${esc(x.country||"国家未确认")}
          · 研究参考分 ${Number(x.research_priority_score||0)}
          · ${x.official_grade_codes.length
              ? "官网明确牌号："+x.official_grade_codes.map(esc).join("、")
              : "缺明确牌号证据"}
          · ${x.eligible_official_contact ? "已核验官方联系人" : "待核验联系人"}</div>`).join("") ||
          '<div class="faint">暂无满足安全研究条件的企业。</div>'}
      <div class="faint">历史暂停客户仍需满足新证据和次数上限才能恢复，研究排序不构成开发或发信授权。</div>
    </details>` : ""}
    ${qualityConversion ? `<details class="today-pool-card">
      <summary><b>新潜客转化质量 · 最近 ${Number(qualityConversion.lookback_days||14)} 天</b>
        · ${Number(qualityConversion.candidate_count||0)} 家候选
        · ${Number((qualityConversion.stages||{}).accepted_official_contact||0)} 家有合格官方联系人</summary>
      <div class="faint">只统计自动获客入库的企业；不同证据项目独立计数，不等于已证实采购或已经可以联系。</div>
      <div class="today-pool-metrics">
        ${[
          ["买家属性符合",qualityConversion.stages?.buyer_fit],
          ["国家已核实或较可信",qualityConversion.stages?.country_likely_or_confirmed],
          ["具体产品证据",qualityConversion.stages?.specific_product_match],
          ["合格官方联系人",qualityConversion.stages?.accepted_official_contact],
          ["可首次补证研究",qualityConversion.stages?.first_research_pass_available],
          ["已进入 CRM",qualityConversion.stages?.promoted_to_crm],
        ].map(([label,value])=>`<div><b>${Number(value||0)}</b><span>${esc(label)}</span></div>`).join("")}
      </div>
      <div class="faint">首要阻碍：
        ${Object.entries(qualityConversion.primary_blockers||{}).sort((a,b)=>b[1]-a[1]).slice(0,6)
          .map(([k,v])=>esc(({
            specific_product_evidence_missing:"缺具体产品证据",
            official_relevant_contact_missing:"缺已核验联系人",
            country_not_verified:"国家未核实",
            company_identity_unconfirmed:"公司身份不明确",
            buyer_fit_unconfirmed:"买家属性未核实",
            on_hold_requires_new_evidence:"暂停待新证据",
            rejected:"已淘汰",already_promoted:"已转入CRM",
            requires_guard_review:"待资格复核"
          })[k]||k)+": "+v).join(" · ")}</div>
    </details>` : ""}
    ${sourceAudit && sourceAudit.sample_completed_runs ? `<details class="today-pool-card">
      <summary><b>自动获客方式实效 · 最近 ${Number(sourceAudit.lookback_days || 14)} 天</b> ·
        已验收 ${Number(sourceAudit.sample_completed_runs || 0)} 轮 ·
        ${(sourceAudit.sources || []).filter(x=>x.needs_alternate_source).length} 个来源建议切换</summary>
      <div class="faint">按真实搜索结果、入库潜客及已有企业匹配评估，不以查询次数计成绩；过滤计数有不同阶段重叠。</div>
      ${sourceAudit.outcomes?.quality_gap ? `<div class="alert warn">当前来源已新增 ${Number(sourceAudit.outcomes.new_candidates||0)} 家潜客，但合格候选为 0。后续要重点核验真实应用证据和采购联系人，不能把“入库”当成“可开发”。</div>` : ""}
      <div class="today-pool-metrics">
        ${(sourceAudit.sources || []).slice(0,8).map(x=>`<div>
          <b>${Number(x.new || 0)} / ${Number(x.found || 0)}</b>
          <span>${esc(x.country)} · ${esc(x.source_id==='web_search'?'网页搜索':x.source_id)}
          ${x.needs_alternate_source?' · 建议换源':''}</span>
        </div>`).join("")}
      </div>
      <div class="faint">各查询方式每研究 100 家官网的新潜客产出：
      ${(sourceAudit.query_intents || []).filter(x=>x.website_researched).slice(0,5).map(x=>
        `${esc(x.type)} ${Number(x.candidates_per_100_website_research || 0)}`).join(" · ") || "样本不足"}</div>
    </details>` : ""}

      </div>
    </details>

`;
  $$("[data-ro-release]",body).forEach(b=>b.addEventListener("click",async()=>{
    const card=b.closest("[data-ro-card]");
    const cid=b.dataset.roRelease;
    const note=card?.querySelector("[data-ro-note]")?.value.trim()||"";
    if(note.length<4){
      toast("请填写至少4字商业审核意见","bad");return;
    }
    if(!confirm("确认商业放行该类别研究入库客户？放行后仅生成待审批首轮开发信，不会自动审批或发送。"))return;
    b.disabled=true;
    try{
      const res=await post("/api/daily-acquisition/research-only/"+encodeURIComponent(cid)+"/commercial-release",{note});
      toast(res.ok?"商业审核已放行，已转入待审批首轮开发任务（未自动发送）":"放行未完成","ok");
      await renderProspectAcquisitionDiagnostics();
    }catch(e){toast("商业放行失败："+e.message,"bad");}
    finally{b.disabled=false;}
  }));
  $$("[data-qg07-open]",body).forEach(b=>b.addEventListener("click",async()=>{
    const previousText=b.textContent;
    b.disabled=true;
    b.textContent="正在打开潜客…";
    try {
      await openProspectForCategoryReview(b.dataset.qg07Open);
    } catch(e) {toast("打开潜客人工审核失败："+e.message,"bad");}
    finally {b.disabled=false;b.textContent=previousText;}
  }));
  $$("[data-qg07-save]",body).forEach(b=>b.addEventListener("click",async()=>{
    const section=b.closest("[data-qg07-card]");
    const id=b.dataset.qg07Save;
    const decision=section?.querySelector("[data-qg07-decision]")?.value;
    const note=section?.querySelector("[data-qg07-note]")?.value.trim()||"";
    if(note.length<12||note.length>800){
      toast("请填写12–800字人工意见，说明依据与下一步","bad");return;
    }
    if(!confirm("只记录对这家企业的商业判断，不入库、不生成待审批邮件、不发送。确认？"))return;
    b.disabled=true;
    try{
      const check=await api("/api/daily-acquisition/commercial-review/"+encodeURIComponent(id));
      if(check.review_hash!==section.dataset.qg07Hash||!check.allowed_decisions.includes(decision)){
        toast("官方证据已变化或当前条件不足，请刷新审核","bad");return;
      }
      const res=await post("/api/daily-acquisition/commercial-review/"+encodeURIComponent(id),{
        decision,review_hash:check.review_hash,note
      });
      toast(res.created?"人工商业判断已记录（未入库或发信）":"同一证据版本的判断已存在（未重复写入）","ok");
      await renderProspectAcquisitionDiagnostics();
    }catch(e){toast("人工判断未保存："+e.message,"bad");}
    finally{b.disabled=false;}
  }));

  } catch(e) {
    body.textContent="获客诊断读取失败："+(e.message||e);
  } finally {
    prospectDiagnosticsBusy=false;
    button.disabled=false;
  }
}

async function renderProspects({focusId=null}={}) {
  const serial=++prospectRenderSerial, actor=currentSignedActorId;
  const targetId=String(focusId||"").trim();
  const categoryReadyPromise=targetId
    ? api("/api/prospects/"+encodeURIComponent(targetId)+"/category-promotion-preflight")
        .then(x=>new Set(x.eligible?[targetId]:[]))
        .catch(()=>new Set())
    : loadCategoryReviewReadyIds();
  if(!targetId){
    void loadDiscoveryProducts().catch(()=>{});
    void loadHunterQuota(false).catch(()=>{});
    if($("#prospectRunScope")?.value==="current"&&!latestDiscoveryRunId)await ensureLatestDiscoveryRun();
    else void ensureLatestDiscoveryRun();
  }
  if(serial!==prospectRenderSerial||actor!==currentSignedActorId||currentView!=="prospects")return;
  if(!targetId)loadDiscoveryResults();
  const fitFilter = targetId?"all":($("#prospectBuyerFitFilter")?.value || "all");
  const runScope = targetId?"all":($("#prospectRunScope")?.value || "all");
  const workView = targetId?"all":($("#prospectWorkView")?.value || "priority");
  const q = targetId?"":($("#prospectQ")?.value || "").trim();
  let prospectUrl = targetId
    ? "/api/prospects?compact=1&limit=1&ids="+encodeURIComponent(targetId)
    : "/api/prospects?limit=200&summary_only=1";
  if (!targetId) {
    if (fitFilter === "reviewable") prospectUrl += "&min_priority=45&reviewable_only=true";
    else if (fitFilter !== "all") prospectUrl += "&buyer_fit=" + encodeURIComponent(fitFilter);
    if (runScope === "current" && latestDiscoveryRunId) prospectUrl += "&discovery_run_id=" + encodeURIComponent(latestDiscoveryRunId);
    if (q) prospectUrl += "&q=" + encodeURIComponent(q);
  }
  const summaryData = await api(prospectUrl);
  if(serial!==prospectRenderSerial||actor!==currentSignedActorId||currentView!=="prospects")return;
  const rawItems = summaryData.items || [], body = $("#prospectsBody");
  if(!targetId)syncProspectSourceFilter(rawItems);
  const sourceFilter = targetId?"all":($("#prospectSourceFilter")?.value || "all");
  const allItems = sourceFilter === "all"
    ? rawItems
    : rawItems.filter((p) => prospectSourceKey(p) === sourceFilter);
  const counts = {recommended:0,gateway:0,buyer_evidence:0,contacts:0,review:0,deferred:0,processed:0};
  allItems.forEach((p) => counts[prospectBusinessState(p)]++);
  counts.priority = counts.recommended + counts.gateway + counts.buyer_evidence + counts.contacts;
  counts.actionable = counts.priority + counts.review;
  counts.all = allItems.length;
  $$("[data-prospect-count]").forEach((el) => {
    const key = el.dataset.prospectCount;
    el.textContent = Number(counts[key] || 0);
  });
  $$("[data-prospect-view]").forEach((el) => {
    el.classList.toggle("active", el.dataset.prospectView === workView);
  });
  const stateOrder = {recommended:0, gateway:1, buyer_evidence:2, contacts:3, review:4, deferred:5, processed:6};
  const selected = allItems.filter((p) => {
    const state = prospectBusinessState(p);
    if (workView === "priority") return ["recommended","gateway","buyer_evidence","contacts"].includes(state);
    if (workView === "actionable") return state !== "processed" && state !== "deferred";
    if (workView === "all") return true;
    return state === workView;
  }).sort((a,b) => {
    const sa = prospectBusinessState(a), sb = prospectBusinessState(b);
    return (stateOrder[sa] - stateOrder[sb])
      || (Number(b.review_priority || 0) - Number(a.review_priority || 0))
      || (Number((b.v2_score || {}).total_score || 0) - Number((a.v2_score || {}).total_score || 0));
  });
  let items = [];
  if (selected.length) {
    if(targetId)items=selected;
    else {
      const ids = selected.map((p) => p.id).filter(Boolean);
      const detailUrl = "/api/prospects?compact=1&limit=" + Math.min(200, ids.length) + "&ids=" + encodeURIComponent(ids.join(","));
      const detailData = await api(detailUrl);
      if(serial!==prospectRenderSerial||actor!==currentSignedActorId||currentView!=="prospects")return;
      const byId = new Map((detailData.items || []).map((p) => [p.id, p]));
      items = selected.map((p) => byId.get(p.id)).filter(Boolean);
    }
  }
  const summary = $("#prospectWorkSummary");
  if (summary) {
    const labels = {
      priority:"优先处理", actionable:"全部待处理", recommended:"推荐开发", gateway:"可转介开发",
      buyer_evidence:"买家明确 · 待产品证据", contacts:"待找联系人",
      review:"待人工判断", deferred:"待复查", processed:"已处理", all:"全部候选"
    };
    const sourceLabel = sourceFilter === "all"
      ? ""
      : " · 来源：" + ($("#prospectSourceFilter")?.selectedOptions?.[0]?.textContent || sourceFilter);
    if(targetId){
      summary.innerHTML="已定位潜客 "+esc(targetId)+(items.length?" · "+esc(items[0].company_name):" · 记录不存在")+
        ' <button class="mini ghost" data-prospect-return-all>返回潜客列表</button>';
      summary.querySelector("[data-prospect-return-all]")?.addEventListener("click",()=>{
        for(const selector of ["#prospectWorkView","#prospectRunScope","#prospectBuyerFitFilter","#prospectSourceFilter"]){
          const select=$(selector);
          if(select)select.value="all";
        }
        const search=$("#prospectQ");
        if(search)search.value="";
        clearRecordRoute("prospects","replace");
        renderProspects();
      });
    }else{
      summary.textContent = "当前：" + (labels[workView] || "潜客") + " · 显示 " + items.length + " 个" +
        sourceLabel + (q ? " · 搜索“" + q + "”" : "") + " · 已按业务缺口优先级排序";
    }
  }
  if (!items.length) {
    body.innerHTML = targetId
      ? '<div class="empty">未找到潜客 '+esc(targetId)+'；可能已归档或删除。可返回潜客列表继续查找。</div>'
      : '<div class="empty">当前业务视图没有候选。可以切换上方业务视图，或展开“寻找新潜客 / 高级筛选”开始新的发现。</div>';
    return;
  }
  const categoryReadyIds=await categoryReadyPromise;
  if(serial!==prospectRenderSerial||actor!==currentSignedActorId||currentView!=="prospects")return;
  body.innerHTML = items.map((p) => {
    // The strict server-side category preflight explicitly allows one narrowly
    // defined legacy on_hold reason (SKU-only evidence gate). Do not hide a
    // qualified candidate simply because it has that historical hold status.
    const legacyCategoryHold=p.discovery_status==="on_hold" &&
      p.contact_research_outcome==="relevant_gateway_guard_blocked" &&
      String(p.hold_reason||"").includes("Promotion Guard 尚未满足：缺少产品匹配证据");
    const categoryReviewReady=categoryReadyIds.has(String(p.id)) && !p.crm_customer_id &&
      (["discovered","qualified"].includes(String(p.discovery_status||"")) || legacyCategoryHold);
    const matches = p.matches || [], categoryOpportunities = p.category_opportunities || [], evidence = p.evidence_urls || [], dup = p.duplicate || {};
    const evidenceDetails = p.evidence_details || [];
    const tradeEvidence = evidenceDetails.filter(x => x.evidence_type === 'importyeti_trade' || x.evidence_type === 'manual_trade_public');
    const vs = p.v2_score || {}, scoreParts = [['Trade',vs.trade_score],['Product',vs.product_score],['Industry',vs.industry_score],['Contact',vs.contact_score],['China source',vs.china_source_score],['Freshness',vs.freshness_score]];
    const state = prospectBusinessState(p), meta = prospectBusinessMeta(state), cs = p.contact_summary || {}, primary = cs.primary_relevant || cs.primary_gateway || cs.primary || null;
    const source = p.source_summary || {};
    const sourceName = prospectSourceLabel(p);
    const sourceType = prospectSourceTypeLabel(source.source_type);
    const evidenceProfile = p.evidence_profile || {};
    const appEvidence = evidenceProfile.application || {};
    const purchaseEvidence = evidenceProfile.purchase || {};
    const v3 = p.v3_quality_score || {};
    const hq03Products = evidenceProfile.candidate_products || appEvidence.candidate_products || [];
    const attempts = Number(p.contact_research_attempts || 0);
    const lastResearch = String(p.last_contact_research_at || "").slice(0,10);
    const reviewDate = String(p.next_contact_review_at || "").slice(0,10);
    const researchOutcomeLabel = prospectResearchOutcomeLabel(p.contact_research_outcome);
    const researchMeta = attempts > 0
      ? ("已研究 " + attempts + " 次" + (lastResearch ? " · 最近 " + lastResearch : "") + (researchOutcomeLabel ? " · " + researchOutcomeLabel : ""))
      : "尚未研究";
    const productTags = matches.slice(0,5).map(m => '<span class="tag">' + esc(m.product_code) + (m.match_type === "strong" ? " · 明确" : " · 同类") + '</span>').join("");
    const categoryTags = categoryOpportunities.slice(0,4).map(x => '<span class="tag">类别机会 · ' + esc(x.category || "待确认") + '</span>').join("");
    const appSignalTags = []
      .concat((appEvidence.resins || []).map(x => '<span class="tag">树脂 · ' + esc(x) + '</span>'))
      .concat((appEvidence.applications || []).slice(0,5).map(x => '<span class="tag">应用 · ' + esc(x) + '</span>'))
      .join("");
    const hq03ProductTags = hq03Products.slice(0,6).map(x =>
      '<span class="tag">' + esc(x.product_code || "") + ' · 适配假设</span>'
    ).join("");
    const purchaseLevel = String(purchaseEvidence.level || "");
    const purchaseLine = purchaseLevel
      ? ('<div class="faint" style="margin-top:6px"><b>采购证据 ' + esc(purchaseLevel) + '</b> · ' +
          esc((purchaseEvidence.strongest || {}).reason || purchaseEvidence.interpretation || "") +
          (purchaseEvidence.has_confirmed_trade_buyer ? ' · <span class="pill ok">buyer/importer 已确认</span>' : '') + '</div>')
      : '<div class="faint" style="margin-top:6px">HQ-03 尚未研究采购/应用证据</div>';
    const v3Badge = v3.total_score != null
      ? '<span class="pill">V3 Shadow ' + esc(v3.grade || "D") + ' ' + Number(v3.total_score || 0) + '</span>'
      : '';
    const why = prospectWhyKeep(p);
    const gap = categoryReviewReady
      ? "类别级准入已通过；具体型号尚无证据，等待人工确认入库"
      : prospectBusinessGap(p, state);
    const whyShort = String(why || "").length > 260 ? String(why).slice(0,257) + "…" : String(why || "");
    const contactText = Number(cs.accepted_relevant || 0) > 0
      ? (primary ? ((primary.name || "已确认目标联系人") + (primary.job_title ? " · " + primary.job_title : "") + (primary.email ? " · " + primary.email : "")) : ("已有 " + Number(cs.accepted_relevant) + " 个采购/技术类已确认联系人"))
      : (Number(cs.accepted_gateway || 0) > 0
        ? (primary ? ((primary.name || "官网转介入口") + (primary.email ? " · " + primary.email : "") + (primary.whatsapp ? " · WA " + primary.whatsapp : (primary.phone ? " · " + primary.phone : ""))) : ("已有 " + Number(cs.accepted_gateway) + " 个官网转介入口"))
        : (Number(cs.gateway || 0) > 0
          ? ("发现 " + Number(cs.gateway) + " 个官网转介入口，待人工确认")
          : (Number(cs.accepted || 0) > 0
            ? ("已有 " + Number(cs.accepted) + " 个已接受联系人，但还没有采购/技术类目标联系人")
            : (Number(cs.total || 0) > 0 ? ("已有 " + Number(cs.total) + " 个候选联系人，但还没有人工接受的联系人") : "尚未找到联系人"))));
    let next = meta.desc;
    if (state === "recommended") next = "核对公司主体与联系人后点击“加入 CRM”。加入后，邮件和后续跟进都在正式客户页面处理。";
    if (state === "gateway") next = "已有官网转介入口，但它不是采购联系人。可以加入 CRM 后，通过官网 info 邮箱、Mobile、Sales 或 Management 请求转采购/技术负责人。";
    if (state === "buyer_evidence") {
      next = appEvidence.strength === "strong"
        ? ("已识别 " + ((appEvidence.resins || []).join("/") || "明确材料") + " 与应用场景；下一步优先核查真实采购/进口证据，再决定具体牌号。")
        : "先自动研究产品/应用/采购证据：确认这家公司生产什么、使用什么树脂、哪类添加剂合理，再决定推什么产品；当前不要因为是 Buyer ICP 就直接加入 CRM。";
    }
    if (state === "contacts") next = Number(cs.total || 0) > 0
      ? "已有候选联系人。先展开“联系人详情”，只接受真正采购 / Procurement / Supply Chain / Technical / R&D / Product / Management 等有效业务角色；如果本轮都不合适，直接点“30天后复查”，今天就从优先队列移走。"
      : (attempts > 0
        ? "本轮已经研究过但还没有合适目标联系人。可以再研究一次，或直接“30天后复查”，避免一直占着优先队列。"
        : "先点“研究联系人”，优先寻找采购 / Procurement / Purchase，其次供应链、技术、R&D、产品或管理负责人。");
    if (state === "review") next = p.buyer_fit === "supplier_peer"
      ? "先确认这是潜在买家还是同行供应商；不要因为产品相似就直接开发。"
      : "展开技术详情看依据，必要时补证据；确认买家属性和产品需求后再加入 CRM。";
    if (state === "deferred") next = "本轮已处理，当前不占优先队列。" +
      (reviewDate ? (" 计划 " + reviewDate + " 自动回流复查。") : " 可随时提前复查。") +
      (p.hold_reason ? (" 原因：" + p.hold_reason) : "");
    if (state === "processed") next = p.discovery_status === "promoted_to_crm" ? "已加入正式 CRM，后续请到客户页面继续。" : ("当前状态：" + (p.discovery_status || "已处理") + "。");
    const dupLabel = ({
      possible_duplicate: "发现另一条可能重复的潜客，请先核对企业主体",
      existing_crm_customer: "正式 CRM 中发现相似企业，请核对后避免重复入库"
    })[String(dup.status || "")];
    const dupWarn = dupLabel
      ? '<div class="alert warn">去重提示：' + esc(dupLabel) +
        (dup.crm_customer_id || dup.prospect_id
          ? " · " + esc(dup.crm_customer_id || dup.prospect_id) : "") + '</div>'
      : (dup.status === "check_unavailable"
          ? '<div class="faint">本地去重暂不可用；加入 CRM 前会重新执行正式准入检查。</div>'
          : "");
    let primaryAction = "", quickAction = "", secondaryActions = "";
    if (p.discovery_status === "promoted_to_crm") {
      primaryAction = p.crm_customer_id
        ? '<span class="pill ok">已加入 CRM · '+esc(p.crm_customer_id)+'</span> <button class="primary prospect-open-crm" data-customer="'+esc(p.crm_customer_id)+'">打开 CRM 客户</button>'
        : '<span class="pill ok">已加入 CRM</span><span class="faint">客户不属于当前账号</span>';
    } else if (state === "recommended") {
      primaryAction = '<button class="primary prospect-promote" data-id="' + esc(p.id) + '">加入 CRM</button>';
      secondaryActions = '<button class="ghost mini prospect-research-now" data-id="' + esc(p.id) + '">刷新联系人</button> ' +
        '<button class="ghost mini prospect-hold" data-id="' + esc(p.id) + '">暂缓30天</button> ' +
        '<button class="danger mini prospect-reject" data-id="' + esc(p.id) + '">排除</button>';
    } else if (state === "gateway") {
      primaryAction = '<button class="primary prospect-category-human-review" data-id="' + esc(p.id) + '">核对类别开发资格</button>';
      secondaryActions = (attempts<2 ? '<button class="ghost mini prospect-research-now" data-id="' + esc(p.id) + '">继续找目标联系人</button> ' : '') +
        '<button class="ghost mini prospect-hold" data-id="' + esc(p.id) + '">暂缓30天</button> ' +
        '<button class="danger mini prospect-reject" data-id="' + esc(p.id) + '">排除</button>';
    } else if (state === "buyer_evidence") {
      primaryAction = '<button class="primary prospect-hq03-research" data-id="' + esc(p.id) + '">自动研究产品 / 应用 / 采购证据</button>';
      secondaryActions = '<button class="ghost mini prospect-category-human-review" data-id="' + esc(p.id) + '">类别资格预检</button> ' +
        '<button class="ghost mini prospect-evidence-add" data-id="' + esc(p.id) + '">手工补公开 / 贸易证据</button> ' +
        '<button class="ghost mini prospect-research-now" data-id="' + esc(p.id) + '">顺便研究联系人</button> ' +
        '<button class="ghost mini prospect-hold" data-id="' + esc(p.id) + '">暂缓30天</button> ' +
        '<button class="danger mini prospect-reject" data-id="' + esc(p.id) + '">排除</button>';
    } else if (state === "contacts") {
      primaryAction = Number(cs.total || 0) > 0
        ? '<button class="primary prospect-open-contacts" data-id="' + esc(p.id) + '">查看候选联系人</button>'
        : attempts<2 ? '<button class="primary prospect-research-now" data-id="' + esc(p.id) + '">研究联系人</button>'
        : '<button class="primary prospect-evidence-add" data-id="' + esc(p.id) + '">补独立联系渠道证据</button>';
      if (attempts > 0 || Number(cs.total || 0) > 0) {
        quickAction = '<button class="ghost prospect-defer-contact" data-id="' + esc(p.id) + '">本轮无合适联系人 · 30天后复查</button>';
      }
      secondaryActions = (Number(cs.total || 0) > 0 && attempts<2
        ? '<button class="ghost mini prospect-research-now" data-id="' + esc(p.id) + '">重新研究联系人</button> '
        : '') +
        '<button class="ghost mini prospect-qualification-check" data-id="' + esc(p.id) + '">查看准入缺口</button> ' +
        '<button class="danger mini prospect-reject" data-id="' + esc(p.id) + '">排除</button>';
    } else if (state === "review") {
      primaryAction = '<button class="primary prospect-evidence-add" data-id="' + esc(p.id) + '">补证据 / 判断客户</button>';
      secondaryActions = (attempts<2 ? '<button class="ghost mini prospect-research-now" data-id="' + esc(p.id) + '">研究联系人</button> ' : '') +
        '<button class="ghost mini prospect-qualification-check" data-id="' + esc(p.id) + '">查看准入缺口</button> ' +
        '<button class="ghost mini prospect-hold" data-id="' + esc(p.id) + '">暂缓30天</button> ' +
        '<button class="danger mini prospect-reject" data-id="' + esc(p.id) + '">排除</button>';
    } else if (state === "deferred") {
      const allowedCategoryHold=String(p.contact_research_outcome||"")==="relevant_gateway_guard_blocked" &&
          String(p.hold_reason||"").includes("Promotion Guard 尚未满足：缺少产品匹配证据");
      primaryAction = allowedCategoryHold
        ? '<button class="ghost prospect-category-human-review" data-id="' + esc(p.id) + '">查看入库缺口</button>'
        : '<button class="primary prospect-evidence-add" data-id="' + esc(p.id) + '">查看并补独立证据</button>';
      if(allowedCategoryHold){
        quickAction='<span class="faint">仅限明确的旧产品门槛暂停；系统将重新核查全部证据，审核未通过不会改变暂停状态</span>';
      }
      secondaryActions = '<button class="ghost mini prospect-qualification-check" data-id="' + esc(p.id) + '">查看暂停/准入原因</button> ' +
        '<button class="danger mini prospect-reject" data-id="' + esc(p.id) + '">排除</button>';
    } else {
      primaryAction = '<span class="pill">' + esc(p.discovery_status || "已处理") + '</span>';
    }
    if(categoryReviewReady){
      primaryAction='<button class="primary prospect-category-promote" data-id="'+esc(p.id)+'">加入 CRM</button>';
      quickAction='<span class="faint">已通过品类级准入；点击即入库，自动记录官方证据和核验结果，不会自动发送邮件</span>';
      secondaryActions='<button class="ghost mini prospect-qualification-check" data-id="'+esc(p.id)+'">查看准入详情</button> '+
        '<button class="ghost mini prospect-reject" data-id="'+esc(p.id)+'">排除</button>';
      next="品类级准入已通过；点击「加入 CRM」立即建档，不需要填写理由或再次确认；具体 SKU 采购未证实。";
    }
    const actionBlock = '<div class="prospect-action-zone"><div class="prospect-action-main"><span class="prospect-action-label">建议操作</span>' +
      primaryAction + quickAction + '</div>' +
      (secondaryActions ? '<details class="prospect-more-actions"><summary>更多操作</summary><div class="row-flex">' + secondaryActions + '</div></details>' : '') +
      '</div>';
    return '<div class="card prospect-card business state-' + esc(state) + '" data-prospect-card="' + esc(p.id) + '"><div class="prospect-business-title"><h3>' + esc(p.company_name) +
      '</h3><span class="pill prospect-state ' + esc(state) + '">' + esc(meta.label) + '</span><span class="pill">' + esc(p.country || "国家待确认") +
      '</span><span class="pill">' + esc(buyerFitLabel(p.buyer_fit)) + '</span>' +
      (p.website ? '<a href="' + esc(p.website) + '" target="_blank" rel="noopener">官网 ↗</a>' : "") + '</div>' +
      '<div class="prospect-decision-grid">' +
        '<div class="prospect-decision-cell"><div class="label">来自哪里</div><div class="value prospect-source-line"><b>' + esc(sourceName) + '</b><span class="pill">' + esc(sourceType) + '</span>' +
          (source.source_country_clue ? '<span class="pill">' + esc(source.source_country_clue) + '</span>' : '') +
          (source.source_url ? '<a href="' + esc(source.source_url) + '" target="_blank" rel="noopener">来源 ↗</a>' : '') + '</div></div>' +
        '<div class="prospect-decision-cell"><div class="label">为什么值得保留</div><div class="value">' + esc(whyShort) + '</div></div>' +
        '<div class="prospect-decision-cell"><div class="label">当前缺口</div><div class="value">' + esc(gap) + '</div></div>' +
        '<div class="prospect-decision-cell"><div class="label">下一步</div><div class="value">' + esc(next) + '</div></div>' +
      '</div>' +
      '<div class="prospect-evidence-strip">' +
        '<div><div class="label">产品 / 应用 / 采购证据 ' + v3Badge + '</div><div class="prospect-product-tags">' + (productTags || '<span class="muted">暂无已确认具体产品匹配</span>') + '</div>' +
          (categoryTags ? '<div class="faint" style="margin-top:6px">已有类别机会：</div><div class="prospect-product-tags">' + categoryTags + '</div>' : '') +
          (appSignalTags ? '<div class="faint" style="margin-top:6px">HQ-03 官网结构化：</div><div class="prospect-product-tags">' + appSignalTags + '</div>' : '') +
          (hq03ProductTags ? '<div class="faint" style="margin-top:6px">历史 HQ-03 牌号候选（待核验，不代表客户采购）：</div><div class="prospect-product-tags">' + hq03ProductTags + '</div>' : '') +
          purchaseLine + '</div>' +
        '<div><div class="label">联系人</div><div class="prospect-contact-summary">' + esc(contactText) + '</div><div class="faint prospect-research-meta">' + esc(researchMeta) + '</div></div>' +
      '</div>' + dupWarn + actionBlock +
      '<details class="prospect-aq04" data-id="' + esc(p.id) + '"><summary><b>AQ-04 · Buyer ICP × 产品适配策略</b> <span class="faint">只读；类别机会≠具体牌号采购</span></summary><div class="prospect-aq04-body" data-aq04-body="' + esc(p.id) + '"><span class="faint">展开后核对官方证据…</span></div></details>' +
      '<details class="prospect-contacts" data-id="' + esc(p.id) + '"><summary><b>联系人详情</b> · 已确认 ' + Number(cs.accepted||0) + ' / 候选 ' + Number(cs.total||0) + '</summary>' +
      '<div class="prospect-contact-body" data-contact-body="' + esc(p.id) + '"><span class="faint">展开后加载联系人…</span></div></details>' +
      '<details class="prospect-tech"><summary><b>技术详情</b> <span class="faint">评分、证据、来源、国家验证；日常开发可不看</span></summary><div class="prospect-tech-body">' +
      '<div class="faint">来源：' + esc(sourceName) + ' · ' + esc(sourceType) + (source.source_id ? ' · ' + esc(source.source_id) : '') + (p.discovery_run_id ? ' · Run ' + esc(p.discovery_run_id) : '') + '</div>' +
      (source.prefilter?.reason_code ? '<div class="faint">Source prefilter：' + esc(source.prefilter.reason_code) + ' · ' + esc(source.prefilter.decision || '') + '</div>' : '') +
      '<div class="faint">国家验证：' + esc(p.country_validation_status || "unknown") +
      (p.target_country ? ' · 目标 ' + esc(p.target_country) : '') +
      (p.country_validation_reason ? ' · ' + esc(p.country_validation_reason) : '') +
      '</div><div class="faint">' + esc(p.buyer_fit_reason || "") + '</div><div class="faint">MVP 审核优先级：' + Number(p.review_priority||0) + ' / ' + esc(p.review_tier || "low") + ' · MVP 匹配分：' + Number(p.total_score||0) + ' · ' + esc(p.review_priority_reason || "") + '</div><details class="prospect-v2-score"><summary><b>V2 Score ' + Number(vs.total_score||0) + ' / ' + esc(vs.grade||'D') + '</b> · deterministic / 只读</summary><div class="faint">' + scoreParts.map(x=>esc(x[0])+': '+Number(x[1]||0)).join(' · ') + '</div><div>' + (vs.score_reason||[]).map(esc).join('；') + '</div><div class="faint">signals: ' + (vs.score_signals||[]).map(esc).join(', ') + ' · ' + esc(vs.score_version||'') + ' · ' + esc(vs.calculated_at||'') + '</div></details><div class="faint">' + esc(p.email || "") + (p.email && p.phone ? " · " : "") + esc(p.phone || "") +
      (v3.total_score != null ? '<details><summary><b>Quality V3 Shadow ' + Number(v3.total_score||0) + ' / ' + esc(v3.grade||'D') + '</b> · 不影响 V2/Promotion</summary><div class="faint">ICP '+Number(v3.icp_score||0)+'/25 · Purchase '+Number(v3.purchase_score||0)+'/30 · Product/Application '+Number(v3.product_application_score||0)+'/20 · Contact '+Number(v3.contactability_score||0)+'/10 · Company '+Number(v3.company_quality_score||0)+'/10 · Timing '+Number(v3.timing_score||0)+'/5</div><div>'+((v3.reason||[]).map(esc).join('；')||'暂无解释')+'</div></details>' : '') +
      '</div><div class="prospect-matches">' +
      (matches.map((m) => '<div><b>' + esc(m.product_code) + '</b> · ' + esc(m.match_type) + ' · ' +
        Number(m.match_score || 0) + ' — ' + esc(m.reason || "") + '</div>').join("") || '<span class="muted">暂无产品匹配</span>') +
      '</div><div class="prospect-evidence">' +
      (evidence.slice(0, 5).map((u) => '<div><a href="' + esc(u) + '" target="_blank" rel="noopener">' + esc(u) + '</a></div>').join("") ||
        '<span class="muted">暂无来源 URL</span>') + '</div>' +
      (tradeEvidence.length ? '<div class="prospect-trade-evidence"><b>贸易证据 · ImportYeti / Trade Evidence</b>' + tradeEvidence.map(e => { const m=e.metadata||{}; return '<div class="faint">' + esc(e.evidence_type) + ' · ' + esc(m.relation||'relation 未确认') + (m.counterparty?' · '+esc(m.counterparty):'') + (m.product_description?' · '+esc(m.product_description):'') + (m.source_country?' · 来源国 '+esc(m.source_country):'') + (m.shipment_date?' · '+esc(m.shipment_date):'') + (m.loading_port?' · 装货港 '+esc(m.loading_port):'') + ' · ' + ((m.v3_record||{}).purchase_evidence_eligible?'历史记录（录入者确认，非当前采购）':'待核验贸易线索') + ' · manual evidence</div>'; }).join('') + '</div>' : '') +
      '<div class="faint">推荐程度：' + esc(prospectRecommendationLabel(vs)) + ' · 联系人研究状态：' + esc(p.contact_research_status || 'not_started') +
      ' · 研究次数：' + attempts + (p.next_contact_review_at ? ' · 下次复查：' + esc(p.next_contact_review_at) : '') + '</div></div></details></div>';
  }).join("");
  items.forEach(p=>applyProspectPromotionReceipt(String(p.id),currentSignedActorId));
  $$(".prospect-card", body).forEach((card) => card.addEventListener("click", (ev) => {
    if (ev.target.closest("button,a,input,select,textarea,summary,details")) return;
    focusProspectTarget(card.dataset.prospectCard);
  }));
  async function loadProspectContacts(id) {
    const box = body.querySelector(`[data-contact-body="${id}"]`); if (!box) return;
    try {
      const r = await api(`/api/prospects/${id}/contacts`), items = r.items || [];
      const roleLabel = (x) => ({procurement:'采购',supply_chain:'供应链',rd:'R&D',technical:'技术',product:'产品',commercial:'商务',management:'管理层',sales_referral:'销售转介',general:'通用入口',unknown:'待确认'})[x] || x;
      const waLookupLabel = (c) => {
        if (c.whatsapp) return 'WA账号：已确认 · ' + c.whatsapp;
        if (!c.phone) return '';
        const status = String(c.wa_lookup_status || 'not_checked');
        if (status === 'registered') return 'WA账号：已确认注册';
        if (status === 'not_registered') return 'WA账号：确认未注册';
        if (status === 'pending') return 'WA账号：查询中';
        if (status === 'unavailable') return 'WA账号：暂时无法确认，可稍后重试';
        if (status === 'error') return 'WA账号：查询异常，可重试';
        if (status === 'invalid') return 'WA账号：号码格式/国家代码需修正';
        if (!String(c.phone || '').trim().startsWith('+')) return 'WA账号：需补明确国家代码后查询';
        return 'WA账号：待查询';
      };
      box.innerHTML = `<div class="row-flex" style="margin:8px 0"><button class="mini primary" data-contact-research="${esc(id)}">研究联系人</button><button class="mini ghost" data-contact-add="${esc(id)}">人工新增</button></div>` +
        (items.length ? items.map(c => `<div class="card" style="margin:8px 0"><div class="row-flex"><b>${esc(c.name||'未具名联系人')}</b><span class="pill">${esc(roleLabel(c.role_type))}</span>${c.is_gateway?'<span class="pill info">官网转介入口</span>':''}${c.is_primary?'<span class="pill ok">主联系人</span>':''}<span class="pill">${esc(c.verification_status)}</span><span>${Math.round(Number(c.confidence||0)*100)}%</span></div><div>${esc(c.job_title||'')}${c.department?' · '+esc(c.department):''}</div><div>${c.email?'Email: '+esc(c.email):''}${c.phone?' · Phone: '+esc(c.phone):''}${c.whatsapp?' · WhatsApp: '+esc(c.whatsapp):''}</div>${waLookupLabel(c)?'<div class="faint">'+esc(waLookupLabel(c))+(c.wa_checked_at?' · '+esc(c.wa_checked_at):'')+'</div>':''}${c.linkedin?`<div><a href="${esc(c.linkedin)}" target="_blank" rel="noopener">LinkedIn</a></div>`:''}<div class="faint">${esc(c.gateway_reason||'')}${c.gateway_reason?' · ':''}${esc(c.role_reason||'')} · ${esc(c.confidence_reason||'')} · ${esc(c.verification_reason||'')}</div>${c.source_url?`<div><a href="${esc(c.source_url)}" target="_blank" rel="noopener">来源</a></div>`:'<div class="faint">无来源 URL</div>'}<div class="row-flex"><button class="mini ghost" data-contact-edit="${esc(c.id)}" data-candidate="${esc(id)}">编辑</button><button class="mini primary" data-contact-accept="${esc(c.id)}" data-candidate="${esc(id)}">${c.is_gateway?'接受为转介入口':'接受'}</button><button class="mini danger" data-contact-reject="${esc(c.id)}" data-candidate="${esc(id)}">拒绝</button><button class="mini ghost" data-contact-primary="${esc(c.id)}" data-candidate="${esc(id)}">设主联系人</button>${c.phone&&!c.whatsapp?`<button class="mini ghost" data-contact-wa-check="${esc(c.id)}" data-candidate="${esc(id)}" ${c.wa_lookup_status==='pending'?'disabled':''}>${c.wa_lookup_status==='pending'?'WA查询中':'查询 WA'}</button>`:''}</div></div>`).join('') : '<div class="empty">暂无联系人。可研究官网或人工新增。</div>');
      box.querySelector('[data-contact-research]')?.addEventListener('click', async e => { try { e.currentTarget.disabled=true; await post(`/api/prospects/${id}/research-contacts`,{}); toast('联系人研究完成','ok'); await renderProspects(); } catch(err){ toast('联系人研究失败：'+err.message,'bad'); e.currentTarget.disabled=false; } });
      box.querySelector('[data-contact-add]')?.addEventListener('click', async () => { const name=prompt('姓名（可留空）：')||''; const title=prompt('职位/部门（可留空）：')||''; const email=prompt('Email（可留空）：')||''; const phone=prompt('Phone（可留空）：')||''; if(!name&&!email&&!phone){toast('至少填写姓名或联系方式','bad');return;} try{await post(`/api/prospects/${id}/contacts`,{name:name||null,job_title:title||null,email:email||null,phone:phone||null,source_type:'manual'}); await loadProspectContacts(id);}catch(err){toast('新增失败：'+err.message,'bad');} });
      $$('[data-contact-accept]',box).forEach(b=>b.addEventListener('click',async()=>{await post(`/api/prospects/${b.dataset.candidate}/contacts/${b.dataset.contactAccept}/accept`,{});toast('联系人已接受，已重新判断潜客状态','ok');await renderProspects();}));
      $$('[data-contact-reject]',box).forEach(b=>b.addEventListener('click',async()=>{await post(`/api/prospects/${b.dataset.candidate}/contacts/${b.dataset.contactReject}/reject`,{});await renderProspects();}));
      $$('[data-contact-primary]',box).forEach(b=>b.addEventListener('click',async()=>{await post(`/api/prospects/${b.dataset.candidate}/contacts/${b.dataset.contactPrimary}/primary`,{});await loadProspectContacts(id);}));
      $$('[data-contact-wa-check]',box).forEach(b=>b.addEventListener('click',async()=>{
        const old=b.textContent; b.disabled=true; b.textContent='查询中…';
        try{
          const r=await post(`/api/prospects/${b.dataset.candidate}/contacts/${b.dataset.contactWaCheck}/check-whatsapp`,{});
          const s=String(r.status||'');
          toast(s==='registered'?'已确认该号码注册 WhatsApp':(s==='pending'?'已提交 WA 查询，后台会自动更新':'WA 查询已更新：'+s),'ok');
          await loadProspectContacts(id);
        }catch(err){toast('WA 查询失败：'+err.message,'bad');b.disabled=false;b.textContent=old;}
      }));
      $$('[data-contact-edit]',box).forEach(b=>b.addEventListener('click',async()=>{const c=items.find(x=>x.id===b.dataset.contactEdit);if(!c)return;const title=prompt('职位：',c.job_title||'');if(title===null)return;const email=prompt('Email：',c.email||'');if(email===null)return;try{await api(`/api/prospects/${id}/contacts/${c.id}`,{method:'PATCH',headers:{'Content-Type':'application/json'},body:JSON.stringify({job_title:title||null,email:email||null})});await loadProspectContacts(id);}catch(err){toast('编辑失败：'+err.message,'bad');}}));
    } catch(e) { box.innerHTML='<div class="alert bad">联系人加载失败：'+esc(e.message)+'</div>'; }
  }
  $$('.prospect-contacts',body).forEach(d=>d.addEventListener('toggle',()=>{if(d.open&&!d.dataset.loaded){d.dataset.loaded='1';loadProspectContacts(d.dataset.id);}}));
  $$(".prospect-aq04", body).forEach(details => details.addEventListener("toggle", async () => {
    if (!details.open || details.dataset.loaded) return;
    details.dataset.loaded = "1";
    const panel = details.querySelector("[data-aq04-body]");
    try {
      const a = await api("/api/prospects/" + encodeURIComponent(details.dataset.id) + "/aq04-buyer-product-fit");
      const topics = (a.category_topics || []).map(t => {
        const examples = (t.technical_screening_examples || []).length
          ? '<div class="faint">可供技术筛选的牌号示例（非采购或报价匹配）：' + (t.technical_screening_examples||[]).map(esc).join(" / ") + '</div>'
          : '<div class="faint">产品机理/化学体系尚未确认，不推具体牌号。</div>';
        return '<div style="margin-top:9px"><b>' + esc(t.label) + '</b> · ' + esc(t.candidate_family) + examples +
          '<div class="faint">应确认：' + (t.questions||[]).map(esc).join("；") + '</div>' +
          (t.risk_notes||[]).map(note => '<div class="alert warn">' + esc(note) + '</div>').join("") + '</div>';
      }).join("");
      panel.innerHTML = '<div><b>核实角色：</b>' + esc(a.role_label) + ' · ' + esc(a.role_status) +
        ' · <span class="pill ' + (a.ready_for_human_development_preparation ? 'ok':'warn') + '">' +
        (a.ready_for_human_development_preparation ? '可人工准备开发':'暂不满足开发准备门槛') + '</span></div>' +
        '<div class="faint">官方已接受联系入口：' + Number(a.official_contact_summary?.official_accepted||0) +
        '；可审计原始贸易采购：' + (a.original_trade_verified ? '存在（需校验牌号）':'未证明') + '</div>' +
        (topics || '<p class="faint">暂无经过核实的适配类别；不推荐具体产品。</p>') +
        '<div class="faint" style="margin-top:8px">待补证据：' + (a.unresolved_gaps||[]).map(esc).join("；") + '</div>' +
        '<div class="faint">仅为策略预评估，不改变Promotion Guard、不自动建客户/发信/报价。</div>';
    } catch(err) {
      panel.innerHTML = '<div class="alert bad">AQ-04 读取失败：' + esc(err.message) + '</div>';
      details.dataset.loaded = "";
    }
  }));
  $$(".prospect-open-contacts", body).forEach((b) => b.addEventListener("click", () => {
    const details = body.querySelector('.prospect-contacts[data-id="' + b.dataset.id + '"]');
    if (!details) return;
    details.open = true;
    details.scrollIntoView({ behavior: "smooth", block: "center" });
  }));
  $$(".prospect-research-now", body).forEach((b) => b.addEventListener("click", async () => {
    const old = b.textContent;
    b.disabled = true; b.textContent = "研究中…";
    try {
      await post("/api/prospects/" + b.dataset.id + "/research-contacts", {});
      toast("联系人研究完成", "ok");
      await renderProspects();
    } catch (e) {
      b.disabled = false; b.textContent = old;
      toast("联系人研究失败：" + e.message, "bad");
    }
  }));
  $$(".prospect-defer-contact", body).forEach((b) => b.addEventListener("click", async () => {
    if (!confirm("确认本轮没有合适采购/技术联系人，并在 30 天后重新复查？\n\n这个客户会立即从“优先处理”移到“待复查”，到期后自动重新进入需要处理的队列。")) return;
    try {
      const r = await post("/api/prospects/" + b.dataset.id + "/defer", {
        days: 30,
        reason: "本轮未找到合适采购/技术联系人"
      });
      toast("已移出优先队列，计划 " + String(r.next_contact_review_at || "").slice(0,10) + " 复查", "ok");
      await renderProspects();
    } catch (e) {
      toast("暂缓失败：" + e.message, "bad");
    }
  }));
  $$(".prospect-open-crm", body).forEach((b) => b.addEventListener("click", async () => {
    if (!b.dataset.customer) return;
    try { await openCustomerFromAnywhere(b.dataset.customer); }
    catch (e) { toast("打开客户失败：" + e.message, "bad"); }
  }));
  // A single physical click is the owner's authorization to create a CRM
  // record. The server rechecks all conditions under BEGIN IMMEDIATE; no
  // browser prompt, second approval or engineer-triggered business action.
  async function addCategoryCandidateOnClick(b,id){
    return submitProspectPromotion(b,id,"/api/prospects/"+encodeURIComponent(id)+"/add-to-customer-pool",{});
  }
  $$(".prospect-category-promote",body).forEach(b=>b.addEventListener("click",()=>(
    addCategoryCandidateOnClick(b,b.dataset.id)
  )));
  // Fallback when the overview was cached before eligibility changed. Never
  // tell the user to refresh and click again: if the live preflight passes,
  // finish the one-click action right here.
  $$(".prospect-category-human-review",body).forEach(b=>b.addEventListener("click",async()=>{
    b.disabled=true;
    try{
      const id=b.dataset.id;
      const g=await api("/api/prospects/"+encodeURIComponent(id)+"/category-promotion-preflight");
      if(g.eligible){
        await addCategoryCandidateOnClick(b,id);
      }else{
        const reasons=(g.reasons||["未获得有效官网证据"]);
        toast("暂不能入库："+reasons.join("；"),"bad");
        const card=b.closest("[data-prospect-card]");
        const gap=card?.querySelector(".prospect-decision-cell:nth-child(3) .value");
        if(gap) gap.textContent=reasons.join("；");
      }
    }catch(e){toast("准入核验失败："+e.message,"bad");}
    finally{if(!prospectPromotionState(b.dataset.id))b.disabled=false;}
  }));
  $$(".prospect-qualification-check", body).forEach((b) => b.addEventListener("click", async () => {
    try {
      const g=await api("/api/prospects/" + encodeURIComponent(b.dataset.id) + "/promotion-guard");
      const blocks=[...(g.hard_blocks||[]),...(g.override_blocks||[])];
      const tips=(g.warnings||[]).slice(0,4);
      const message=[
        "正式客户准入核对 · "+String(g.company_name||b.dataset.id),
        "买家类型："+buyerFitLabel(g.buyer_fit),
        "国家主体："+String(g.country_validation_status||"待核实"),
        "产品匹配："+String((g.product_matches||[]).length)+" 项（类别关联不等于牌号采购）",
        blocks.length?"当前不可直接晋升：\n- "+blocks.join("\n- "):"当前无普通晋升硬性阻碍；仍需按既有人工/审核流程处理",
        ...tips.map(x=>"提醒："+x),
        "",
        "本次只读核对，不创建客户、不批准或发送开发邮件。"
      ].join("\n");
      alert(message);
    } catch(e) {toast("准入条件核对失败："+e.message,"bad");}
  }));
  $$(".prospect-promote", body).forEach((b) => b.addEventListener("click", async () => {
    try {
      const g = await api("/api/prospects/" + b.dataset.id + "/promotion-guard");
      const products = (g.product_matches || []).map((m) => `${m.product_code} ${m.match_type}/${m.match_score}`).join("、") || "无";
      const vs = g.v2_score || {}, accepted = g.accepted_contacts || [];
      const summary = [
        `公司：${g.company_name || b.dataset.id}`,
        `Buyer Fit：${buyerFitLabel(g.buyer_fit)}`,
        `审核优先级：${g.review_priority || 0} / ${g.review_tier || "low"}`,
        `V2 Score：${vs.total_score || 0} / ${vs.grade || "D"}（${vs.score_version || "—"}）`,
        `V2 分量：Trade ${vs.trade_score||0} · Product ${vs.product_score||0} · Industry ${vs.industry_score||0} · Contact ${vs.contact_score||0} · China ${vs.china_source_score||0} · Freshness ${vs.freshness_score||0}`,
        `人工 accepted 联系人：${accepted.length} 个`,
        `国家验证：${g.country_validation_status || "unknown"}（${g.country || "未确认"}；目标 ${g.target_country || "—"}）`,
        `产品证据：${products}`,
        `来源证据：${g.evidence_count || 0} 条`,
        g.duplicate_customer_id ? `重复提示：CRM 已存在 ${g.duplicate_customer_id}` : "重复提示：未发现正式 CRM 重复",
        ...(g.warnings || []).map(x => `提醒：${x}`),
      ].join("\n");
      if ((g.hard_blocks || []).length) {
        alert(summary + "\n\n禁止加入 CRM：\n- " + g.hard_blocks.join("\n- "));
        return;
      }

      let payload = { confirm_mixed: false, override: false, override_reason: null };
      if (g.requires_mixed_confirmation) {
        if (!confirm(summary + "\n\n该候选同时具有同行属性和潜在采购属性。确认已人工判断，仍要加入 CRM？")) return;
        payload.confirm_mixed = true;
      }

      if ((g.override_blocks || []).length) {
        const reasonText = (g.override_blocks || []).join("；");
        if (!confirm(summary + "\n\n系统默认阻止：" + reasonText + "\n是否仍要人工 override？")) return;
        const reason = prompt("请填写人工 override 原因（必填，至少 5 个字符）：");
        if (!reason || reason.trim().length < 5) { toast("未提供有效 override 原因，已取消", "bad"); return; }
        payload.override = true;
        payload.override_reason = reason.trim();
      }

      await submitProspectPromotion(b,b.dataset.id,"/api/prospects/"+encodeURIComponent(b.dataset.id)+"/promote",payload);
    } catch (e) { toast("加入 CRM 失败：" + e.message, "bad"); }
  }));
  $$(".prospect-hq03-research", body).forEach((b) => b.addEventListener("click", async () => {
    const old = b.textContent;
    b.disabled = true;
    b.textContent = "正在研究官网与公开采购线索…";
    try {
      const r = await post("/api/prospects/" + b.dataset.id + "/research-evidence", {});
      const app = r.profile?.application || {}, purchase = r.profile?.purchase || {}, v3 = r.v3_score || {};
      const products = (r.profile?.candidate_products || []).slice(0,4).map(x => x.product_code).filter(Boolean);
      const msg = "HQ-03 完成："
        + ((app.resins || []).length ? "树脂 " + app.resins.join("/") + "；" : "")
        + ((app.applications || []).length ? "应用 " + app.applications.slice(0,3).join("/") + "；" : "")
        + "采购 " + (purchase.level || "P0")
        + (products.length ? "；潜在产品 " + products.join("/") : "")
        + (v3.total_score != null ? "；V3 Shadow " + (v3.grade || "D") + " " + v3.total_score : "");
      toast(msg, "ok");
      await renderProspects();
    } catch (e) {
      toast("HQ-03 证据研究失败：" + e.message, "bad");
      b.disabled = false;
      b.textContent = old;
    }
  }));
  $$(".prospect-evidence-add", body).forEach((b) => b.addEventListener("click", async () => {
    const url = prompt("补充公开证据 URL（LinkedIn / ImportYeti / 展会目录 / 海关来源页 / 其他公开页面）：");
    if (!url) return;
    const note = prompt("证据原文（贸易记录请粘贴包含买方名称与货物描述的原始行；普通公开证据可留空）：") || "";
    const u = url.toLowerCase();
    const isImportYeti = u.includes("importyeti.com/");
    const isTrade = isImportYeti || confirm("这是否是公开贸易/海关关系证据？\n确定=贸易证据；取消=普通公开证据");
    const evidence_type = u.includes("linkedin.com/") ? "linkedin_profile" : isImportYeti ? "importyeti_trade" : isTrade ? "manual_trade_public" : "manual_public_source";
    const payload = { evidence_type, source_url: url, raw_text: note };
    if (isTrade && evidence_type !== 'linkedin_profile') {
      payload.relation = prompt("候选公司在该记录中的关系（buyer/importer/consignee 或 supplier/exporter/shipper）：") || null;
      payload.counterparty = prompt("交易对手公司（可留空）：") || null;
      payload.product_description = prompt("货物/产品描述（没有就留空，不会凭空加产品贸易分）：") || null;
      payload.shipment_date = prompt("Shipment date（原始装运日期 YYYY-MM-DD；不完整则仅作线索）：") || null;
      payload.source_country = prompt("Source country / 供应来源国（仅记录，不等于装货国）：") || null;
      payload.buyer_name = prompt("原始记录中的买方公司全名：") || null;
      payload.buyer_domain = prompt("已核实的买方官网域名（缺失则仅作线索）：") || null;
      payload.direction = prompt("贸易方向（import / export）：") || null;
      payload.loading_port = prompt("原始装货港（如 Qingdao，不猜测）：") || null;
      payload.loading_country = prompt("原始装货国（可留空，不猜测）：") || null;
      payload.record_ref = prompt("原始交易行 / 提单 / 数据集行唯一引用：") || null;
      payload.access_basis = prompt("来源使用依据（public_original / licensed_authorized，未知则留空）：") || null;
      payload.access_authorized = !!payload.access_basis && confirm("确认有权使用这条原始记录，且以上字段来自该记录。取消将仅保存为待核线索。");
      payload.notes = note || null;
    }
    try {
      const saved = await post("/api/prospects/" + b.dataset.id + "/evidence", payload);
      if ((saved.warnings || []).length) toast("证据已保存；" + saved.warnings.join("；"), "warn");
      else toast("证据已保存", "ok"); await renderProspects();
    } catch (e) { toast("保存证据失败：" + e.message, "bad"); }
  }));
  $$(".prospect-hold", body).forEach((b) => b.addEventListener("click", async () => {
    try {
      const r = await post("/api/prospects/" + b.dataset.id + "/defer", {days:30, reason:"人工暂缓"});
      toast("已暂缓至 " + String(r.next_contact_review_at || "").slice(0,10), "ok");
      await renderProspects();
    }
    catch (e) { toast("操作失败：" + e.message, "bad"); }
  }));
  $$(".prospect-reject", body).forEach((b) => b.addEventListener("click", async () => {
    if (!confirm("确认拒绝这个候选？")) return;
    try { await post("/api/prospects/" + b.dataset.id + "/reject", {}); toast("已拒绝", "ok"); await renderProspects(); }
    catch (e) { toast("操作失败：" + e.message, "bad"); }
  }));
  resumeDiscoveryIfNeeded();
  loadDiscoverySourceRoi();
  loadSourceQualityDashboard();
  loadAq03ConversionDashboard();
  const aq03Date = $("#aq03ConversionDate");
  if (aq03Date) aq03Date.onchange = () => loadAq03ConversionDashboard();
  loadTradeDataDecision();
  loadStrategyProgress();
}

let discoveryPollTimer = null;
let watchedDiscoveryRunId = null;
let discoveryCompletionNotified = null;

function discoveryProgressText(run) {
  const p = run.progress || {};
  const done = p.processed_queries || p.next_query_index || 0;
  const total = p.total_queries || (run.queries || []).length || 0;
  const candidates = run.new_candidates ?? 0;
  const qualified = run.qualified_candidates ?? 0;
  return run.id + " · " + done + "/" + total + " · 新候选 " + candidates + " · qualified " + qualified;
}

function discoveryRunCountry(run) {
  return ((run && run.country_scope) || []).join(", ") || "未指定国家";
}

function discoveryRunProducts(run) {
  const items = (run && run.product_scope) || [];
  if (items.length <= 3) return items.join(" + ") || "未指定产品";
  return items.slice(0, 3).join(" + ") + " +" + (items.length - 3);
}

function renderDiscoveryTaskQueue(runs) {
  const box = $("#discoveryTaskQueue");
  if (!box) return;
  const active = (runs || []).filter((r) => r.status === "running" || r.status === "pending")
    .sort((a, b) => {
      if (a.status !== b.status) return a.status === "running" ? -1 : 1;
      return String(a.started_at || "").localeCompare(String(b.started_at || ""));
    });
  if (active.length < 2) {
    box.hidden = true;
    box.innerHTML = "";
    return;
  }

  const runningCount = active.filter((r) => r.status === "running").length;
  const pendingCount = active.filter((r) => r.status === "pending").length;
  box.hidden = false;
  box.innerHTML =
    '<div class="discovery-task-queue-head">' +
      '<b>服务器任务队列</b>' +
      '<span class="discovery-task-queue-counts">运行中 ' + runningCount + ' · 排队 ' + pendingCount + ' · 点击任务切换查看</span>' +
    '</div>' +
    '<div class="discovery-task-grid">' +
    active.map((run) => {
      const p = run.progress || {};
      const s = run.summary || {};
      const done = p.processed_queries || p.next_query_index || 0;
      const total = p.total_queries || (run.queries || []).length || 0;
      const selected = run.id === (watchedDiscoveryRunId || latestDiscoveryRunId);
      const statusText = run.status === "running" ? "运行中" : "排队中";
      return '<button type="button" class="discovery-task-card ' + esc(run.status) + (selected ? ' selected' : '') + '" data-discovery-run-id="' + esc(run.id) + '">' +
        '<div class="discovery-task-top"><span class="discovery-task-id">' + esc(run.id) + '</span><span class="discovery-task-status">' + statusText + '</span></div>' +
        '<div class="discovery-task-country">' + esc(discoveryRunCountry(run)) + '</div>' +
        '<div class="discovery-task-products">' + esc(discoveryRunProducts(run)) + '</div>' +
        '<div class="discovery-task-progress">' +
          '<span>进度 <strong>' + done + '/' + total + '</strong></span>' +
          '<span>新候选 <strong>' + (s.new_candidates ?? run.new_candidates ?? 0) + '</strong></span>' +
          '<span>qualified <strong>' + (s.qualified_created ?? run.qualified_candidates ?? 0) + '</strong></span>' +
        '</div>' +
      '</button>';
    }).join("") +
    '</div>';

  box.querySelectorAll("[data-discovery-run-id]").forEach((btn) => {
    btn.addEventListener("click", () => {
      $("#prospectRunScope").value = "current";
      watchDiscoveryRun(btn.dataset.discoveryRunId);
    });
  });
}

function stopDiscoveryPolling() {
  if (discoveryPollTimer) clearTimeout(discoveryPollTimer);
  discoveryPollTimer = null;
}

async function pollDiscoveryRun(runId) {
  if (watchedDiscoveryRunId !== runId) return;
  stopDiscoveryPolling();
  const status = $("#discoveryRunStatus");
  try {
    const d = await api("/api/discovery/runs?limit=100");
    if (watchedDiscoveryRunId !== runId) return;
    const runs = d.items || [];
    const active = runs.filter((r) => r.status === "running" || r.status === "pending");
    renderDiscoveryTaskQueue(active);

    let run = runs.find((r) => r.id === runId);
    if (!run) run = active.find((r) => r.status === "running") || active[0] || runs[0];
    if (!run) {
      watchedDiscoveryRunId = null;
      renderDiscoveryTaskQueue([]);
      status.textContent = "尚未启动";
      return;
    }

    if (run.status !== "running" && run.status !== "pending" && active.length) {
      run = active.find((r) => r.status === "running") || active[0];
      watchedDiscoveryRunId = run.id;
      renderDiscoveryTaskQueue(active);
    }

    latestDiscoveryRunId = run.id;
    latestDiscoveryRun = run;
    renderDiscoveryRunSummary(run);

    if (active.length) {
      const runningCount = active.filter((r) => r.status === "running").length;
      const pendingCount = active.filter((r) => r.status === "pending").length;
      status.textContent = "服务器后台运行中 · 运行 " + runningCount + " / 排队 " + pendingCount + " · 当前查看 " + discoveryProgressText(run) + " · 可刷新或离线";
      await renderProspects();
      discoveryPollTimer = setTimeout(() => pollDiscoveryRun(watchedDiscoveryRunId || run.id), 2000);
      return;
    }

    watchedDiscoveryRunId = null;
    renderDiscoveryTaskQueue([]);
    if (run.status === "completed") {
      status.textContent = "已完成 · " + discoveryProgressText(run);
      sourceQualityLoadedAt = 0;
      await renderProspects();
      if (discoveryCompletionNotified !== run.id) {
        discoveryCompletionNotified = run.id;
        toast("Discovery Run 完成：" + (run.new_candidates || 0) + " 个新候选", "ok");
      }
    } else {
      status.textContent = "服务器任务 " + (run.status || "未知") + " · " + discoveryProgressText(run) + (run.error ? " · " + run.error : "");
      await renderProspects();
    }
  } catch (e) {
    status.textContent = "连接暂时中断 · " + runId + " · 服务器任务不受影响，重新联网后自动恢复查看";
    discoveryPollTimer = setTimeout(() => pollDiscoveryRun(watchedDiscoveryRunId || runId), 3000);
  }
}

function watchDiscoveryRun(runId) {
  watchedDiscoveryRunId = runId;
  pollDiscoveryRun(runId);
}

async function resumeDiscoveryIfNeeded() {
  try {
    const d = await api("/api/discovery/runs?limit=100");
    const runs = d.items || [];
    const active = runs.filter((r) => r.status === "running" || r.status === "pending");
    renderDiscoveryTaskQueue(active);
    if (!active.length) {
      if (runs[0]) {
        latestDiscoveryRunId = runs[0].id;
        latestDiscoveryRun = runs[0];
        renderDiscoveryRunSummary(runs[0]);
        $("#discoveryRunStatus").textContent =
          (runs[0].status === "completed" ? "已完成 · " : (runs[0].status || "未知") + " · ") +
          discoveryProgressText(runs[0]);
      }
      return;
    }

    let run = active.find((r) => r.id === watchedDiscoveryRunId);
    if (!run) run = active.find((r) => r.status === "running") || active[0];
    latestDiscoveryRunId = run.id;
    latestDiscoveryRun = run;
    renderDiscoveryRunSummary(run);
    const runningCount = active.filter((r) => r.status === "running").length;
    const pendingCount = active.filter((r) => r.status === "pending").length;
    $("#discoveryRunStatus").textContent = "服务器后台运行中 · 运行 " + runningCount + " / 排队 " + pendingCount + " · 当前查看 " + discoveryProgressText(run) + " · 可刷新或离线";
    if (watchedDiscoveryRunId !== run.id) watchDiscoveryRun(run.id);
  } catch (_) {}
}
let hunterQuotaState = null;
function getSelectedHunterMultiCountries() {
  const box = $("#hunterMultiCountryBox");
  if (!box) return [];
  return Array.from(box.querySelectorAll("input[name='hunterMultiCountry']:checked"))
    .map((el) => String(el.value || "").trim())
    .filter(Boolean);
}
function buildDefaultHunterQueryText() {
  const industries = Array.isArray(hunterQuotaState?.industries) ? hunterQuotaState.industries : [];
  const regions = Array.isArray(hunterQuotaState?.region_groups) ? hunterQuotaState.region_groups : [];
  const indId = ($("#hunterDiscoverIndustry")?.value || "masterbatch_compounding").trim();
  const indObj = industries.find((x) => x.id === indId);
  const basePhrase = indObj?.en_phrase || "Plastic masterbatch, polymer compounding and plastic additives manufacturers";

  const multi = getSelectedHunterMultiCountries();
  let locPhrase = "";
  if (multi.length) {
    if (multi.length === 1) locPhrase = multi[0];
    else if (multi.length === 2) locPhrase = `${multi[0]} and ${multi[1]}`;
    else locPhrase = `${multi.slice(0, -1).join(", ")}, and ${multi[multi.length - 1]}`;
  } else {
    const cVal = ($("#hunterDiscoverCountry")?.value || "").trim();
    if (cVal.startsWith("region:")) {
      const rg = regions.find((x) => x.id === cVal);
      locPhrase = rg?.query_location || "";
    } else if (cVal) {
      locPhrase = cVal;
    }
  }
  return locPhrase ? `${basePhrase} in ${locPhrase}` : basePhrase;
}
function syncDefaultHunterQuery(force = false) {
  const qInp = $("#hunterDiscoverQuery");
  if (!qInp) return;
  if (force || qInp.dataset.autoFilled === "1" || !qInp.value.trim()) {
    qInp.value = buildDefaultHunterQueryText();
    qInp.dataset.autoFilled = "1";
  }
}
function updateHunterMultiCountryBtnLabel() {
  const btn = $("#btnToggleHunterMultiCountry");
  if (!btn) return;
  const picked = getSelectedHunterMultiCountries();
  btn.textContent = picked.length ? `已多选 ${picked.length} 国` : "多国勾选";
  syncDefaultHunterQuery(false);
}
function renderHunterQuota(data) {
  hunterQuotaState = data || null;
  const badge = $("#hunterPlanBadge");
  const bar = $("#hunterQuotaBar");
  const presetRow = $("#hunterPresetRow");
  const cSel = $("#hunterDiscoverCountry");
  const indSel = $("#hunterDiscoverIndustry");
  const multiBox = $("#hunterMultiCountryBox");
  const btn = $("#btnRunHunterDiscover");

  // 额度：能获取到官方实时额度才展示，获取不到则直接隐藏，不显示报错或占位
  const canShowQuota = Boolean(data && data.configured && data.quota_available);
  if (badge) {
    if (canShowQuota) {
      const reset = data.reset_date ? ` · 重置日 ${data.reset_date}` : "";
      badge.textContent = `套餐：${data.plan_name || "Free"}${reset}`;
      badge.style.display = "";
    } else {
      badge.textContent = "";
      badge.style.display = "none";
    }
  }
  if (bar) {
    if (canShowQuota) {
      const ai = data.discover_ai || {};
      const cr = data.credits || {};
      const ef = data.email_finder_searches || {};
      const aiRemain = Number(ai.remaining ?? 0);
      const aiColor = aiRemain <= 3 ? "color:#c9382b;font-weight:600" : "color:#137333;font-weight:600";
      const crRemain = Number(cr.remaining ?? 0);
      const crColor = crRemain <= 5 ? "color:#c9382b;font-weight:600" : "color:#137333;font-weight:600";
      bar.innerHTML = `
        <span class="pill" style="background:#f3f7ff;border:1px solid #d2e3fc">
          <b>Discover AI 潜客搜索</b>：剩余 <span style="${aiColor}">${esc(ai.remaining ?? 0)}</span> / ${esc(ai.available ?? 30)} 次（CRM 本月已用 ${esc(ai.used ?? 0)} 次）
        </span>
        <span class="pill" style="background:#f3faf5;border:1px solid #ccebd7">
          <b>邮箱查寻 Credits</b>：剩余 <span style="${crColor}">${esc(cr.remaining ?? 0)}</span> / ${esc(cr.available ?? 0)}（已用 ${esc(cr.used ?? 0)} · 今日CRM自动补邮 ${esc(ef.crm_daily_used ?? 0)}/${esc(ef.crm_daily_cap ?? 15)}）
        </span>
      `;
      bar.style.display = "";
      if (btn) btn.disabled = aiRemain <= 0;
    } else {
      bar.innerHTML = "";
      bar.style.display = "none";
      if (btn) btn.disabled = Boolean(data && data.configured === false);
    }
  }

  // 动态同步 CRM 启用的国家列表 + 多国区域组合
  if (cSel && data && (Array.isArray(data.region_groups) || Array.isArray(data.countries))) {
    const prevVal = cSel.value;
    const regions = Array.isArray(data.region_groups) ? data.region_groups : [];
    const countries = Array.isArray(data.countries) ? data.countries : [];
    const highCountries = countries.filter((c) => c.priority === "high");
    const otherCountries = countries.filter((c) => c.priority !== "high");
    let html = "";
    if (regions.length) {
      html += `<optgroup label="多国 / 区域组合">` + regions.map((rg) =>
        `<option value="${esc(rg.id)}">${esc(rg.label)}</option>`
      ).join("") + `</optgroup>`;
    }
    if (highCountries.length) {
      html += `<optgroup label="重点开发国家（${highCountries.length}国）">` + highCountries.map((c) =>
        `<option value="${esc(c.country)}">${esc(c.label)}</option>`
      ).join("") + `</optgroup>`;
    }
    if (otherCountries.length) {
      html += `<optgroup label="其他已启用国家（${otherCountries.length}国）">` + otherCountries.map((c) =>
        `<option value="${esc(c.country)}">${esc(c.label)}</option>`
      ).join("") + `</optgroup>`;
    }
    if (html) {
      cSel.innerHTML = html;
      if (prevVal && Array.from(cSel.options).some((o) => o.value === prevVal)) {
        cSel.value = prevVal;
      }
    }
  }

  // 多国自由勾选区（同步自 CRM 全部已启用国家）
  if (multiBox && data && Array.isArray(data.countries) && data.countries.length && !multiBox.dataset.rendered) {
    multiBox.dataset.rendered = "1";
    const chips = data.countries.map((c) =>
      `<label style="display:inline-flex;align-items:center;gap:4px;margin:2px 8px 2px 0;cursor:pointer">
        <input type="checkbox" name="hunterMultiCountry" value="${esc(c.country)}" />
        <span>${esc(c.label)}</span>
      </label>`
    ).join("");
    multiBox.innerHTML = `
      <div class="row-flex" style="justify-content:space-between;align-items:center;margin-bottom:6px">
        <span class="faint">自由勾选多个国家一次挖掘（勾选后优先生效；共 ${data.countries.length} 个 CRM 已启用国家，俄/伊及低优南亚已排除）：</span>
        <button type="button" class="mini ghost" id="btnClearHunterMultiCountry">清空勾选</button>
      </div>
      <div>${chips}</div>
    `;
    multiBox.querySelectorAll("input[name='hunterMultiCountry']").forEach((el) => {
      el.addEventListener("change", updateHunterMultiCountryBtnLabel);
    });
    multiBox.querySelector("#btnClearHunterMultiCountry")?.addEventListener("click", () => {
      multiBox.querySelectorAll("input[name='hunterMultiCountry']:checked").forEach((el) => { el.checked = false; });
      updateHunterMultiCountryBtnLabel();
    });
  }

  // 动态同步行业下拉
  if (indSel && data && Array.isArray(data.industries) && data.industries.length && !indSel.dataset.rendered) {
    indSel.dataset.rendered = "1";
    const prevInd = indSel.value;
    indSel.innerHTML = data.industries.map((ind) =>
      `<option value="${esc(ind.id)}">${esc(ind.label)}</option>`
    ).join("");
    if (prevInd && Array.from(indSel.options).some((o) => o.value === prevInd)) indSel.value = prevInd;
  }

  // 快捷模板按钮
  if (presetRow && data && Array.isArray(data.presets) && data.presets.length) {
    presetRow.style.display = "";
    presetRow.innerHTML = `<span class="faint">一键快捷模板：</span>` + data.presets.map((p, idx) =>
      `<button type="button" class="mini ghost" data-hunter-preset="${idx}">${esc(p.label)}</button>`
    ).join("");
    presetRow.querySelectorAll("[data-hunter-preset]").forEach((b) => {
      b.addEventListener("click", () => {
        const p = data.presets[Number(b.dataset.hunterPreset)];
        if (!p) return;
        // 清空多国手选，切换至模板对应国家/区域与行业
        $("#hunterMultiCountryBox")?.querySelectorAll("input[name='hunterMultiCountry']:checked").forEach((el) => { el.checked = false; });
        updateHunterMultiCountryBtnLabel();
        if (cSel && p.country) cSel.value = p.country;
        if (indSel && p.industry) indSel.value = p.industry;
        const qInp = $("#hunterDiscoverQuery");
        if (qInp) {
          qInp.value = p.query || "";
          qInp.dataset.autoFilled = "1";
        }
      });
    });
  }
  syncDefaultHunterQuery(false);

  const resultEl = $("#hunterDiscoverResult");
  if (resultEl && !resultEl.dataset.hasFreshRun && data && Array.isArray(data.recent_runs) && data.recent_runs.length) {
    resultEl.innerHTML = `<div class="faint" style="font-size:12px">最近 Hunter AI 挖掘记录：` +
      data.recent_runs.slice(0, 4).map((r) =>
        `<span style="margin-right:10px">${esc(r.id)} ${esc(r.country || "多国")}（返回${esc(r.found_companies)}/新增<b>${esc(r.new_candidates)}</b>）</span>`
      ).join("") + `</div>`;
  }
}
async function loadHunterQuota(forceRefresh = false) {
  try {
    const data = await api("/api/discovery/hunter/quota" + (forceRefresh ? "?refresh=1" : ""));
    renderHunterQuota(data);
  } catch (e) {
    // 获取不到额度则静默隐藏额度栏，不展示报错占位
    const badge = $("#hunterPlanBadge");
    const bar = $("#hunterQuotaBar");
    if (badge) { badge.textContent = ""; badge.style.display = "none"; }
    if (bar) { bar.innerHTML = ""; bar.style.display = "none"; }
  }
}
async function runHunterDomainSearch(domain, { customerId = null, candidateId = null } = {}, btnEl = null, { reloadCustomerDetail = false, resultSlot = null } = {}) {
  const cleanDom = String(domain || "").trim();
  if (!cleanDom) { toast("缺少公司域名，无法拉取 Hunter 联系人", "bad"); return; }
  const origText = btnEl ? btnEl.textContent : "";
  if (btnEl) { btnEl.disabled = true; btnEl.textContent = "拉取中…"; }
  try {
    const r = await post("/api/discovery/hunter/domain-search", {
      domain: cleanDom,
      customer_id: customerId || null,
      candidate_id: candidateId || null,
      limit: 10,
    });
    if (r.quota) renderHunterQuota(r.quota);
    const added = Array.isArray(r.added_contacts) ? r.added_contacts : [];
    const updated = Array.isArray(r.updated_contacts) ? r.updated_contacts : [];
    const skipped = Array.isArray(r.skipped_existing_contacts) ? r.skipped_existing_contacts : [];
    const summaryText = `新增 ${added.length} 位 · 补充 ${updated.length} 位 · 已有跳过 ${skipped.length} 位`;
    toast(`Hunter 补联系人完成（${cleanDom}）：${summaryText}`, "ok");
    if (btnEl) {
      btnEl.textContent = `已完成（+${added.length}/补${updated.length}）`;
    }
    if (resultSlot) {
      const lines = [...added, ...updated].slice(0, 6).map((ct) =>
        `<span style="display:inline-block;margin-right:10px">${esc(ct.name || "-")} ${ct.role ? "(" + esc(ct.role) + ")" : ""} &lt;${esc(ct.email)}&gt;${ct.promoted ? " ✅已升级主联系人" : ""}</span>`
      ).join("");
      resultSlot.innerHTML = lines
        ? `<div style="margin-top:3px;color:#137333;font-size:11px">已入库：${lines}</div>`
        : `<div class="faint" style="margin-top:3px;font-size:11px">Hunter 返回 ${esc(r.returned_emails || 0)} 条，均已存在或未通过校验（${esc(summaryText)}）。</div>`;
    }
    if (reloadCustomerDetail && customerId) {
      await loadCustomer(customerId);
    }
  } catch (e) {
    toast("Hunter 拉取联系人失败：" + (e.message || e), "bad");
    if (btnEl) { btnEl.disabled = false; btnEl.textContent = origText || "拉取联系人 (1 Credit)"; }
  }
}
async function runHunterDiscoverAi() {
  const query = ($("#hunterDiscoverQuery")?.value || "").trim();
  const multiCountries = getSelectedHunterMultiCountries();
  const country = multiCountries.length ? "" : ($("#hunterDiscoverCountry")?.value || "").trim();
  const industry = ($("#hunterDiscoverIndustry")?.value || "").trim();
  const limit = Number($("#hunterDiscoverLimit")?.value || 25);
  const btn = $("#btnRunHunterDiscover");
  const status = $("#hunterDiscoverStatus");
  const resultEl = $("#hunterDiscoverResult");
  if (btn) { btn.disabled = true; btn.textContent = "Hunter AI 挖掘中…"; }
  if (status) status.textContent = "正在调用 Hunter Discover AI 并去重入库…";
  try {
    const r = await post("/api/discovery/hunter/discover", {
      query,
      country: country || null,
      countries: multiCountries.length ? multiCountries : null,
      industry: industry || null,
      limit,
    });
    if (r.quota) renderHunterQuota(r.quota);
    const existingCusts = Array.isArray(r.existing_customer_matches) ? r.existing_customer_matches : [];
    const existingCands = Array.isArray(r.existing_candidate_matches) ? r.existing_candidate_matches : [];
    if (status) {
      status.textContent = `完成 ${r.run_id}：返回 ${r.found_companies} 家，新增潜客 ${r.new_candidates} 家，命中 CRM 已有客户 ${existingCusts.length} 家（已 0 消耗补充线索）、已有潜客 ${existingCands.length} 家`;
    }
    if (resultEl) {
      resultEl.dataset.hasFreshRun = "1";
      const newRows = (r.items || []).slice(0, 15).map((item, idx) => {
        const ec = item.emails_count || {};
        const enrichBtn = (ec.total || 0) > 0
          ? `<button type="button" class="mini ghost" data-hunter-ds-btn="cand-${idx}" data-domain="${esc(item.domain)}" data-candidate-id="${esc(item.id)}" style="margin-left:6px">拉取联系人 (1 Credit)</button>`
          : "";
        return `<div style="padding:5px 0;border-bottom:1px solid #eee;font-size:12px">
          <b>${esc(item.company_name)}</b> (${esc(item.domain)}) · ${esc(item.country || "待官网确认")} ·
          Hunter 邮箱：个人 <b>${esc(ec.personal || 0)}</b> / 通用 ${esc(ec.generic || 0)} · <code>${esc(item.id)}</code>${enrichBtn}
          <div data-hunter-ds-slot="cand-${idx}"></div>
        </div>`;
      }).join("");

      const custRows = existingCusts.slice(0, 12).map((item, idx) => {
        const ec = item.emails_count || {};
        const tag = item.needs_personal_email
          ? `<span class="pill" style="background:#fff4e5;color:#b25e09;border:1px solid #f7d7a8">CRM 缺个人邮箱</span>`
          : `<span class="faint">已有 ${esc(item.contact_count || 0)} 位联系人</span>`;
        const enrichBtn = (ec.total || 0) > 0
          ? `<button type="button" class="mini ghost" data-hunter-ds-btn="cust-${idx}" data-domain="${esc(item.domain)}" data-customer-id="${esc(item.customer_id)}" style="margin-left:6px">补新联系人 (1 Credit)</button>`
          : "";
        return `<div style="padding:5px 0;border-bottom:1px solid #eee;font-size:12px">
          <b>${esc(item.company_name)}</b> (${esc(item.domain)}) · <code>${esc(item.customer_id)}</code> · ${tag} ·
          Hunter 邮箱：个人 <b>${esc(ec.personal || 0)}</b> / 通用 ${esc(ec.generic || 0)}${enrichBtn}
          <div data-hunter-ds-slot="cust-${idx}"></div>
        </div>`;
      }).join("");

      const candRows = existingCands.slice(0, 8).map((item, idx) => {
        const ec = item.emails_count || {};
        const enrichBtn = (ec.total || 0) > 0
          ? `<button type="button" class="mini ghost" data-hunter-ds-btn="excand-${idx}" data-domain="${esc(item.domain)}" data-candidate-id="${esc(item.candidate_id)}" style="margin-left:6px">拉取联系人 (1 Credit)</button>`
          : "";
        return `<div style="padding:4px 0;border-bottom:1px solid #eee;font-size:12px">
          <b>${esc(item.company_name)}</b> (${esc(item.domain)}) · <code>${esc(item.candidate_id)}</code> ·
          Hunter 邮箱：个人 <b>${esc(ec.personal || 0)}</b> / 通用 ${esc(ec.generic || 0)}${enrichBtn}
          <div data-hunter-ds-slot="excand-${idx}"></div>
        </div>`;
      }).join("");

      let blocks = `<div class="faint" style="font-size:11px;margin:4px 0">实际发往 Hunter AI 检索词：${esc(r.query || "")}</div>`;
      if (newRows) {
        blocks += `<div style="margin-top:6px;padding:8px 10px;background:#fafcff;border:1px solid #dde8fb;border-radius:6px">
          <div style="font-size:12px;margin-bottom:4px"><b>本次新增潜客（前 ${Math.min(15, (r.items || []).length)} 家，已入潜客池待深研）</b></div>${newRows}
        </div>`;
      }
      if (custRows) {
        blocks += `<div style="margin-top:6px;padding:8px 10px;background:#fffcf5;border:1px solid #f0e2c2;border-radius:6px">
          <div style="font-size:12px;margin-bottom:4px"><b>命中 CRM 已有客户（${existingCusts.length} 家 · 已 0 消耗记录邮箱覆盖线索，可按需一键补新联系人并自动去重）</b></div>${custRows}
        </div>`;
      }
      if (candRows) {
        blocks += `<div style="margin-top:6px;padding:8px 10px;background:#f8fafc;border:1px solid #e2e8f0;border-radius:6px">
          <div style="font-size:12px;margin-bottom:4px"><b>命中已有潜客（${existingCands.length} 家 · 已自动同步升级评分与证据）</b></div>${candRows}
        </div>`;
      }
      if (!newRows && !custRows && !candRows) {
        blocks += `<div class="faint" style="font-size:12px">本次返回的 ${esc(r.found_companies)} 家未命中可入库的新目标。</div>`;
      }
      resultEl.innerHTML = blocks;
      resultEl.querySelectorAll("[data-hunter-ds-btn]").forEach((b) => {
        b.addEventListener("click", () => {
          const key = b.dataset.hunterDsBtn;
          const slot = resultEl.querySelector(`[data-hunter-ds-slot="${key}"]`);
          runHunterDomainSearch(
            b.dataset.domain,
            { customerId: b.dataset.customerId || null, candidateId: b.dataset.candidateId || null },
            b,
            { resultSlot: slot }
          );
        });
      });
    }
    toast(`Hunter AI 挖掘完成：新增 ${r.new_candidates} 家潜客，命中已有客户 ${existingCusts.length} 家`, "ok");
    await renderProspects();
  } catch (e) {
    if (status) status.textContent = "挖掘失败：" + (e.message || e);
    toast("Hunter AI 挖掘失败：" + (e.message || e), "bad");
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = "Hunter AI 挖掘潜客"; }
  }
}

async function startDiscovery() {
  const products = Array.from($("#prospectProducts").selectedOptions).map((o) => o.value);
  const country = $("#prospectCountry").value;
  if (!products.length) { toast("至少选择一个产品", "bad"); return; }
  const btn = $("#btnStartDiscovery"), status = $("#discoveryRunStatus");
  btn.disabled = true;
  const originalBtnText = btn.textContent;
  btn.textContent = "启动中…";
  status.textContent = "正在创建 Discovery Run…";
  try {
    const r = await post("/api/discovery/runs", { product_codes: products, country });
    latestDiscoveryRunId = r.run.id;
    latestDiscoveryRun = r.run;
    $("#prospectRunScope").value = "current";
    renderDiscoveryRunSummary(r.run);
    status.textContent = "已提交服务器后台运行 · " + discoveryProgressText(r.run) + " · 可刷新或离线";
    toast("Discovery 已提交服务器：" + r.run.id, "ok");
    btn.disabled = false;
    btn.textContent = originalBtnText || "开始发现";
    watchDiscoveryRun(r.run.id);
  } catch (e) {
    status.textContent = "创建失败：" + e.message; toast("Discovery 创建失败：" + e.message, "bad");
    btn.disabled = false;
    btn.textContent = originalBtnText || "开始发现";
  }
}

function bind() {
  let timer, prospectTimer;
  initTheme();
  initWebPush();
  $("#btnProspectDiagnostics")?.addEventListener("click",renderProspectAcquisitionDiagnostics);
  $("#refreshApp")?.addEventListener("click", hardRefreshApp);
  $("#knowledgeSearchBtn")?.addEventListener("click", searchKnowledge);
  $("#knowledgeQ")?.addEventListener("input", () => {
    clearTimeout(window.knowledgeQueryTimer);
    window.knowledgeQueryTimer = setTimeout(searchKnowledge, 300);
  });
  $("#knowledgeQ")?.addEventListener("keydown", (event) => {
    if (event.key === "Enter") {
      event.preventDefault();
      clearTimeout(window.knowledgeQueryTimer);
      searchKnowledge();
    }
  });
  $("#knowledgeResults")?.addEventListener("click", (event) => {
    const target = event.target.closest("[data-legacy-customer-id]");
    if (target) showKnowledgeCustomer(target.dataset.legacyCustomerId);
  });
  $("#crmRunToggle")?.addEventListener("click", toggleCrmRuntime);
  $$(".tab").forEach((b) => b.addEventListener("click", () => setView(b.dataset.view)));
  $$(".subtab").forEach((b) => b.addEventListener("click", () => renderTool(b.dataset.tool)));
  $("#q").addEventListener("input", () => { clearTimeout(timer); timer = setTimeout(loadList, 250); });
  $("#btnNewCustomer").addEventListener("click", openCustomerForm);
  $("#btnCustomerIntakeGuide")?.addEventListener("click", () => openCustomerIntakeGuide("overview"));
  $("#btnStartDiscovery").addEventListener("click", startDiscovery);
  $("#btnRefreshHunterQuota")?.addEventListener("click", () => loadHunterQuota(true));
  $("#btnRunHunterDiscover")?.addEventListener("click", runHunterDiscoverAi);
  $("#btnToggleHunterMultiCountry")?.addEventListener("click", () => {
    const box = $("#hunterMultiCountryBox");
    if (box) box.style.display = box.style.display === "none" ? "" : "none";
  });
  $("#hunterDiscoverCountry")?.addEventListener("change", () => syncDefaultHunterQuery(false));
  $("#hunterDiscoverIndustry")?.addEventListener("change", () => syncDefaultHunterQuery(false));
  $("#hunterDiscoverQuery")?.addEventListener("input", (e) => {
    e.currentTarget.dataset.autoFilled = e.currentTarget.value.trim() ? "0" : "1";
  });
  $("#btnResetHunterDefaultQuery")?.addEventListener("click", () => syncDefaultHunterQuery(true));
  $("#discoverySettingsPanel")?.addEventListener("toggle",e=>{if(e.currentTarget.open)loadDiscoverySettings();});
  $("#prospectBuyerFitFilter")?.addEventListener("change", renderProspects);
  $("#prospectWorkView")?.addEventListener("change", renderProspects);
  $$("[data-prospect-view]").forEach((b) => b.addEventListener("click", async () => {
    const target = b.dataset.prospectView || "priority";
    const hidden = $("#prospectWorkView");
    if (hidden) hidden.value = target;
    await renderProspects();
  }));
  $("#prospectQ")?.addEventListener("input", () => { clearTimeout(prospectTimer); prospectTimer = setTimeout(renderProspects, 250); });
  $("#prospectSourceFilter")?.addEventListener("change", renderProspects);
  $("#prospectCountry")?.addEventListener("change", async()=>{await loadDiscoveryMarketReference();await loadDiscoverySourceRoi();await loadTradeDataDecision();await loadStrategyProgress();});
  $("#prospectProducts")?.addEventListener("change", async()=>{await loadDiscoveryMarketReference();await loadDiscoverySourceRoi();await loadTradeDataDecision();await loadStrategyProgress();});
  $("#prospectRunScope")?.addEventListener("change", renderProspects);
  $$("#discoveryResultsPanel [data-discovery-results-mode]").forEach((b) => b.addEventListener("click", async () => {
    setDiscoveryResultsMode(b.dataset.discoveryResultsMode);
    await loadDiscoveryResults(true);
  }));
  $$("#discoveryAchievementFilters [data-discovery-achievement-view]").forEach((b) => b.addEventListener("click", async () => {
    setDiscoveryAchievementView(b.dataset.discoveryAchievementView);
    await loadDiscoveryResults(true);
  }));
  ["#priority", "#stage", "#excluded", "#order"].forEach((s) =>
    $(s).addEventListener("change", loadList));
  $("#sq").addEventListener("input", () => { clearTimeout(searchTimer); searchTimer = setTimeout(runSearch, 300); });
  // 长消息「查看详细」→ 弹框看全文（事件委托，详情重渲染后依然有效）
  $("#detail").addEventListener("click", (ev) => {
    const b = ev.target.closest("[data-detail]");
    if (b) { ev.preventDefault(); ev.stopPropagation(); openDetailModal(b.dataset.detail, b); }
  });
  // The shared close policy protects every existing and future modal.
  installExplicitModalClosePolicy();
  document.addEventListener("click", (event) => {
    const button = event.target.closest("[data-ai-clarification-open],[data-ai-clarification-task],[data-ai-clarification-customer]");
    if (!button) return;
    event.preventDefault(); event.stopPropagation();
    openAiClarificationDialog({
      id: button.dataset.aiClarificationOpen || "",
      taskId: button.dataset.aiClarificationTask || "",
      customerId: button.dataset.aiClarificationCustomer || "",
    }).catch(error => toast("打开 AI 问题失败：" + (error?.message || error), "bad"));
  });
  window.addEventListener("popstate", () => restoreRoute());
  window.addEventListener("hashchange", () => {
    if (routeParams().get("view")) return;
    restoreRoute();
  });
}

async function showSignedEmployeeAiDraftReadiness() {
  // M718: the same Today hierarchy serves Alex and Iris. Employee-only
  // onboarding diagnostics belong in Tools, not above the Today metrics.
  const anchor = $("#toolsBody");
  if (!anchor) return;
  let host = $("#signedEmployeeAiDraftReadiness");
  if (!host) {
    host = document.createElement("details");
    host.className = "card";
    host.id = "signedEmployeeAiDraftReadiness";
    anchor.parentNode.insertBefore(host, anchor.nextSibling);
  }
  try {
    const state = await api("/api/employee-workspace/ai-draft-readiness", { cache: "no-store" });
    const pending = Number(state.my_outbox?.awaiting_approval || 0);
    const unresolved = (state.steps || []).filter(x => !x.done);
    const primary = unresolved.find(x => x.code === "signature") ||
      unresolved.find(x => x.code === "customers") ||
      unresolved.find(x => x.code === "mailbox") || unresolved[0];
    host.innerHTML = `<summary><b>我的 AI 开发信 · 账号准备状态</b> <span class="faint">展开查看</span></summary>
      <div class="faint">本人负责客户 ${Number(state.customers_assigned || 0)} 家 ·
        可能到期任务 ${Number(state.potential_due_ai_tasks || 0)} 项 ·
        本人待审 ${pending} 封</div>
      <div style="margin-top:6px">${esc(state.ai_draft_prerequisites_ready
        ? "AI 草稿技术条件已齐备，仍需符合实际客户与任务门禁。"
        : "AI 草稿尚有必要准备事项，系统不会借用 Alex 的邮箱。")}</div>
      ${state.onboarding?.scope === "authenticated_employee_only" ?
        `<div class="faint">接入状态：客户业务可用 · AI 草稿技术${state.onboarding.ai_draft_technical_ready ? "就绪" : "待配置"} ·
         独立收件${state.onboarding.inbound_readonly_connected ? "已连接" : "未连接"} ·
         WhatsApp ${state.onboarding.whatsapp_identity_connected ? "已连接" : "未配对"} ·
         Agent API ${state.onboarding.direct_api_token_configured ? "已配置" : "未配置"}</div>
         <div class="faint">客户归属 ${Number(state.onboarding.ownership?.total || 0)} 家 ·
          可开发 ${Number(state.onboarding.ownership?.development_eligible || 0)} 家 ·
          未进入开发池 ${Number(state.onboarding.ownership?.held_outside_development || 0)} 家
          （待背调 ${Number(state.onboarding.ownership?.pending_background_check || 0)} 家）</div>` : ""}
      ${unresolved.slice(0,3).map(x => `<div class="faint">○ ${esc(x.label)}：${esc(x.detail)}</div>`).join("")}
      <div class="faint" style="margin-top:4px">邮件审批与发送以本人邮箱的实际权限和正式发送门禁为准，不会自动发送。</div>
      <button class="mini primary" id="employeeAiReadinessAction" type="button">${esc(
        primary?.code === "signature" ? "设置本人邮箱签名" :
        pending > 0 ? "查看本人待审批" :
        primary?.code === "customers" ? "查看客户" :
        primary?.code === "mailbox" ? "查看本人邮箱设置" : "查看我的任务")}</button>`;
    $("#employeeAiReadinessAction")?.addEventListener("click", () => {
      if (primary?.code === "signature" || primary?.code === "mailbox") {
        setView("tools");
        document.querySelector('#subtabs [data-tool="email-signature"]')?.click();
      } else if (pending > 0) setView("approvals");
      else if (primary?.code === "customers") setView("customers");
      else setView("today");
    });
  } catch (error) {
    host.textContent = "我的 AI 开发信准备状态暂时无法加载：" + String(error.message || error);
  }
}

async function loadCurrentSessionIdentity() {
  const badge = $("#sessionIdentity");
  const logout = $("#sessionLogout");
  if (!badge || !logout) return;
  // This is the existing server-validated identity. Never infer the account
  // from localStorage, an email field or the displayed customer owner.
  try {
    const session = await api("/api/session/me");
    const person = session?.user;
    if (!person?.id || !person?.username) return;
    currentSignedActorId = person.id;
    const agentExecutionAudit = $("#agentExecutionAudit");
    const agentLogTab = $("#agentLogTab");
    const isAgentAdmin = person.id === "usr_alex" && person.role === "admin";
    if (agentLogTab) agentLogTab.style.display = isAgentAdmin ? "" : "none";
    if (agentExecutionAudit) {
      agentExecutionAudit.hidden = !isAgentAdmin;
      const noAccess = $("#agentLogNoAccess");
      if (noAccess) noAccess.hidden = isAgentAdmin;
      if (!isAgentAdmin && currentView === "agentlog") setView("today");
    }
    const engagementOpsTab = $("#subtabs [data-tool='email-engagement-ops']");
    if (engagementOpsTab) engagementOpsTab.style.display = person.id === "usr_alex" ? "" : "none";
    // An already opened customer page may have rendered before the session
    // request finished. Refresh only its manual-note controls, retaining the
    // current sales filter and the same delegated click handler.
    const timeline = $("#customerTimelineEvents");
    if (timeline && currentCustomer) {
      const filter = $("#timelineSalesFilter")?.value || "";
      timeline.innerHTML = eventsHtml(filter
        ? currentTimelineEvents.filter(e => e.sales_owner_user_id === filter)
        : currentTimelineEvents);
      applyEmployeeCustomerPermissions(currentCustomer);
    }
    const name = (person.display_name || person.username).trim();
    badge.textContent = `${name} · ${person.role === "admin" ? "管理员" : "业务员"}`;
    badge.title = `当前账号：${person.username}`;
    badge.hidden = false;
    // The shared HTML loads the staff-management component for safe tool
    // registration, but administrative account operations are not a
    // general employee tool. Do not display an unusable admin-only tab.
    if (person.role !== "admin") {
      $("#subtabs [data-tool='employee-mailboxes']")?.remove();
      if (currentTool === "employee-mailboxes") {
        currentTool = "dossier";
        if (currentView === "tools") renderTool(currentTool);
      }
    }
    if (person.role === "sales") void showSignedEmployeeAiDraftReadiness();
    // The CRM application itself is not the authentication gateway. When
    // visiting 4180 directly, no gateway logout exists at that same origin.
    logout.hidden = location.port === "4180";
  } catch (_) {
    currentSignedActorId = null;
    badge.hidden = true;
    logout.hidden = true;
  }
}

async function boot() {
  bind();
  loadCurrentSessionIdentity();
  try {
    const t = await api("/api/taxonomy");
    TAX = Object.assign(TAX, t);
  } catch (e) { /* 用兜底词表 */ }
  await restoreRoute();
  const activeState = await refreshCrmRuntimeButton();
  if (activeState?.archive?.frozen &&
      activeState?.workspace?.active_company !== "LANJING" &&
      !routeParams().get("view") && !location.hash) {
    setView("knowledge", { history: false });
  }
  loadStats(); loadAccess();
  if (currentView === "customers") ensureCustomerListLoaded();
  startUiPulse();
}
boot();
