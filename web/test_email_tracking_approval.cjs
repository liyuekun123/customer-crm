// Isolated frontend contract test; does not connect to CRM or send email.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const {test} = require("node:test");

const source = fs.readFileSync(path.join(__dirname, "app.js"), "utf8");
const start = source.indexOf("async function prepareTrackingBeforeApproval(");
const end = source.indexOf("async function loadEmailPreviewEngagement(", start);
assert.ok(start >= 0 && end > start, "approval helper contract exists");
const helpers = source.slice(start, end);
const beforeHash = "a".repeat(64);
const afterHash = "b".repeat(64);

function harness({live=true, trackingExists=false, changedSubject=false, stale=false}={}) {
  let mail = {
    id:"EML-SYNTH",customer_id:"CUS-SYNTH",contact_id:"CON-SYNTH",
    mailbox_account_id:"MBX-SYNTH",sales_owner_user_id:"usr_alex",
    status:"awaiting_approval",approval_status:"awaiting_approval",
    to_addr:"fictional@example.test",subject:"Synthetic supply",
    body_text:"Hello synthetic example.",body_html:"<p>Hello synthetic example.</p>",
    content_hash:stale ? afterHash : beforeHash,
  };
  const calls = [];
  const context = {
    async api(url) {
      if (url.endsWith("/status")) return {enabled:live,tracking_mode:live?"live":"off"};
      if (url.endsWith("/switch")) return {effective_enabled:true};
      if (url.endsWith("/emails/EML-SYNTH"))
        return {tracking:trackingExists?{enabled:true}:null};
      throw new Error("Unexpected GET: "+url);
    },
    async post(url, payload) {
      if (url.endsWith("/prepare")) {
        calls.push("prepare");
        assert.equal(payload.expected_content_hash,beforeHash);
        mail = {...mail,content_hash:afterHash,body_html:"<p>Hello synthetic example.</p><img src='/o/test'>",
          ...(changedSubject?{subject:"Changed without approval"}:{})};
        return {tracking_enabled:true,hash:afterHash};
      }
      if (url.endsWith("/approve")) {
        calls.push("approve");
        assert.equal(payload.expected_content_hash,mail.content_hash);
        return {ok:true,approved_content_hash:mail.content_hash,
          email_sent:false,remote_queued:false};
      }
      throw new Error("Unexpected POST: "+url);
    },
    async loadEmailPreviewDraft() {return {...mail};},
    personalApprovalPayload(current,session,reason) {
      assert.equal(session.user.id,"usr_alex");
      assert.ok(reason);
      return {expected_content_hash:current.content_hash,approved_by:session.user.id,reason};
    },
    encodeURIComponent,
  };
  const approve = vm.runInNewContext(helpers+"\napproveConfirmedPersonalVersion",context);
  return {approve,calls,draft:{...mail,content_hash:beforeHash},session:{user:{id:"usr_alex"}}};
}

test("global tracking ON prepares and approves after one human confirmation",async()=>{
  const h=harness();
  const result=await h.approve(h.draft,h.session,"synthetic confirmed approval");
  assert.equal(result.trackingPrepared,true);
  assert.deepEqual(h.calls,["prepare","approve"]);
});

test("tracking OFF approves directly and only once",async()=>{
  const h=harness({live:false});
  const result=await h.approve(h.draft,h.session,"synthetic confirmed approval");
  assert.equal(result.trackingPrepared,false);
  assert.deepEqual(h.calls,["approve"]);
});

test("already prepared manifest does not prepare a second time",async()=>{
  const h=harness({trackingExists:true});
  await h.approve(h.draft,h.session,"synthetic confirmed approval");
  assert.deepEqual(h.calls,["approve"]);
});

test("stale review hash prevents prepare and approval",async()=>{
  const h=harness({stale:true});
  await assert.rejects(h.approve(h.draft,h.session,"synthetic confirmed approval"),
    /邮件版本已变化/);
  assert.deepEqual(h.calls,[]);
});

test("author-visible changes during preparation stop approval",async()=>{
  const h=harness({changedSubject:true});
  await assert.rejects(h.approve(h.draft,h.session,"synthetic confirmed approval"),
    /邮件字段发生变化/);
  assert.deepEqual(h.calls,["prepare"]);
});
