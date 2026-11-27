// Read-only synthetic UI rendering tests; no CRM credentials or email sends.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const {test} = require("node:test");

const source=fs.readFileSync(path.join(__dirname,"app.js"),"utf8");
const start=source.indexOf("let sentHistoryOnlyOpened = false;");
const end=source.indexOf("function whatsappApprovalCardHtml(",start);
assert.ok(start>=0 && end>start);
const esc=(s)=>String(s??"").replace(/&/g,"&amp;")
  .replace(/</g,"&lt;").replace(/>/g,"&gt;").replace(/"/g,"&quot;");
const render=vm.runInNewContext(source.slice(start,end)+"\nsentHistoryHtml",{
  esc,engagementBeijingTime:(s)=>s?"2026-11-17 23:05（北京）":"—",
});
const base={
  id:"EML-SYNTH",customer_id:"CUS-SYNTH",
  customer_name:"Fictional Buyer",status:"sent",
  subject:"Synthetic products",to_addr:"buyer@example.test",
  sent_at:"2026-11-17 23:00:00",delivery_status:"sent",
};

test("opened tracked mail gets a recognizable eye badge and request time",()=>{
  const html=render({...base,tracking_enabled:1,open_requests:3,
    last_open_utc:"2026-11-17T15:05:00+00:00"});
  assert.match(html,/👁 打开请求 3/);
  assert.match(html,/最近打开请求：2026-11-17 23:05/);
  assert.match(html,/data-sent-opened="1"/);
  assert.match(html,/data-open-last="2026-11-17T15:05:00\+00:00"/);
  assert.doesNotMatch(html,/客户已读/);
});
test("tracked without events differs from untracked history",()=>{
  const tracked=render({...base,tracking_enabled:1,open_requests:0});
  const unknown=render({...base,tracking_enabled:null,open_requests:0});
  assert.match(tracked,/👁 追踪中/);
  assert.match(unknown,/未追踪/);
  assert.match(unknown,/data-sent-opened="0"/);
});
test("historical requests remain visible after tracking is disabled",()=>{
  const html=render({...base,tracking_enabled:0,open_requests:2});
  assert.match(html,/👁 打开请求 2/);
});
test("untrusted subject stays escaped",()=>{
  const html=render({...base,subject:"<script>alert(1)</script>"});
  assert.doesNotMatch(html,/<script>/);
  assert.match(html,/&lt;script&gt;/);
});
