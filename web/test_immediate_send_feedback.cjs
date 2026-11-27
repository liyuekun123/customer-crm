// Offline, no SMTP or HTTP. Verify one-click submission, durable visual
// feedback, and status-only polling even when the POST response is delayed.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");

const source = fs.readFileSync(__dirname + "/app.js", "utf8");
const start = source.indexOf("function immediateSendMessage(op)");
const end = source.indexOf("function bindApprovalActions()", start);
assert(start > 0 && end > start, "feedback functions must be present");

let shown = null;
let requestCount = 0;
let requestResolve;
let requestReject;
const crmStates = new Map();
const notices = [];
const panel = {
  className: "",
  innerHTML: "",
  setAttribute() {},
  querySelectorAll() { return []; },
  remove() { shown = null; },
};
const ctx = {
  Map, Date, clearTimeout() {},
  setTimeout() { return 1; },
  confirm() { return true; },
  esc: (v) => String(v),
  document: {
    getElementById() { return shown; },
    createElement() { return panel; },
    body: { appendChild(el) { shown = el; } },
    querySelectorAll() { return []; },
  },
  api: async (path) => ({ status: crmStates.get(path.split("/").pop()) || "approved" }),
  post: () => {
    requestCount += 1;
    return new Promise((resolve, reject) => {
      requestResolve = resolve;
      requestReject = reject;
    });
  },
  refreshApprovalsAfterAction: async () => { notices.push("refresh"); },
};
vm.runInNewContext(
  "const immediateSendOps = new Map();\n" +
    source.slice(start, end) +
    "\nthis.exposed = { immediateSendOps, submitImmediateSend, pollImmediateSend };",
  ctx,
);
const { immediateSendOps, submitImmediateSend, pollImmediateSend } = ctx.exposed;
const mail = {
  id: "EML-TEST", customer_id: "CUS-TEST", customer_name: "Example Buyer",
  content_hash: "approved-hash", to_addr: "buyer@example.test",
  subject: "Polymer additives", send_at_beijing: null,
};

async function main() {
  const button = { disabled: false, textContent: "立即发送" };
  const inflight = submitImmediateSend(mail, button, false);
  assert.equal(button.disabled, true);
  assert.equal(requestCount, 1);
  assert.equal(immediateSendOps.get(mail.id).busy, true);
  assert.match(panel.innerHTML, /尚未确认实际发出/);

  // A rapid double-click must never call SMTP a second time.
  await submitImmediateSend(mail, button, false);
  assert.equal(requestCount, 1);
  crmStates.set(mail.id, "sending");
  await pollImmediateSend(immediateSendOps.get(mail.id));
  assert.match(panel.innerHTML, /CRM 已开始处理/);
  assert.equal(requestCount, 1);

  // Confirmation comes from server state, not a blind frontend timer.
  crmStates.set(mail.id, "sent");
  await pollImmediateSend(immediateSendOps.get(mail.id));
  assert.equal(immediateSendOps.get(mail.id).state, "sent");
  assert.equal(immediateSendOps.get(mail.id).done, true);
  requestResolve({ mcp_result: { status: "sent" } });
  await inflight;
  assert.match(panel.innerHTML, /SMTP 已确认发送成功/);
  assert.equal(requestCount, 1);
  assert(notices.includes("refresh"));

  // An HTTP failure must not lead to an automatic second POST.
  const second = { ...mail, id: "EML-UNKNOWN" };
  const next = submitImmediateSend(second, { disabled: false, textContent: "" }, true);
  assert.equal(requestCount, 2);
  requestReject(Object.assign(new Error("gateway timeout after submission"), { status: 502 }));
  await next;
  // Let the automatic read-only poll triggered by POST-finally finish.
  await new Promise((resolve) => setImmediate(resolve));
  assert.equal(immediateSendOps.get(second.id).uncertain, true);
  assert.equal(immediateSendOps.get(second.id).busy, true);
  assert.match(panel.innerHTML, /尚未确定/);
  assert.equal(requestCount, 2);
  crmStates.set(second.id, "sending");
  await pollImmediateSend(immediateSendOps.get(second.id));
  assert.equal(immediateSendOps.get(second.id).state, "sending");
  crmStates.set(second.id, "delivery_unconfirmed");
  await pollImmediateSend(immediateSendOps.get(second.id));
  assert.equal(immediateSendOps.get(second.id).done, true);
  assert.match(panel.innerHTML, /实际投递结果不确定/);
  assert.equal(requestCount, 2, "polling must never resubmit SMTP");
  console.log("immediate-send UX regression: OK");
}

main().catch((error) => { console.error(error); process.exitCode = 1; });
