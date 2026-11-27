#!/usr/bin/env node
/**
 * 客户跟进系统 · 前端响应式与交互回归检查（基本只读）
 *
 * 用本机已安装的 Google Chrome（不下载额外浏览器）在「手机」与「桌面」两种视口下
 * 打开系统，量测布局、验证主从切换、长消息「查看详细」弹框，并逐个跑一遍 6 个顶层视图（含待审批）。
 *
 * 例外：最后一段「预约发送闭环 UI」会建一个临时客户+待办做断言，随即删除
 * （finally 兜底），不会残留；除此之外全程只读。
 *
 * 运行（服务需已在 BASE 上跑着）：
 *   cd chem_research/customer-crm
 *   NODE_PATH=/Users/liyuekun/chem_research/node_modules \
 *     /Users/liyuekun/.workbuddy/binaries/node/versions/22.22.2-3/bin/node \
 *     scripts/ui_check.js
 *   （playwright-core 实体在 chem_research/node_modules —— 软链到 codex-runtimes；
 *     脚本位于 chem_research/ 下时 node 会自动向上解析，NODE_PATH 只是保险写法。
 *     旧文档里的 .../node/workspace/node_modules 该目录已不存在，勿再用。）
 *
 * 截图输出：chem_research/tmp/ui-check/
 */
const fs = require("fs");
const path = require("path");

const CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome";
const BASE = process.env.CRM_URL || "http://127.0.0.1:4180/";
const OUT = path.resolve(__dirname, "../../tmp/ui-check");
const HOST_ID = process.env.CRM_HOST_ID || "";   // 留空则自动挑一个含长正文的客户

let chromium;
try {
  ({ chromium } = require("playwright-core"));
} catch (e) {
  console.error("缺少 playwright-core。请先安装：");
  console.error("  cd /Users/liyuekun/.workbuddy/binaries/node/workspace && npm install playwright-core");
  console.error("并按文件头的 NODE_PATH 方式运行。");
  process.exit(2);
}

fs.mkdirSync(OUT, { recursive: true });
const fails = [];
const ok = (cond, label, detail) => {
  console.log(`  ${cond ? "✓" : "✗"} ${label}${detail ? "  " + detail : ""}`);
  if (!cond) fails.push(label);
};

const boxOf = (page, sel) => page.evaluate((s) => {
  const el = document.querySelector(s);
  if (!el) return null;
  const r = el.getBoundingClientRect();
  return { w: +r.width.toFixed(0), h: +r.height.toFixed(0), display: getComputedStyle(el).display };
}, sel);

// 找出被 flex 挤成竖条的文字元素（老 bug 症状）。
// 判据必须是「窄 + 文字很长」：短的客户名（如 Sirplaste）本来就只占 ~55px，
// 单看宽度会误报 —— 真正被压扁的是本该很宽的长句。
const SQUEEZE_MIN_CHARS = 16;
const squeezedIn = (page, rootSel) => page.evaluate(({ root, minChars }) => {
  const bad = [];
  document.querySelectorAll(root + " *").forEach((el) => {
    const r = el.getBoundingClientRect();
    const txt = (el.textContent || "").trim();
    if (r.width > 0 && r.width < 60 && !el.children.length && txt.length > minChars) {
      bad.push((el.className || el.tagName) + ":" + txt.slice(0, 14));
    }
  });
  return bad;
}, { root: rootSel, minChars: SQUEEZE_MIN_CHARS });

async function newPage(browser, viewport, mobile) {
  const ctx = await browser.newContext({
    viewport, deviceScaleFactor: mobile ? 2 : 1, isMobile: mobile, hasTouch: mobile,
  });
  const page = await ctx.newPage();
  page._errs = [];
  page.on("pageerror", (e) => page._errs.push(e.message));
  page.on("console", (m) => { if (m.type() === "error") page._errs.push(m.text()); });
  return page;
}

const go = (page, view) => page.evaluate((v) => window.location.hash = "#" + v, view);

async function pickHostId(page) {
  if (HOST_ID) return HOST_ID;
  const ids = await page.evaluate(() =>
    Array.from(document.querySelectorAll("#list .item")).map((e) => e.dataset.id));
  for (const id of ids.slice(0, 12)) {
    await page.click(`#list .item[data-id="${id}"]`);
    await page.waitForSelector(".timeline .tl-item", { timeout: 8000 }).catch(() => {});
    const hit = await page.locator("#detail .detail-btn").count();   // 有长消息（查看详细）的客户
    // ⚠️ 手机端点开会加 body.show-detail，把列表藏起来；
    // 探测完必须退出去，否则后面的 click 会一直等不到可见元素。
    await page.evaluate(() => document.body.classList.remove("show-detail"));
    if (hit) return id;
  }
  return ids[0];
}

(async () => {
  const browser = await chromium.launch({
    executablePath: CHROME, headless: true, args: ["--no-proxy-server"],
  });

  // ================= 手机视口 =================
  console.log("=== 手机 390x844 ===");
  const m = await newPage(browser, { width: 390, height: 844 }, true);
  await m.goto(BASE, { waitUntil: "domcontentloaded" });
  await m.waitForSelector("#list .item", { timeout: 15000 });
  await m.waitForTimeout(300);

  // --- 标签页 ---
  const tabs = await m.evaluate(() => {
    const t = document.querySelector(".tabs");
    return { n: document.querySelectorAll(".tab").length, w: t.getBoundingClientRect().width,
             sw: t.scrollWidth };
  });
  ok(tabs.n === 6, "顶部 6 个视图标签（含待审批）", `n=${tabs.n}`);
  ok(tabs.w > 300 && tabs.sw >= tabs.w - 2, "手机标签栏保持可用并允许横向滚动", `scroll ${tabs.sw} / client ${tabs.w}`);
  // 手机上不显示「手机访问地址」胶囊（自己就是那台设备）
  ok((await boxOf(m, ".access")).display === "none", "手机上隐藏手机访问地址胶囊");

  // --- 客户视图：主从切换 ---
  ok((await boxOf(m, ".detail-pane")).display === "none",
     "未选中客户时详情面板隐藏（列表独占整宽）");
  ok((await boxOf(m, ".list-pane")).w === 390, "列表占满视口宽度");
  await m.screenshot({ path: `${OUT}/mobile-01-list.png` });

  const HID = await pickHostId(m);
  await m.click(`#list .item[data-id="${HID}"]`);
  await m.waitForSelector(".timeline .tl-item", { timeout: 10000 });
  await m.waitForTimeout(300);

  const dPane = await boxOf(m, ".detail-pane");
  ok((await boxOf(m, ".list-pane")).display === "none", "选中后列表隐藏");
  ok(dPane.w === 390, "详情占满视口宽度", `${dPane.w}px`);
  ok((await boxOf(m, "#btnBack")).display !== "none", "返回按钮可见");
  ok((await boxOf(m, ".tl-body")).w > 200, "时间线正文区宽度充足",
     `${(await boxOf(m, ".tl-body")).w}px`);

  const squeezed = await squeezedIn(m, ".detail-pane");
  ok(squeezed.length === 0, "无被压扁的文字元素", squeezed.length ? JSON.stringify(squeezed.slice(0, 3)) : "");

  // 「结果」行不应与正文重复
  const dup = await m.evaluate(() => {
    const bad = [];
    document.querySelectorAll(".tl-body").forEach((b) => {
      const t = b.querySelector(".text:not(.msg)");   // 长消息只留预览，不参与「结果行重复」比对
      const o = b.querySelector(".who.outcome");
      if (t && o) {
        const body = t.textContent.trim();
        const note = o.textContent.replace(/^结果：/, "").trim();
        if (note && body.includes(note)) bad.push(note.slice(0, 24));
      }
    });
    return bad;
  });
  ok(dup.length === 0, "「结果」行无重复", dup.length ? JSON.stringify(dup) : "");

  // 节奏条 / 推荐发送时间
  ok(await m.locator(".detail-head .cmeta").count() > 0, "详情头渲染元信息");
  const sp = await m.evaluate(() => document.querySelectorAll(".sendplan .slot").length);
  ok(sp === 3, "推荐发送时间渲染 3 个槽位（邮件/WhatsApp/时区）", `n=${sp}`);

  // 联系人操作按钮
  const cact = await m.evaluate(() => document.querySelectorAll(".contact .cact button").length);
  ok(cact > 0, "联系人有可操作按钮（核验/主备/禁发）", `n=${cact}`);

  // 手动刷新按钮：CRM 侧维护数据后，回网页点一下即可看到最新
  ok(await m.locator("#btnRefresh").count() === 1, "详情头有「刷新」按钮（手动刷新）");

  await m.screenshot({ path: `${OUT}/mobile-02-detail.png` });

  // 长消息（邮件 / WhatsApp 原文）首页只给短预览，「查看详细」弹框看全文
  const dbtn = m.locator("#detail .detail-btn").first();
  if (await dbtn.count()) {
    const pv = m.locator("#detail .msg-preview").first();
    const pvBox = await pv.boundingBox();
    ok(pvBox && pvBox.height < 130, "长消息首页只显示短预览（未整段平铺）",
       pvBox ? `${pvBox.height.toFixed(0)}px` : "无预览");
    await dbtn.click();
    await m.waitForSelector("#modal .detail-body", { timeout: 5000 });
    const mlen = await m.evaluate(() => document.querySelector("#modal .detail-body").textContent.length);
    const pvLen = await m.evaluate(() => document.querySelector("#detail .msg-preview").textContent.length);
    ok(mlen > pvLen && mlen > 240, "查看详细弹框展示完整原文", `预览 ${pvLen} 字 → 弹框 ${mlen} 字`);
    await m.screenshot({ path: `${OUT}/mobile-03-detail-modal.png` });
    await m.click("#d_close");
    await m.waitForTimeout(200);
    ok(await m.locator("#modal .detail-body").count() === 0, "关闭后「查看详细」弹框消失");
  } else {
    ok(false, "存在「查看详细」按钮（未找到 .detail-btn）");
  }

  // 返回列表
  await m.click("#btnBack");
  await m.waitForTimeout(300);
  ok((await boxOf(m, ".list-pane")).display !== "none", "返回后列表恢复");
  ok((await boxOf(m, ".detail-pane")).display === "none", "返回后详情隐藏");
  await m.screenshot({ path: `${OUT}/mobile-04-back.png` });

  // --- 待审批邮件集中页 ---
  await m.click('.tab[data-view="approvals"]');
  await m.waitForSelector("#approvalsBody .approval-head", { timeout: 10000 });
  const approvalIntro = await m.locator("#approvalsBody").textContent();
  ok(/待审批邮件/.test(approvalIntro) && /批准与发送始终是两个独立动作/.test(approvalIntro),
     "手机端待审批页明确审批/发送分离");
  ok((await boxOf(m, "#approvalsBody")).w <= 390, "手机端待审批页不超出视口");
  await m.screenshot({ path: `${OUT}/mobile-05-approvals.png` });

  // --- 今日 ---
  await m.click('.tab[data-view="today"]');
  await m.waitForSelector("#todayBody .kpi", { timeout: 10000 });
  await m.waitForTimeout(400);
  const kpi = await m.evaluate(() => document.querySelectorAll("#todayBody .kpi .k").length);
  ok(kpi === 8, "今日工作台 8 个 KPI（含「现在可发WA」）", `n=${kpi}`);
  const wt = await m.evaluate(() => document.querySelectorAll("#todayBody .wt-grid .card").length);
  ok(wt === 8, "今日工作台 8 个分块（含 WhatsApp 块）", `n=${wt}`);
  ok((await boxOf(m, "#todayBody .wt-grid")).w <= 390, "工作台分块不溢出视口");
  await m.screenshot({ path: `${OUT}/mobile-05-today.png` });

  // --- 现在可发 WhatsApp（UP-22）---
  ok(await m.locator("#todayBody .wa-card").count() === 1, "工作台有「现在可发 WhatsApp」块");
  ok(await m.locator("#todayBody .wa-card #waInHours").count() === 1, "WA 块有「只看工作时间」开关");
  const waOn = await m.evaluate(() => {
    const c = document.querySelector("#todayBody .wa-card");
    const rows = Array.from(c.querySelectorAll(".taskline"));
    const hm = rows.map((r) => (r.querySelector(".wa-hm") || {}).textContent || "");
    return { n: rows.length, checked: c.querySelector("#waInHours").checked,
             allLocal: hm.every((t) => /当地 \d{2}:\d{2}/.test(t)),
             title: c.querySelector("h3").textContent.replace(/\s+/g, " ").trim() };
  });
  ok(waOn.checked === true, "WA 开关默认开启（只看工作时间）");
  ok(/^现在可发 WhatsApp/.test(waOn.title), "WA 块标题正确", waOn.title);
  ok(waOn.allLocal, "WA 每行都标注客户当地时间", `rows=${waOn.n}`);
  // 关掉开关 → 结果只增不减
  await m.click("#todayBody .wa-card #waInHours");
  await m.waitForTimeout(1200);
  const waOff = await m.evaluate(() => {
    const c = document.querySelector("#todayBody .wa-card");
    return { n: c.querySelectorAll(".taskline").length, checked: c.querySelector("#waInHours").checked };
  });
  ok(waOff.checked === false, "WA 开关可关闭");
  ok(waOff.n >= waOn.n, "关掉时间过滤后结果不少于开启时", `${waOn.n} → ${waOff.n}`);
  await m.click("#todayBody .wa-card #waInHours");   // 复原
  await m.waitForTimeout(800);

  const sqT = await squeezedIn(m, "#todayBody");
  ok(sqT.length === 0, "今日工作台无被压扁元素", sqT.length ? JSON.stringify(sqT.slice(0, 3)) : "");

  // --- 看板 ---
  await m.click('.tab[data-view="board"]');
  await m.waitForSelector("#boardBody .bcol", { timeout: 10000 });
  await m.waitForTimeout(400);
  const bd = await m.evaluate(() => {
    const b = document.querySelector("#boardBody");
    const cols = Array.from(document.querySelectorAll("#boardBody .bcol"));
    return { n: cols.length, w: +cols[0].getBoundingClientRect().width.toFixed(0),
             sw: b.scrollWidth, cw: b.clientWidth, cwPane: b.parentElement.clientWidth };
  });
  ok(bd.n === 11, "看板 11 列", `n=${bd.n}`);
  ok(bd.w >= 250, "看板列宽够读（未被压扁）", `${bd.w}px`);
  ok(bd.sw > bd.cwPane, "看板可横向滚动（列不被挤压）", `scroll ${bd.sw} / pane ${bd.cwPane}`);
  await m.screenshot({ path: `${OUT}/mobile-06-board.png` });

  // --- 检索 ---
  await m.click('.tab[data-view="search"]');
  await m.fill("#sq", "客户");
  await m.waitForTimeout(900);
  const hits = await m.evaluate(() => document.querySelectorAll("#searchBody .hit").length);
  ok(hits > 0, "检索「客户」有命中", `n=${hits}`);
  await m.screenshot({ path: `${OUT}/mobile-07-search.png` });

  // --- 工具：逐个副标签 ---
  await m.click('.tab[data-view="tools"]');
  await m.waitForSelector("#toolsBody .card", { timeout: 10000 });
  ok(true, "工具 · 资料台账加载");
  await m.screenshot({ path: `${OUT}/mobile-08-tools-dossier.png` });

  const tools = ["quotes", "gaps", "dups", "products", "imports", "bounces", "replies", "ai-replies", "followups", "backups"];
  for (const t of tools) {
    await m.click(`.subtab[data-tool="${t}"]`);
    await m.waitForTimeout(700);
    const n = await m.evaluate(() => document.querySelectorAll("#toolsBody .card").length);
    ok(n > 0, `工具 · ${t} 渲染出卡片`, `n=${n}`);
  }
  await m.screenshot({ path: `${OUT}/mobile-09-tools-backups.png` });
  await m.click('.subtab[data-tool="bounces"]');
  await m.waitForTimeout(500);
  const bounceToolText = await m.locator("#toolsBody").textContent();
  ok(/自动退信同步/.test(bounceToolText) && /普通客户回复/.test(bounceToolText),
     "工具 · 退信同步明确永久 DSN 边界");
  await m.click('.subtab[data-tool="replies"]');
  await m.waitForTimeout(500);
  const replyToolText = await m.locator("#toolsBody").textContent();
  ok(/普通客户回复同步/.test(replyToolText) && /不会自动回复/.test(replyToolText) && /In-Reply-To/.test(replyToolText),
     "工具 · 回复同步明确只入库、不自动回复和匹配顺序");
  await m.click('.subtab[data-tool="ai-replies"]');
  await m.waitForTimeout(500);
  const aiToolText = await m.locator("#toolsBody").textContent();
  ok(/AI 客户回复分析/.test(aiToolText) && /awaiting_approval/.test(aiToolText) && /绝不会自动批准/.test(aiToolText),
     "工具 · AI回复分析明确人工审批与不自动发送边界");
  await m.click('.subtab[data-tool="followups"]');
  await m.waitForTimeout(500);
  const followupToolText = await m.locator("#toolsBody").textContent();
  ok(/半自动客户跟进/.test(followupToolText) && /awaiting_approval/.test(followupToolText) && /绝不会自动批准/.test(followupToolText) && /不会发送 WhatsApp/.test(followupToolText),
     "工具 · 半自动跟进明确到期守卫、人工审批和不自动发送边界");

  // 牌号校验：清单外必须报红
  await m.click('.subtab[data-tool="products"]');
  await m.waitForTimeout(600);
  await m.fill("#pchk", "AO-1010, CEPPA");
  await m.click("#pchkgo");
  await m.waitForTimeout(800);
  const warn = await m.evaluate(() => {
    const b = document.querySelector("#pchkbox .alert");
    return b ? { cls: b.className, txt: b.textContent.trim().slice(0, 60) } : null;
  });
  ok(warn && warn.cls.includes("bad") && warn.txt.includes("CEPPA"),
     "产品校验拦住清单外牌号", JSON.stringify(warn));
  await m.screenshot({ path: `${OUT}/mobile-10-products.png` });

  ok(m._errs.length === 0, "手机视口无控制台错误", m._errs.slice(0, 3).join(" | "));

  // ================= 桌面视口 =================
  console.log();
  console.log("=== 桌面 1280x900 ===");
  const p = await newPage(browser, { width: 1280, height: 900 }, false);
  await p.goto(BASE, { waitUntil: "domcontentloaded" });
  await p.waitForSelector("#list .item");
  ok((await boxOf(p, ".list-pane")).display !== "none", "双栏：列表可见");
  await p.click(`#list .item[data-id="${HID}"]`);
  await p.waitForSelector(".timeline .tl-item");
  await p.waitForTimeout(300);
  const lp = await boxOf(p, ".list-pane"), dp = await boxOf(p, ".detail-pane");
  ok(lp.w === 360 && dp.w > 500, "双栏布局未被移动端规则影响", `list ${lp.w}px / detail ${dp.w}px`);
  ok((await boxOf(p, "#btnBack")).display === "none", "返回按钮在桌面隐藏");
  // 手机端默认开启后，桌面端要能把访问地址显示/复制出来
  const chip = await p.evaluate(() => {
    const el = document.querySelector("#accessChip");
    return { disp: getComputedStyle(el).display, txt: el.textContent.trim() };
  });
  ok(chip.disp !== "none" && /手机访问\s+http/.test(chip.txt),
     "桌面端显示手机访问地址胶囊", JSON.stringify(chip));
  await p.screenshot({ path: `${OUT}/desktop-detail.png` });

  // UP-21：profile_md（26 家已有背调资料）以前在网页上完全看不到，这里守住渲染
  const PID = process.env.CRM_PROFILE_ID || "CUS-0137";   // Mittal Enterprises，5061 字
  await p.evaluate((id) => selectCustomer(id), PID);
  await p.waitForSelector("#detail details.profile", { timeout: 15000 });
  const prof = await p.evaluate(() => {
    const d = document.querySelector("#detail details.profile");
    const md = d.querySelector(".md");
    return {
      open: d.hasAttribute("open"),
      summary: d.querySelector("summary").textContent.replace(/\s+/g, " ").trim(),
      hasBtn: !!d.querySelector("summary button.mini"),
      mdLen: md ? md.textContent.length : 0,
      heads: md ? md.querySelectorAll("h4,h5,h6").length : 0,
      items: md ? md.querySelectorAll("li").length : 0,
    };
  });
  ok(/背调资料/.test(prof.summary), "详情页有背调资料区块", prof.summary.slice(0, 40));
  ok(prof.hasBtn, "背调资料区带编辑/新增按钮");
  ok(prof.mdLen > 500, "背调资料正文已渲染", `${prof.mdLen} 字`);
  ok(prof.heads > 0 && prof.items > 0, "markdown 标题与列表都渲染出来了",
     `h=${prof.heads} li=${prof.items}`);
  // 长的默认折叠（5061 字展开会把时间线挤出屏幕），短的直接展开
  ok(prof.mdLen > 700 ? !prof.open : prof.open,
     "长背调资料默认折叠 / 短的直接展开", `len=${prof.mdLen} open=${prof.open}`);
  await p.click("#detail details.profile > summary");
  await p.waitForTimeout(200);
  const toggled = await p.evaluate(() =>
    document.querySelector("#detail details.profile").hasAttribute("open"));
  ok(toggled !== prof.open, "点标题可展开/收起");
  await p.screenshot({ path: `${OUT}/desktop-profile.png` });

  // 手动刷新：点一下重新拉取当前客户全部数据（背调/联系人/待办/时间线），无需刷新整页
  const evBefore = await p.locator(".timeline .tl-item").count();
  await p.click("#btnRefresh");
  await p.waitForTimeout(900);
  const evAfter = await p.locator(".timeline .tl-item").count();
  const rfToast = await p.evaluate(() => document.querySelector("#toast").textContent);
  ok(evAfter === evBefore && evAfter > 0, "点刷新后时间线重渲染且条数一致", `${evBefore}→${evAfter}`);
  ok(/刷新/.test(rfToast), "刷新后给出提示", `"${rfToast}"`);
  ok(await p.locator("#detail details.profile").count() === 1, "刷新后背调资料仍在");

  // UP-21：新增客户入口（后端 POST /api/customers 幂等去重）
  const nb = await p.evaluate(() => {
    const b = document.querySelector("#btnNewCustomer");
    return { has: !!b, txt: (b && b.textContent || "").trim() };
  });
  ok(nb.has && /新增客户/.test(nb.txt), "客户列表有「新增客户」入口", nb.txt);
  await p.click("#btnNewCustomer");
  await p.waitForSelector("#modal #n_name", { timeout: 5000 });
  ok(true, "新增客户弹窗能打开");
  await p.click("#n_save");
  await p.waitForTimeout(200);
  const emptyWarn = await p.evaluate(() => document.querySelector("#toast").textContent);
  ok(/公司名必填/.test(emptyWarn), "公司名空值时拦住", emptyWarn);
  await p.keyboard.press("Escape");
  await p.waitForTimeout(150);

  await p.click('.tab[data-view="board"]');
  await p.waitForSelector("#boardBody .bcol");
  await p.waitForTimeout(400);
  const bdD = await p.evaluate(() => {
    const b = document.querySelector("#boardBody");
    return { sw: b.scrollWidth, cw: b.clientWidth,
             col: +document.querySelector(".bcol").getBoundingClientRect().width.toFixed(0) };
  });
  ok(bdD.col >= 240, "桌面看板列宽固定 260px", `${bdD.col}px`);
  await p.screenshot({ path: `${OUT}/desktop-board.png` });

  await p.click('.tab[data-view="today"]');
  await p.waitForSelector("#todayBody .kpi");
  await p.waitForTimeout(400);
  const wtD = await p.evaluate(() =>
    document.querySelectorAll("#todayBody .wt-grid .card").length);
  ok(wtD >= 6, "桌面工作台多列分块", `n=${wtD}`);
  // 桌面也要查压扁：曾经在 1280px 下长客户名把动作说明挤成竖排单字
  const sqD = await squeezedIn(p, "#todayBody");
  ok(sqD.length === 0, "桌面工作台无被压扁元素", sqD.length ? JSON.stringify(sqD.slice(0, 3)) : "");
  const overflowD = await p.evaluate(() => {
    const bad = [];
    document.querySelectorAll("#todayBody .card, #todayBody .taskline").forEach((el) => {
      if (el.scrollWidth > el.clientWidth + 2) bad.push(el.className + ":" + el.scrollWidth + ">" + el.clientWidth);
    });
    return bad;
  });
  ok(overflowD.length === 0, "桌面工作台无横向溢出", overflowD.length ? JSON.stringify(overflowD.slice(0, 3)) : "");
  await p.screenshot({ path: `${OUT}/desktop-today.png` });

  await p.click('.tab[data-view="board"]');
  await p.waitForSelector("#boardBody .bcol");
  const sqB = await squeezedIn(p, "#boardBody");
  ok(sqB.length === 0, "桌面看板无被压扁元素", sqB.length ? JSON.stringify(sqB.slice(0, 3)) : "");

  await p.click('.tab[data-view="tools"]');
  await p.waitForTimeout(700);
  await p.screenshot({ path: `${OUT}/desktop-tools.png` });

  // ── Email Outbox + Email MCP(fake) + 预约发送 UI 回归 ─────────────
  // ⚠️ 本段是全脚本唯一会写数据的地方：建一个临时客户、一封 CRM 邮件和一条预约发送待办。
  //    测试服务必须 EMAIL_MCP_MODE=fake；断言完 finally 删除客户，绝不触发真实 SMTP。
  const TMPNAME = "ZZ-UI-预约发送自测";
  const pApi = (path, opts) => p.evaluate(async ({ path, opts }) => {
    const r = await fetch(path, opts);
    return { status: r.status, body: await r.json().catch(() => ({})) };
  }, { path, opts });
  const JSONH = { "Content-Type": "application/json" };
  let TMPID = null;
  try {
    let r = await pApi("/api/customers", {
      method: "POST", headers: JSONH, body: JSON.stringify({ name: TMPNAME }),
    });
    TMPID = r.body.id;
    ok(r.status === 200 && !!TMPID, "（预约发送前置）建临时客户", `${r.status} ${TMPID}`);

    r = await pApi(`/api/customers/${TMPID}/tasks`, {
      method: "POST", headers: JSONH,
      body: JSON.stringify({ action: "UI 自测：预约发送一条邮件", due_date: "2026-09-20", is_send: 1 }),
    });
    ok(r.status === 200 && !!r.body.task_id, "（预约发送前置）建预约发送待办", `${r.status}`);

    // 先切回「客户」视图（前面停在 tools，此时 #detail 是隐藏的）
    await p.click('.tab[data-view="customers"]');
    await p.waitForTimeout(200);
    await p.evaluate((id) => selectCustomer(id), TMPID);
    await p.waitForSelector("#detail .timeline .tl-item", { timeout: 10000 });
    await p.waitForTimeout(300);

    // Email Outbox 步骤 1-3：创建草稿、hash/审批，然后通过 fake Email MCP 走一次立即发送。
    ok(await p.locator("#btnEmailDraft").count() === 1, "详情页有「新建邮件草稿」入口");
    await p.click("#btnEmailDraft");
    await p.waitForSelector("#modal #m_subject", { timeout: 5000 });
    ok(await p.locator("#modal #m_save").count() === 1 && await p.locator("#modal #m_to").count() === 1,
       "邮件草稿弹框包含 To / 保存按钮");
    ok((await p.locator("#modal").textContent()).includes("编辑/保存本身不会发送"),
       "邮件草稿弹框明确提示保存本身不发送");
    await p.fill("#m_to", "ui-draft@example.com");
    await p.fill("#m_subject", "UI Draft Phase 1");
    await p.fill("#m_body", "This is a CRM-only email draft created by ui_check.");
    await p.fill("#m_files", "customer-crm/README.md");
    await p.selectOption("#m_task", "");  // 保留旁边的预约发送待办给后续 UI 用例
    await p.fill("#m_send_at", "");
    await p.click("#m_save");
    await p.waitForSelector('#detail [data-email-edit]', { timeout: 8000 });
    const draftCard = await p.evaluate(() => {
      const b = document.querySelector('#detail [data-email-edit]');
      const root = b && b.closest('.tl-item');
      return root ? root.textContent.replace(/\s+/g, ' ').trim() : '';
    });
    ok(draftCard.includes("UI Draft Phase 1") && draftCard.includes("ui-draft@example.com"),
       "保存后邮件草稿出现在客户详情", draftCard.slice(0, 120));
    ok(draftCard.includes("content_hash") && draftCard.includes("待批准"),
       "草稿卡显示 content_hash 与待批准状态", draftCard.slice(0, 160));
    ok(await p.locator('#detail [data-email-del]').count() === 1, "邮件草稿提供编辑/删除操作");
    ok(await p.locator('#detail [data-email-approve]').count() === 1, "待批准草稿有「批准此版本」按钮");
    const pendingApi = await pApi(`/api/customers/${TMPID}/email-outbox`);
    const PENDING_EMAIL_ID = ((pendingApi.body.items || [])[0] || {}).id;
    ok(!!PENDING_EMAIL_ID, "集中审批前可取得 CRM email_outbox ID", PENDING_EMAIL_ID || "");


    // 集中待审批页：不必逐个进入客户详情即可查看、编辑、批准。
    await p.click('.tab[data-view="approvals"]');
    await p.waitForSelector(`#approvalsBody [data-approval-card="${PENDING_EMAIL_ID}"] [data-approval-approve]`, { timeout: 8000 });
    const centralized = await p.locator('#approvalsBody').textContent();
    ok(centralized.includes(TMPNAME) && centralized.includes("UI Draft Phase 1")
       && centralized.includes("ui-draft@example.com"),
       "集中待审批页显示客户 / 主题 / To", centralized.slice(0, 180));
    const approvalCardSel = `#approvalsBody [data-approval-card="${PENDING_EMAIL_ID}"]`;
    ok(await p.locator(`${approvalCardSel} [data-approval-edit]`).count() === 1,
       "集中待审批页提供编辑入口");
    await p.locator(`${approvalCardSel} [data-approval-edit]`).click();
    await p.waitForSelector("#modal #ae_subject", { timeout: 5000 });
    ok((await p.locator("#ae_subject").inputValue()) === "UI Draft Phase 1",
       "集中页编辑弹框加载当前精确草稿版本");
    await p.click("#ae_cancel");
    await p.waitForTimeout(150);
    p.once('dialog', (d) => d.accept());
    await p.locator(`${approvalCardSel} [data-approval-approve]`).click();
    await p.waitForSelector(`${approvalCardSel} [data-approval-revoke]`, { timeout: 8000 });
    const centralApproved = await p.locator('#approvalsBody').textContent();
    ok(centralApproved.includes("已批准，等待第二次发送确认")
       && centralApproved.includes("批准有效"),
       "集中页批准后移入“已批准待发送”，仍未自动发送");
    await p.screenshot({ path: `${OUT}/desktop-email-approvals.png` });

    await p.click('.tab[data-view="customers"]');
    await p.evaluate((id) => selectCustomer(id), TMPID);
    await p.waitForSelector('#detail [data-email-revoke]', { timeout: 8000 });

    // 集中页刚刚已经完成批准；客户详情应同步显示同一审批状态。
    let approvedCard = await p.locator('#emailDraftsBox').textContent();
    ok(approvedCard.includes("批准有效"), "人工批准后卡片显示批准有效");
    const approvedApi = await pApi(`/api/customers/${TMPID}/email-outbox`);
    const approvedRow = (approvedApi.body.items || [])[0] || {};
    ok(approvedRow.approval_valid === true
       && approvedRow.content_hash === approvedRow.approved_content_hash,
       "批准精确绑定 current hash", String(approvedRow.content_hash || '').slice(0, 12));

    // 修改批准后的 Subject → 自动失效，再次出现「批准此版本」。
    await p.click('#detail [data-email-edit]');
    await p.waitForSelector('#modal #m_subject', { timeout: 5000 });
    ok((await p.locator('#modal').textContent()).includes("自动使批准失效"),
       "编辑已批准版本时明确提示批准会失效");
    await p.fill('#m_subject', 'UI Draft Phase 2 Changed');
    await p.click('#m_save');
    await p.waitForSelector('#detail [data-email-approve]', { timeout: 8000 });
    const invalidatedApi = await pApi(`/api/customers/${TMPID}/email-outbox`);
    const invalidatedRow = (invalidatedApi.body.items || [])[0] || {};
    ok(invalidatedRow.approval_valid === false
       && invalidatedRow.approval_status === 'awaiting_approval'
       && invalidatedRow.content_hash !== invalidatedRow.approved_content_hash,
       "修改发送关键字段后批准自动失效");

    // 重新批准后应出现「立即发送」。fake MCP 返回 sent 后，第4步应立即闭环 CRM。
    p.once('dialog', (d) => d.accept());
    await p.click('#detail [data-email-approve]');
    await p.waitForSelector('#detail [data-email-send]', { timeout: 8000 });
    ok(await p.locator('#detail [data-email-send]').count() === 1, "已批准且无计划时间 → 显示「立即发送」");
    const mh = await pApi('/api/email-mcp/health');
    ok(mh.status === 200 && mh.body.service === 'luoke-email-fake',
       "UI 发送回归使用 fake Email MCP", JSON.stringify(mh.body));
    p.once('dialog', (d) => d.accept());
    await p.click('#detail [data-email-send]');
    await p.waitForFunction(() => document.querySelector('#emailDraftsBox')?.textContent.includes('sent'));
    const dispatchedApi = await pApi(`/api/customers/${TMPID}/email-outbox`);
    const dispatchedRow = (dispatchedApi.body.items || [])[0] || {};
    ok(dispatchedRow.status === 'sent' && dispatchedRow.smtp_status === 'sent'
       && dispatchedRow.archive_status === 'archived' && !!dispatchedRow.crm_event_id
       && String(dispatchedRow.smtp_message_id || '').startsWith('<fake-'),
       "点击立即发送后 sent/Message-ID/event 自动回写 CRM", dispatchedRow.status || '');
    ok((await p.locator('#emailDraftsBox').textContent()).includes('邮件已发送'),
       "邮件卡片显示发送结果已闭环");
    ok((await p.locator('#emailDraftsBox').textContent()).includes('external_id'),
       "邮件卡片显示跨服务幂等键 external_id");
    await p.screenshot({ path: `${OUT}/desktop-email-draft.png` });
    ok(await p.locator("#detail .badge.send").count() === 1, "预约发送待办显示「预约发送」徽章");
    const doneBtn = p.locator('#detail [data-done][data-send="1"]');
    ok(await doneBtn.count() === 1, "预约发送待办显示「完成并记录」按钮");
    ok(await p.locator("#detail [data-sendtoggle]").count() === 1, "待办有「预约发送」标记/取消按钮");
    await p.screenshot({ path: `${OUT}/desktop-send-badge.png` });

    // 点「完成并记录」→ 弹「记录实际发送」，只断言不开火（点取消）
    await doneBtn.click();
    await p.waitForSelector("#modal #s_time", { timeout: 5000 });
    const sm = await p.evaluate(() => ({
      time: !!document.querySelector("#modal #s_time"),
      ch: !!document.querySelector("#modal #s_channel"),
      subj: (document.querySelector("#modal #s_subject") || {}).value || "",
    }));
    ok(sm.time && sm.ch, "点「完成并记录」弹出「记录实际发送」框");
    ok(/预约发送/.test(sm.subj), "弹框主题默认带出待办内容", sm.subj.slice(0, 24));
    await p.screenshot({ path: `${OUT}/desktop-send-modal.png` });
    await p.click("#s_cancel");
    await p.waitForTimeout(200);
    ok(await p.locator("#modal #s_time").count() === 0, "取消后弹框关闭（未写数据）");

    // 「＋ 记录互动」表单含「预约发送」勾选
    await p.click("#btnAdd");
    await p.waitForSelector("#modal #f_task_send", { timeout: 5000 });
    ok(await p.locator("#modal #f_task_send").count() === 1, "「记录互动」表单含「预约发送」勾选");
    await p.click("#f_cancel");
    await p.waitForTimeout(200);
  } finally {
    if (TMPID) {
      const d = await pApi(`/api/customers/${TMPID}?confirm=${encodeURIComponent(TMPNAME)}`,
                           { method: "DELETE" });
      ok(d.status === 200, "（预约发送收尾）删除临时客户", `${d.status}`);
    }
  }

  ok(p._errs.length === 0, "桌面视口无控制台错误", p._errs.slice(0, 3).join(" | "));

  await browser.close();

  console.log();
  console.log(fails.length === 0
    ? `全部通过。截图：${OUT}`
    : `失败 ${fails.length} 项：${fails.join(" / ")}`);
  process.exit(fails.length === 0 ? 0 : 1);
})().catch((e) => { console.error("运行失败：", e.message); process.exit(1); });
