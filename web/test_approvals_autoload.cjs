const assert = require("assert");
const fs = require("fs");
const path = require("path");
const vm = require("vm");

const scriptPath = path.join(__dirname, "mail-rules-nav.js");
const source = fs.readFileSync(scriptPath, "utf8");

async function runTests() {
  const listeners = { click: [], focus: [] };
  let renderCalls = 0;
  let noticeCalls = [];
  let hideNoticeCalls = 0;
  let modalShow = false;
  let outerDetailsOpen = false;
  let cardDetailsOpen = false;
  let serverPulse = { approvals: { count: 0, version: "0:|0:" }, email_transport: { version: "1:t1:0" } };
  let serverItems = [];
  let scheduledTimers = [];

  const bodyEl = {
    querySelector(sel) {
      if (sel === ".approval-head") return {};
      if (sel === ".approval-card details[open]") return cardDetailsOpen ? {} : null;
      if (sel === "details[open]") return (outerDetailsOpen || cardDetailsOpen) ? {} : null;
      return null;
    },
    contains() { return false; },
  };
  const modalEl = { classList: { contains: (c) => c === "show" && modalShow } };
  const noticeEl = { hidden: true };

  const sandbox = {
    console,
    Date,
    setTimeout: (fn, ms) => { const id = scheduledTimers.length + 1; scheduledTimers.push({ id, fn, ms }); return id; },
    clearTimeout: () => {},
    window: null,
    document: {
      hidden: false,
      activeElement: null,
      getElementById() { return null; },
      addEventListener(evt, fn, capture) {
        if (!listeners[evt]) listeners[evt] = [];
        listeners[evt].push({ fn, capture: !!capture });
      },
      querySelector(sel) {
        if (sel === "#approvalsBody") return bodyEl;
        if (sel === "#modal") return modalEl;
        if (sel === "#approvalLiveNotice") return noticeEl;
        return null;
      },
      querySelectorAll() { return []; },
    },
    $: (sel) => sandbox.document.querySelector(sel),
    $$: () => [],
    api: async (url) => {
      if (url === "/api/ui-pulse") return JSON.parse(JSON.stringify(serverPulse));
      return {};
    },
    currentView: "approvals",
    approvalsRenderBusy: false,
    approvalItems: [],
    waApprovalItems: [],
    uiPulseSnapshot: null,
    uiPulseTimer: null,
    UI_PULSE_MS: 30000,
    applyUiPulseIndicators: () => {},
    recoverTodayOnPulse: () => {},
    showApprovalLiveNotice: (delta, total) => { noticeEl.hidden = false; noticeCalls.push({ delta, total }); },
    hideApprovalLiveNotice: () => { noticeEl.hidden = true; hideNoticeCalls += 1; },
    async renderApprovals() {
      renderCalls += 1;
      sandbox.approvalsRenderBusy = true;
      sandbox.approvalItems = JSON.parse(JSON.stringify(serverItems));
      sandbox.waApprovalItems = [];
      sandbox.approvalsRenderBusy = false;
    },
    async refreshVisibleApprovalsIfIdle({ initial, approvalChanged, transportChanged }) {
      if (initial || (!approvalChanged && !transportChanged) || sandbox.currentView !== "approvals") return false;
      await sandbox.renderApprovals({ preservePosition: true });
      return true;
    },
    async pollUiPulse({ initial = false } = {}) {
      const pulse = await sandbox.api("/api/ui-pulse");
      const next = pulse.approvals || {};
      const previous = sandbox.uiPulseSnapshot?.approvals || null;
      const transport = pulse.email_transport || null;
      const oldTransport = sandbox.uiPulseSnapshot?.email_transport || null;
      sandbox.applyUiPulseIndicators(pulse);
      const approvalChanged = !!(previous && next.version !== previous.version);
      const transportChanged = !!(transport && oldTransport && transport.version !== oldTransport.version);
      sandbox.uiPulseSnapshot = pulse;
      const refreshed = await sandbox.refreshVisibleApprovalsIfIdle({ initial, approvalChanged, transportChanged });
      if (!initial && approvalChanged && !refreshed && Number(next.count || 0) > Number(previous?.count || 0)) {
        sandbox.showApprovalLiveNotice(Number(next.count || 0) - Number(previous.count || 0), next.count || 0);
      }
      sandbox.uiPulseTimer = sandbox.setTimeout(() => sandbox.pollUiPulse(), sandbox.UI_PULSE_MS);
    },
  };
  sandbox.window = sandbox;
  sandbox.window.addEventListener = (evt, fn) => {
    if (!listeners[evt]) listeners[evt] = [];
    listeners[evt].push({ fn });
  };
  vm.createContext(sandbox);
  vm.runInContext(source, sandbox, { filename: "mail-rules-nav.js" });

  // 1) Initial load on approvals with 0 items + baseline pulse
  await sandbox.renderApprovals();
  await sandbox.pollUiPulse({ initial: true });
  assert.strictEqual(renderCalls, 1, "initial render should happen once");

  // 2) Tab hidden -> 2 new emails arrive -> user returns to tab (app.js calls pollUiPulse({ initial: true }))
  //    Even if an outer summary <details> (bounce recovery / history) is open, 0-item page MUST auto-load!
  outerDetailsOpen = true;
  serverPulse = { approvals: { count: 2, version: "2:2026-12-09 17:01:08|0:" }, email_transport: { version: "1:t1:0" } };
  serverItems = [
    { id: "EML-0958", status: "awaiting_approval", review_held_at: null },
    { id: "EML-0840", status: "awaiting_approval", review_held_at: null },
  ];
  await sandbox.pollUiPulse({ initial: true });
  assert.strictEqual(renderCalls, 2, "returning from background tab MUST auto-refresh approvals list");
  assert.strictEqual(sandbox.approvalItems.length, 2, "2 newly arrived drafts must be loaded");
  assert.strictEqual(scheduledTimers[scheduledTimers.length - 1].ms, 15000, "approvals view uses 15s pulse");

  // 3) While modal is open, a 3rd draft arrives -> MUST NOT interrupt modal, MUST show live notice
  modalShow = true;
  serverPulse = { approvals: { count: 3, version: "3:2026-12-09 17:05:00|0:" }, email_transport: { version: "1:t1:0" } };
  serverItems.push({ id: "EML-0959", status: "awaiting_approval", review_held_at: null });
  await sandbox.pollUiPulse({ initial: false });
  assert.strictEqual(renderCalls, 2, "must not re-render while modal is open");
  assert.ok(noticeCalls.length >= 1, "must show clickable live notice when refresh deferred");

  // 4) Modal closes -> next pulse has same version as uiPulseSnapshot, YET drift detection MUST self-heal!
  modalShow = false;
  await sandbox.pollUiPulse({ initial: false });
  assert.strictEqual(renderCalls, 3, "must self-heal drifted approvals view after modal closes");
  assert.strictEqual(sandbox.approvalItems.length, 3, "3rd draft must appear once idle");
  assert.ok(hideNoticeCalls >= 1, "live notice should hide once caught up");

  // 5) Clicking active approvals tab refreshes immediately; clicking from another view does NOT double-fire
  const clickListener = listeners.click.find((x) => x.capture);
  assert.ok(clickListener, "capture-phase click listener must be registered");
  clickListener.fn({ target: { closest: (s) => (s === '.tab[data-view="approvals"]' ? {} : null) } });
  await new Promise((r) => setImmediate(r));
  assert.strictEqual(renderCalls, 4, "clicking active approvals tab must refresh");

  sandbox.currentView = "today";
  clickListener.fn({ target: { closest: (s) => (s === '.tab[data-view="approvals"]' ? {} : null) } });
  await new Promise((r) => setImmediate(r));
  assert.strictEqual(renderCalls, 4, "switching from another tab must not double-trigger renderApprovals");

  console.log("ALL 5 APPROVALS AUTO-LOAD BEHAVIORAL TESTS PASSED!");
}

runTests().catch((err) => {
  console.error(err);
  process.exit(1);
});
