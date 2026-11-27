// Offline regression: manual WhatsApp notes must display their recorded summary
// and distinguish CRM entry time from an unverified channel send timestamp.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");

const source = fs.readFileSync(__dirname + "/app.js", "utf8");
const start = source.indexOf("function eventsHtml(events) {");
const end = source.indexOf("function quotesHtml(quotes)", start);
assert(start > 0 && end > start, "timeline renderer must exist");
const ctx = {
  currentCustomer: { owner_user_id: "usr_test", employee_policy: {} },
  currentSignedActorId: "usr_test",
  CH: { email: "邮件", other: "其他", whatsapp: "WhatsApp" },
  TAX: { non_effective_intents: [] },
  parseList: () => [],
  esc: (v) => String(v ?? "").replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;"),
  dotClass: () => "neutral",
  msgBlock: (e) => '<div class="text">正文：' + String(e.body) + "</div>",
  isLongText: (t) => t.length > 160,
  previewOf: (t) => String(t).slice(0, 110) + "…",
  detailButton: (text, title) => '<button title="' + title + '">查看详细 · ' + text.length + ' 字</button>',
};
vm.runInNewContext(source.slice(start, end) + "\nthis.eventsHtml = eventsHtml;", ctx);

const manual = {
  id: "EVT-TEST", source: "signed_manual_private:usr_test:whatsapp",
  channel: "other", direction: "out", event_type: "其他",
  subject: "WhatsApp 首次问候", body: null,
  summary: "人工记录；用户确认 2026-11-10 已通过 WhatsApp 发送首次问候。".repeat(5),
  outcome: "用户报告已发送；平台未核验", occurred_at_bj: null,
  created_at: "2026-11-10 16:52:51", contact_email: "buyer@example.test",
};
const html = ctx.eventsHtml([manual]);
assert.match(html, /发生时间未提供/);
assert.match(html, /登记于 2026-11-10 16:52（非发送时刻）/);
assert.match(html, /人工沟通摘要（非逐字消息）/);
assert.match(html, /查看详细/);
assert.match(html, /结果：用户报告已发送；平台未核验/);
assert.match(html, /未保存逐字消息正文/);
assert.match(html, /人工记录 · 未核验/);
assert.match(html, /WhatsApp · 人工笔记（未核验收发）/);
assert.doesNotMatch(html, /发生于 2026-11-10 16:52/);

const actual = ctx.eventsHtml([{
  id: "EVT-MAIL", source: "Email MCP 自动回写",
  channel: "email", direction: "out", event_type: "首轮开发",
  occurred_at_bj: "2026-10-27 11:50:12", created_at: "2026-10-27 11:51:00",
  body: "Example email body", outcome: "邮件发送成功",
}]);
assert.match(actual, /2026-10-27 11:50:12/);
assert.doesNotMatch(actual, /登记于/);
assert.doesNotMatch(actual, /人工沟通摘要/);

const manualWithBody = ctx.eventsHtml([{ ...manual,
  body: "A confirmed copied message text", summary: "手工备注", occurred_at_bj: "2026-11-10 16:48:00",
}]);
assert.match(manualWithBody, /正文：A confirmed copied message text/);
assert.match(manualWithBody, /人工沟通摘要（非逐字消息）：手工备注/);
assert.match(manualWithBody, /2026-11-10 16:48/);
console.log("manual timeline visibility regression: OK");
