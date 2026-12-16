/* Standalone Promotion Origin & Acquisition Channel Statistics Page.
 * Mounted on top-level CRM tab: 晋升统计 (#view-promotion-ledger).
 * Read-only ledger + independent Google Maps status/toggle/run-once controls.
 * Never approves, schedules, or sends any outbound customer message.
 */
(function () {
  "use strict";

  const CHANNEL_STYLES = {
    google_maps:        { bg: "#e0f2fe", fg: "#0369a1", border: "#7dd3fc", label: "Google Maps 独立采集" },
    exhibition:         { bg: "#fef3c7", fg: "#b45309", border: "#fcd34d", label: "展会名录" },
    association:        { bg: "#ede9fe", fg: "#6d28d9", border: "#c4b5fd", label: "行业协会名录" },
    public_directory:   { bg: "#dcfce7", fg: "#15803d", border: "#86efac", label: "公共行业目录" },
    trade_directory:    { bg: "#ffedd5", fg: "#c2410c", border: "#fdba74", label: "贸易/商会名录" },
    hunter_discover_ai: { bg: "#fce7f3", fg: "#be185d", border: "#f9a8d4", label: "Hunter Discover AI" },
    web_search:         { bg: "#f1f5f9", fg: "#334155", border: "#cbd5e1", label: "全网自动搜索" },
    other_discovery:    { bg: "#f3f4f6", fg: "#4b5563", border: "#d1d5db", label: "其他潜客发现" },
  };

  const state = {
    order: "desc",
    origin_channel: "",
    date_from: "",
    date_to: "",
    q: "",
    limit: 50,
    offset: 0,
    total: 0,
    loading: false,
    initialized: false,
    activeTab: "ledger",
    rqDays: 7,
    rqLoaded: false,
  };

  function esc(val) {
    return String(val == null ? "" : val)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function channelBadge(code, label) {
    const st = CHANNEL_STYLES[code] || CHANNEL_STYLES.other_discovery;
    const text = label || st.label || code || "未知";
    return `<span style="display:inline-block;padding:2px 8px;border-radius:999px;font-size:12px;font-weight:600;background:${st.bg};color:${st.fg};border:1px solid ${st.border};white-space:nowrap">${esc(text)}</span>`;
  }

  async function apiJson(url, opts) {
    const resp = await fetch(url, Object.assign({ credentials: "same-origin" }, opts || {}));
    if (!resp.ok) {
      let detail = `HTTP ${resp.status}`;
      try {
        const body = await resp.json();
        if (body && body.detail) detail = String(body.detail);
      } catch (_) {}
      throw new Error(detail);
    }
    return resp.json();
  }

  function openProspectById(candidateId) {
    if (!candidateId) return;
    if (typeof window.setView === "function" && typeof window.renderProspects === "function") {
      window.setView("prospects", { renderProspects: false });
      window.renderProspects({ focusId: candidateId });
    } else {
      window.location.href = `/?view=discovery&prospect=${encodeURIComponent(candidateId)}#prospects`;
    }
  }

  function openCustomerById(customerId) {
    if (!customerId) return;
    if (typeof window.openCustomerDrawer === "function") {
      window.openCustomerDrawer(customerId);
    } else if (typeof window.openCustomerFromAnywhere === "function") {
      window.openCustomerFromAnywhere(customerId);
    } else {
      window.location.href = `/?view=customers&customer=${encodeURIComponent(customerId)}#customers`;
    }
  }

  function renderShell(root) {
    root.innerHTML = `
      <section class="panel" style="padding:16px 18px">
        <div style="display:flex;justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap">
          <div>
            <h2 style="margin:0;font-size:18px;display:inline-block">潜客晋升与采集渠道统计</h2>
            <span class="pill" id="promoLedgerTotalPill" style="margin-left:8px">加载中…</span>
            <div class="faint" style="font-size:12px;margin-top:4px">独立统计页：按原始采集渠道（Google Maps / 展会 / 协会 / Hunter / 全网搜索）查看潜客池储备与历次晋升时间线</div>
          </div>
          <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap">
            <div style="display:inline-flex;border:1px solid #cbd5e1;border-radius:8px;overflow:hidden;background:#f8fafc">
              <button type="button" class="mini primary" id="btnTabPromoLedger" style="border-radius:0;border:0">渠道晋升台账</button>
              <button type="button" class="mini ghost" id="btnTabResearchQuality" style="border-radius:0;border:0">背调质量监控</button>
            </div>
            <button type="button" class="mini ghost" id="btnPromoLedgerRefresh">刷新数据</button>
          </div>
        </div>

        <div id="promoLedgerTabBody">
        <div id="gmapsIndependentBar" style="margin-top:12px;padding:10px 12px;border-radius:8px;background:#f8fafc;border:1px solid #e2e8f0;display:flex;justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap;font-size:12px">
          <div id="gmapsIndependentSummary"><span class="faint">正在读取 Google Maps 独立采集状态…</span></div>
          <div style="display:flex;gap:6px;align-items:center;flex-wrap:wrap">
            <button type="button" class="mini ghost" id="btnGmapsToggle">暂停/恢复</button>
            <button type="button" class="mini primary" id="btnGmapsRunOnce">Google Maps 立即采集一轮</button>
          </div>
        </div>

        <div style="margin-top:14px">
          <div class="faint" style="font-size:12px;margin-bottom:6px">各采集渠道漏斗总览（点击卡片筛选下方晋升明细）：</div>
          <div id="promoLedgerChannelCards" style="display:grid;grid-template-columns:repeat(auto-fill,minmax(210px,1fr));gap:10px"></div>
        </div>

        <div id="promoLedgerMonthBar" class="faint" style="margin-top:12px;font-size:12px;padding:8px 10px;background:#f8fafc;border-radius:6px;border:1px solid #f1f5f9"></div>
        </div>

        <div id="researchQualityTabBody" style="display:none;margin-top:14px">
          <div style="display:flex;justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap;margin-bottom:12px">
            <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap">
              <span id="rqHealthBadge" class="pill">加载中…</span>
              <span id="rqPeriodLabel" class="faint" style="font-size:12px"></span>
            </div>
            <div style="display:flex;gap:6px;align-items:center;flex-wrap:wrap">
              <select id="rqDaysSelect" aria-label="统计周期" style="min-width:105px">
                <option value="7">近 7 天</option>
                <option value="14">近 14 天</option>
                <option value="30">近 30 天</option>
              </select>
              <button type="button" class="mini primary" id="btnRqAuditSample">生成本周 20 家错题抽检清单</button>
            </div>
          </div>
          <div id="rqKpiGrid" style="display:grid;grid-template-columns:repeat(auto-fill,minmax(210px,1fr));gap:10px"></div>
          <div id="rqAlertsBox" style="margin-top:12px"></div>
          <div id="rqCohortsBox" style="margin-top:12px"></div>
          <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(340px,1fr));gap:12px;margin-top:12px">
            <div id="rqChannelTableBox"></div>
            <div id="rqCountryTableBox"></div>
          </div>
          <div id="rqAuditSampleBox" style="margin-top:14px"></div>
        </div>
      </section>

      <section class="panel" id="promoLedgerTableSection" style="margin-top:12px;padding:16px 18px">
        <div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center">
          <select id="promoLedgerOrder" aria-label="按晋升时间排序" style="min-width:135px">
            <option value="desc">最新晋升在前</option>
            <option value="asc">最早晋升在前</option>
          </select>
          <select id="promoLedgerChannel" aria-label="按原始采集渠道筛选" style="min-width:170px">
            <option value="">全部原始渠道</option>
            <option value="google_maps">Google Maps 独立采集</option>
            <option value="exhibition">展会名录</option>
            <option value="association">行业协会名录</option>
            <option value="public_directory">公共行业目录</option>
            <option value="trade_directory">贸易/商会名录</option>
            <option value="hunter_discover_ai">Hunter Discover AI</option>
            <option value="web_search">全网自动搜索</option>
          </select>
          <input type="date" id="promoLedgerDateFrom" aria-label="开始日期" title="开始日期" />
          <span class="faint">至</span>
          <input type="date" id="promoLedgerDateTo" aria-label="结束日期" title="结束日期" />
          <input type="search" id="promoLedgerQ" placeholder="搜公司名 / 域名 / 国家 / CUS / PRO…" style="flex:1;min-width:200px" />
          <button type="button" class="mini primary" id="btnPromoLedgerSearch">查询</button>
          <button type="button" class="mini ghost" id="btnPromoLedgerReset">重置</button>
        </div>

        <div id="promoLedgerScopeHint" class="faint" style="margin-top:8px;font-size:12px;display:none"></div>

        <div style="margin-top:10px;overflow-x:auto">
          <table class="data-table" style="width:100%;border-collapse:collapse;font-size:13px">
            <thead>
              <tr style="border-bottom:1px solid #e2e8f0;text-align:left">
                <th style="padding:8px;white-space:nowrap">晋升时间</th>
                <th style="padding:8px">客户名称（点击查看） &amp; 官网</th>
                <th style="padding:8px;white-space:nowrap">国家</th>
                <th style="padding:8px;white-space:nowrap">原始采集渠道</th>
                <th style="padding:8px;white-space:nowrap">潜客 / 来源明细</th>
                <th style="padding:8px;white-space:nowrap">评分</th>
                <th style="padding:8px;white-space:nowrap">外联 / 归属</th>
              </tr>
            </thead>
            <tbody id="promoLedgerTbody">
              <tr><td colspan="7" class="faint" style="padding:14px 8px">加载中…</td></tr>
            </tbody>
          </table>
        </div>

        <div style="display:flex;justify-content:space-between;align-items:center;margin-top:10px;font-size:12px">
          <span class="faint" id="promoLedgerPageInfo"></span>
          <div style="display:flex;gap:6px">
            <button type="button" class="mini ghost" id="btnPromoPrev">上一页</button>
            <button type="button" class="mini ghost" id="btnPromoNext">下一页</button>
          </div>
        </div>
      </section>
    `;

    root.querySelector("#btnPromoLedgerRefresh").addEventListener("click", () => {
      if (state.activeTab === "quality") {
        loadResearchQuality();
      } else {
        loadAll();
      }
    });
    root.querySelector("#btnTabPromoLedger").addEventListener("click", () => switchTab("ledger"));
    root.querySelector("#btnTabResearchQuality").addEventListener("click", () => switchTab("quality"));
    root.querySelector("#rqDaysSelect").addEventListener("change", (e) => {
      state.rqDays = Number(e.target.value || 7);
      loadResearchQuality();
    });
    root.querySelector("#btnRqAuditSample").addEventListener("click", () => loadResearchAuditSample());
    root.querySelector("#promoLedgerOrder").addEventListener("change", (e) => {
      state.order = e.target.value;
      state.offset = 0;
      loadLedger();
    });
    root.querySelector("#promoLedgerChannel").addEventListener("change", (e) => {
      state.origin_channel = e.target.value;
      state.offset = 0;
      loadLedger();
    });
    root.querySelector("#btnPromoLedgerSearch").addEventListener("click", () => {
      state.date_from = root.querySelector("#promoLedgerDateFrom").value || "";
      state.date_to = root.querySelector("#promoLedgerDateTo").value || "";
      state.q = (root.querySelector("#promoLedgerQ").value || "").trim();
      state.offset = 0;
      loadLedger();
    });
    root.querySelector("#promoLedgerQ").addEventListener("keydown", (e) => {
      if (e.key === "Enter") {
        e.preventDefault();
        root.querySelector("#btnPromoLedgerSearch").click();
      }
    });
    root.querySelector("#btnPromoLedgerReset").addEventListener("click", () => {
      state.order = "desc";
      state.origin_channel = "";
      state.date_from = "";
      state.date_to = "";
      state.q = "";
      state.offset = 0;
      root.querySelector("#promoLedgerOrder").value = "desc";
      root.querySelector("#promoLedgerChannel").value = "";
      root.querySelector("#promoLedgerDateFrom").value = "";
      root.querySelector("#promoLedgerDateTo").value = "";
      root.querySelector("#promoLedgerQ").value = "";
      loadLedger();
    });
    root.querySelector("#btnPromoPrev").addEventListener("click", () => {
      if (state.offset > 0) {
        state.offset = Math.max(0, state.offset - state.limit);
        loadLedger();
      }
    });
    root.querySelector("#btnPromoNext").addEventListener("click", () => {
      if (state.offset + state.limit < state.total) {
        state.offset += state.limit;
        loadLedger();
      }
    });
    root.querySelector("#btnGmapsToggle").addEventListener("click", onToggleGmaps);
    root.querySelector("#btnGmapsRunOnce").addEventListener("click", onRunOnceGmaps);
  }

  async function loadGmapsStatus() {
    const sumEl = document.getElementById("gmapsIndependentSummary");
    const toggleBtn = document.getElementById("btnGmapsToggle");
    const runBtn = document.getElementById("btnGmapsRunOnce");
    if (!sumEl) return;
    try {
      const data = await apiJson("/api/discovery/google-maps/status");
      const persisted = data.persisted || {};
      const quota = (data.provider && data.provider.quota) || {};
      const paused = Boolean(persisted.paused);
      const alive = Boolean(data.worker && data.worker.thread_alive);
      const badge = paused
        ? '<span style="color:#b45309;font-weight:600">已暂停</span>'
        : alive
        ? '<span style="color:#15803d;font-weight:600">独立运行中（每90分钟/轮）</span>'
        : '<span style="color:#64748b">待机</span>';
      const lastTxt = persisted.last_run_at
        ? `最近一轮：${esc(persisted.last_run_at)} · ${esc(persisted.last_country || "-")} · 累计入潜客池 <b>${Number(persisted.total_created || 0)}</b> 家`
        : "尚未执行首轮自动采集";
      const quotaTxt = `Google Places 额度（澜晶独立）：今日(UTC 08:00重置) ${Number(quota.lanjing_daily_used || 0)}/${Number(quota.lanjing_daily_cap || 35)} · 本月 ${Number(quota.used || 0)}/${Number(quota.monthly_cap || 1000)}`;
      sumEl.innerHTML = `<b>Google Maps 独立通道</b>：${badge} ｜ ${lastTxt} ｜ ${quotaTxt}`;
      const readOnlyEmployee = Boolean(data.read_only_employee_view);
      if (readOnlyEmployee) {
        if (toggleBtn) toggleBtn.style.display = "none";
        if (runBtn) runBtn.style.display = "none";
      } else if (toggleBtn) {
        toggleBtn.style.display = "";
        if (runBtn) runBtn.style.display = "";
        toggleBtn.textContent = paused ? "恢复 Google Maps" : "暂停 Google Maps";
        toggleBtn.dataset.paused = paused ? "1" : "0";
      }
    } catch (err) {
      sumEl.innerHTML = `<span class="faint">Google Maps 状态读取失败：${esc(err.message)}</span>`;
    }
  }

  async function onToggleGmaps() {
    const btn = document.getElementById("btnGmapsToggle");
    if (!btn) return;
    const currentlyPaused = btn.dataset.paused === "1";
    btn.disabled = true;
    try {
      await apiJson("/api/discovery/google-maps/toggle", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ paused: !currentlyPaused }),
      });
      await loadGmapsStatus();
    } catch (err) {
      alert("切换 Google Maps 状态失败：" + err.message);
    } finally {
      btn.disabled = false;
    }
  }

  async function onRunOnceGmaps() {
    const btn = document.getElementById("btnGmapsRunOnce");
    const sumEl = document.getElementById("gmapsIndependentSummary");
    if (!btn) return;
    btn.disabled = true;
    const oldLabel = btn.textContent;
    btn.textContent = "采集中…";
    try {
      const res = await apiJson("/api/discovery/google-maps/run-once", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ verify_websites: true }),
      });
      if (sumEl) {
        const msg = res.skipped
          ? `已跳过：${res.skipped}`
          : `完成（${res.country || "-"} / ${res.provider || "-"}）：扫描 ${res.scanned || 0} 家，新入潜客池 ${res.created || 0} 家，去重 ${res.deduped || 0} 家，过滤 ${res.filtered || 0} 家`;
        sumEl.innerHTML = `<span style="color:#0369a1;font-weight:600">${esc(msg)}</span>`;
      }
      setTimeout(loadAll, 1500);
    } catch (err) {
      alert("触发 Google Maps 单轮采集失败：" + err.message);
    } finally {
      btn.disabled = false;
      btn.textContent = oldLabel;
    }
  }

  async function loadLedger() {
    const tbody = document.getElementById("promoLedgerTbody");
    const cardsEl = document.getElementById("promoLedgerChannelCards");
    const monthEl = document.getElementById("promoLedgerMonthBar");
    const pillEl = document.getElementById("promoLedgerTotalPill");
    const scopeHint = document.getElementById("promoLedgerScopeHint");
    const pageInfo = document.getElementById("promoLedgerPageInfo");
    const prevBtn = document.getElementById("btnPromoPrev");
    const nextBtn = document.getElementById("btnPromoNext");
    if (!tbody || state.loading) return;

    state.loading = true;
    tbody.innerHTML = `<tr><td colspan="7" class="faint" style="padding:14px 8px">正在查询晋升台账…</td></tr>`;
    try {
      const params = new URLSearchParams();
      params.set("order", state.order);
      params.set("limit", String(state.limit));
      params.set("offset", String(state.offset));
      if (state.origin_channel) params.set("origin_channel", state.origin_channel);
      if (state.date_from) params.set("date_from", state.date_from);
      if (state.date_to) params.set("date_to", state.date_to);
      if (state.q) params.set("q", state.q);

      const data = await apiJson(`/api/discovery/promotions/ledger?${params.toString()}`);
      state.total = Number(data.total || 0);
      const summary = data.summary || {};
      const byChannel = summary.by_channel || [];
      const byMonth = summary.by_month || [];
      const items = data.items || [];
      const sharedRedacted = Boolean(data.shared_redacted_view);

      if (pillEl) pillEl.textContent = `已晋升 ${state.total} 家`;
      if (scopeHint) {
        if (sharedRedacted) {
          scopeHint.style.display = "block";
          scopeHint.textContent =
            "当前为员工共享视角：本人名下客户可直接点击打开 CRM 客户资料抽屉；其他业务员名下客户点击公司名或潜客编号可查看共享潜客档案，或直接点击域名打开企业官网。";
        } else {
          scopeHint.style.display = "none";
        }
      }

      if (cardsEl) {
        cardsEl.innerHTML = byChannel
          .map((ch) => {
            const st = CHANNEL_STYLES[ch.origin_channel] || CHANNEL_STYLES.other_discovery;
            const active = state.origin_channel === ch.origin_channel;
            const poolN = Number(ch.pool_candidates || 0);
            const promoN = Number(ch.promoted_count || 0);
            const sentN = Number(ch.sent_customers || 0);
            const repN = Number(ch.replied_customers || 0);
            const roiLine = sharedRedacted
              ? `潜客池 <b>${poolN}</b> → 已晋升 <b>${promoN}</b>`
              : `潜客池 <b>${poolN}</b> → 已晋升 <b>${promoN}</b> · 已发 <b>${sentN}</b> · 回复 <b>${repN}</b>`;
            return `<button type="button" data-ledger-channel="${esc(ch.origin_channel)}" style="cursor:pointer;text-align:left;padding:10px 12px;border-radius:10px;background:${active ? st.bg : "#fff"};border:1px solid ${active ? st.fg : "#e2e8f0"};font-size:12px">
              <div style="display:flex;justify-content:space-between;align-items:center;gap:6px">
                <span style="font-weight:700;color:${st.fg}">${esc(ch.origin_label)}</span>
                <span style="font-size:11px;color:${st.fg};opacity:.85">${promoN > 0 ? "已产出" : poolN > 0 ? "潜客池待晋升" : "暂无记录"}</span>
              </div>
              <div style="margin-top:5px;color:#334155">${roiLine}</div>
            </button>`;
          })
          .join("");
        cardsEl.querySelectorAll("button[data-ledger-channel]").forEach((btn) => {
          btn.addEventListener("click", () => {
            const ch = btn.getAttribute("data-ledger-channel") || "";
            state.origin_channel = state.origin_channel === ch ? "" : ch;
            state.offset = 0;
            const sel = document.getElementById("promoLedgerChannel");
            if (sel) sel.value = state.origin_channel;
            loadLedger();
          });
        });
      }

      if (monthEl) {
        if (byMonth.length) {
          monthEl.innerHTML =
            "<b>按月晋升统计：</b>" +
            byMonth
              .slice(0, 8)
              .map((m) => {
                const detail = Object.entries(m.by_channel || {})
                  .map(([k, v]) => `${(CHANNEL_STYLES[k] && CHANNEL_STYLES[k].label) || k} ${v}`)
                  .join(" / ");
                return `<b>${esc(m.month)}</b> (${m.total}家: ${esc(detail)})`;
              })
              .join(" ｜ ");
        } else {
          monthEl.textContent = "按月晋升统计：当前筛选下暂无晋升数据";
        }
      }

      if (!items.length) {
        tbody.innerHTML = `<tr><td colspan="7" class="faint" style="padding:16px 8px">当前筛选条件下暂无已晋升客户（可先点击顶部其他渠道卡片查看，或等待该渠道潜客研究后晋升入库）</td></tr>`;
      } else {
        tbody.innerHTML = items
          .map((it) => {
            const websiteLink = it.domain
              ? `<a href="https://${esc(it.domain)}" target="_blank" rel="noopener noreferrer" style="color:#0369a1;text-decoration:none;margin-left:6px" title="新标签打开企业官网">🌐 ${esc(it.domain)} ↗</a>`
              : "";
            let companyCell = "";
            if (it.customer_id) {
              companyCell = `<div>
                <a href="/?view=customers&customer=${encodeURIComponent(it.customer_id)}#customers" data-open-customer="${esc(it.customer_id)}" style="font-weight:600;color:#0f172a;text-decoration:underline">${esc(it.company_name || it.customer_id)}</a>
              </div>
              <div class="faint" style="font-size:11px;margin-top:2px">
                <a href="/?view=customers&customer=${encodeURIComponent(it.customer_id)}#customers" data-open-customer="${esc(it.customer_id)}" style="color:#475569;text-decoration:underline">${esc(it.customer_id)}</a>${websiteLink}
              </div>`;
            } else if (it.candidate_id) {
              companyCell = `<div>
                <a href="/?view=discovery&prospect=${encodeURIComponent(it.candidate_id)}#prospects" data-open-prospect="${esc(it.candidate_id)}" style="font-weight:600;color:#0f172a;text-decoration:underline" title="打开共享潜客档案">${esc(it.company_name || it.candidate_id)}</a>
              </div>
              <div class="faint" style="font-size:11px;margin-top:2px">
                <a href="/?view=discovery&prospect=${encodeURIComponent(it.candidate_id)}#prospects" data-open-prospect="${esc(it.candidate_id)}" style="color:#475569;text-decoration:underline">查看潜客档案 (${esc(it.candidate_id)})</a>${websiteLink}
              </div>`;
            } else {
              companyCell = `<div style="font-weight:600;color:#0f172a">${esc(it.company_name || "-")}</div><div class="faint" style="font-size:11px;margin-top:2px">${websiteLink || "-"}</div>`;
            }

            const detailChunks = [];
            if (it.source_id) detailChunks.push(`<span>${esc(it.source_id)}</span>`);
            if (it.candidate_id) {
              detailChunks.push(`<a href="/?view=discovery&prospect=${encodeURIComponent(it.candidate_id)}#prospects" data-open-prospect="${esc(it.candidate_id)}" style="color:#475569;text-decoration:underline">${esc(it.candidate_id)}</a>`);
            }
            if (it.discovery_run_id) detailChunks.push(`<span>${esc(it.discovery_run_id)}</span>`);

            const sentBadge =
              it.inbound_events == null && it.sent_emails == null
                ? `<span class="faint">${esc(it.customer_status || "已归属其他业务员")}</span>`
                : it.inbound_events > 0
                ? `<span style="color:#15803d;font-weight:600">已回复 ${it.inbound_events}</span>`
                : it.sent_emails > 0
                ? `<span style="color:#0369a1">已发 ${it.sent_emails} 封</span>`
                : `<span class="faint">${esc(it.customer_status || "待开发")}</span>`;

            return `<tr style="border-bottom:1px solid #f1f5f9">
              <td style="padding:8px;white-space:nowrap;font-variant-numeric:tabular-nums">${esc(it.promoted_at || "-")}</td>
              <td style="padding:8px">${companyCell}</td>
              <td style="padding:8px;white-space:nowrap">${esc(it.country || "-")}</td>
              <td style="padding:8px;white-space:nowrap">${channelBadge(it.origin_channel, it.origin_label)}</td>
              <td style="padding:8px;font-size:11px" class="faint">${detailChunks.join(" / ") || "-"}</td>
              <td style="padding:8px;white-space:nowrap">${Number(it.score || 0)}</td>
              <td style="padding:8px;white-space:nowrap;font-size:12px">${sentBadge}</td>
            </tr>`;
          })
          .join("");

        tbody.querySelectorAll("a[data-open-customer]").forEach((a) => {
          a.addEventListener("click", (e) => {
            if (e.metaKey || e.ctrlKey || e.shiftKey) return;
            e.preventDefault();
            openCustomerById(a.getAttribute("data-open-customer"));
          });
        });
        tbody.querySelectorAll("a[data-open-prospect]").forEach((a) => {
          a.addEventListener("click", (e) => {
            if (e.metaKey || e.ctrlKey || e.shiftKey) return;
            e.preventDefault();
            openProspectById(a.getAttribute("data-open-prospect"));
          });
        });
      }

      if (pageInfo) {
        const start = state.total ? state.offset + 1 : 0;
        const end = Math.min(state.total, state.offset + items.length);
        pageInfo.textContent = `显示第 ${start}–${end} 条 / 共 ${state.total} 条`;
      }
      if (prevBtn) prevBtn.disabled = state.offset <= 0;
      if (nextBtn) nextBtn.disabled = state.offset + state.limit >= state.total;
    } catch (err) {
      tbody.innerHTML = `<tr><td colspan="7" style="padding:14px 8px;color:#b91c1c">加载晋升台账失败：${esc(err.message)}</td></tr>`;
    } finally {
      state.loading = false;
    }
  }

  function switchTab(tab) {
    state.activeTab = tab === "quality" ? "quality" : "ledger";
    const isQuality = state.activeTab === "quality";
    const ledgerBody = document.getElementById("promoLedgerTabBody");
    const ledgerSec = document.getElementById("promoLedgerTableSection");
    const qualityBody = document.getElementById("researchQualityTabBody");
    const btnLedger = document.getElementById("btnTabPromoLedger");
    const btnQuality = document.getElementById("btnTabResearchQuality");
    if (ledgerBody) ledgerBody.style.display = isQuality ? "none" : "";
    if (ledgerSec) ledgerSec.style.display = isQuality ? "none" : "";
    if (qualityBody) qualityBody.style.display = isQuality ? "" : "none";
    if (btnLedger) btnLedger.className = isQuality ? "mini ghost" : "mini primary";
    if (btnQuality) btnQuality.className = isQuality ? "mini primary" : "mini ghost";
    if (isQuality && !state.rqLoaded) {
      loadResearchQuality();
    }
  }

  function fmtPct(v) {
    return v == null ? "—" : `${Number(v).toFixed(1)}%`;
  }

  function fmtDelta(delta, higherIsBetter) {
    if (delta == null) return '<span class="faint">较上期 —</span>';
    const d = Number(delta);
    const sign = d > 0 ? "+" : "";
    const good = higherIsBetter ? d >= 0 : d <= 0;
    const color = d === 0 ? "#64748b" : good ? "#15803d" : "#b91c1c";
    return `<span style="color:${color};font-weight:600">较上期 ${sign}${d.toFixed(1)}pp</span>`;
  }

  async function loadResearchQuality() {
    const kpiEl = document.getElementById("rqKpiGrid");
    const badgeEl = document.getElementById("rqHealthBadge");
    const periodEl = document.getElementById("rqPeriodLabel");
    const alertsEl = document.getElementById("rqAlertsBox");
    const cohortsEl = document.getElementById("rqCohortsBox");
    const chEl = document.getElementById("rqChannelTableBox");
    const ctryEl = document.getElementById("rqCountryTableBox");
    if (!kpiEl) return;
    kpiEl.innerHTML = '<div class="faint" style="padding:10px">正在聚合背调质量指标…</div>';
    try {
      const data = await apiJson(`/api/discovery/research-quality/scorecard?days=${encodeURIComponent(state.rqDays)}`);
      state.rqLoaded = true;
      const healthMap = {
        green: { text: "背调质量：健康", bg: "#dcfce7", fg: "#15803d", bd: "#86efac" },
        yellow: { text: "背调质量：需关注", bg: "#fef3c7", fg: "#b45309", bd: "#fcd34d" },
        red: { text: "背调质量：存在告警", bg: "#fee2e2", fg: "#b91c1c", bd: "#fca5a5" },
      };
      const hm = healthMap[data.overall_health] || healthMap.yellow;
      if (badgeEl) {
        badgeEl.textContent = hm.text;
        badgeEl.style.background = hm.bg;
        badgeEl.style.color = hm.fg;
        badgeEl.style.border = `1px solid ${hm.bd}`;
      }
      if (periodEl) {
        const p = data.period || {};
        periodEl.textContent = `统计窗口：近 ${data.window_days} 天（${String(p.start || "").slice(0, 10)} ~ ${String(p.end || "").slice(0, 10)}）｜商业转化回溯：近 ${data.outcome_window_days} 天`;
      }

      const k = data.kpis || {};
      const wc = data.website_coverage || {};
      const tq = data.triage_quality || {};
      const cp = data.contact_and_procurement || {};
      const co = data.commercial_outcomes || {};
      const card = (title, val, sub, deltaHtml) => `
        <div style="padding:12px 14px;border-radius:8px;border:1px solid #e2e8f0;background:#fff">
          <div class="faint" style="font-size:12px">${esc(title)}</div>
          <div style="font-size:22px;font-weight:700;margin:4px 0">${esc(val)}</div>
          <div style="font-size:12px;color:#475569">${esc(sub)}</div>
          <div style="font-size:11px;margin-top:4px">${deltaHtml}</div>
        </div>`;

      kpiEl.innerHTML = [
        card(
          "1. 官网页面抓回率 (≥1页)",
          fmtPct(k.website_page_1plus_rate && k.website_page_1plus_rate.value),
          `样本 ${wc.total_candidates || 0} 家 · ≥2页 ${fmtPct(wc.page_2plus_rate)} · HTTPS ${fmtPct(wc.https_rate)}`,
          fmtDelta(k.website_page_1plus_rate && k.website_page_1plus_rate.delta_pp, true)
        ),
        card(
          "2. AI 初筛低置信度率 (<0.75)",
          fmtPct(k.triage_low_conf_rate && k.triage_low_conf_rate.value),
          `初筛 ${tq.total_triaged || 0} 家 · uncertain ${fmtPct(tq.uncertain_rate)} · nonbuyer ${fmtPct(tq.nonbuyer_rate)}`,
          fmtDelta(k.triage_low_conf_rate && k.triage_low_conf_rate.delta_pp, false)
        ),
        card(
          "3. CRM 采购背调命中率 (done)",
          fmtPct(k.procurement_hit_rate && k.procurement_hit_rate.value),
          `命中 ${cp.procurement_done || 0} / 完结 ${(cp.procurement_done || 0) + (cp.procurement_done_no_buyer || 0)} · deferred ${fmtPct(cp.procurement_deferred_rate)}`,
          fmtDelta(k.procurement_hit_rate && k.procurement_hit_rate.delta_pp, true)
        ),
        card(
          `4. 新晋升实发硬退信率 (${data.outcome_window_days}天)`,
          fmtPct(co.bounce_rate),
          `实发 ${co.sent_customers || 0} 家 · 退信 ${co.bounced_customers || 0} · 实回复 ${co.replied_customers || 0} (${fmtPct(co.reply_rate)})`,
          `<span class="faint">潜客公邮占比 ${fmtPct(cp.prospect_generic_gateway_rate)} · 实名决策人 ${fmtPct(cp.prospect_named_dm_rate)}</span>`
        ),
      ].join("");

      const alerts = data.alerts || [];
      if (alertsEl) {
        if (!alerts.length) {
          alertsEl.innerHTML = '<div style="padding:10px 12px;border-radius:8px;background:#f0fdf4;border:1px solid #bbf7d0;font-size:12px;color:#15803d">当前周期所有背调质量指标均在健康阈值内，无触发红黄灯告警。</div>';
        } else {
          alertsEl.innerHTML = `<div style="padding:10px 12px;border-radius:8px;background:#fffbeb;border:1px solid #fde68a;font-size:12px">
            <div style="font-weight:700;color:#92400e;margin-bottom:6px">质量红黄灯告警与定向优化建议（${alerts.length} 项）</div>
            ${alerts.map((a) => {
              const isRed = a.severity === "red";
              const tag = isRed
                ? '<span style="padding:1px 6px;border-radius:4px;background:#fee2e2;color:#b91c1c;font-weight:700;margin-right:6px">红灯</span>'
                : '<span style="padding:1px 6px;border-radius:4px;background:#fef3c7;color:#b45309;font-weight:700;margin-right:6px">黄灯</span>';
              return `<div style="margin:4px 0;line-height:1.5">${tag}<b>${esc(a.metric)}</b> = <b>${fmtPct(a.value)}</b>（阈值 ${esc(a.threshold)}%）→ ${esc(a.action_hint)}</div>`;
            }).join("")}
          </div>`;
        }
      }

      if (cohortsEl) {
        const cohorts = co.contact_cohorts || [];
        cohortsEl.innerHTML = `<div style="padding:10px 12px;border-radius:8px;background:#f8fafc;border:1px solid #e2e8f0;font-size:12px">
          <div style="font-weight:600;margin-bottom:6px">商业结果对照（近 ${data.outcome_window_days} 天新晋升客户：三类联系人形态 → 实发回复率 &amp; 退信率）</div>
          <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(200px,1fr));gap:8px">
            ${cohorts.map((c) => `
              <div style="padding:8px 10px;background:#fff;border:1px solid #e2e8f0;border-radius:6px">
                <div style="font-weight:600">${esc(c.label)}</div>
                <div class="faint" style="margin-top:3px">已发 <b>${c.sent}</b> 家 · 回复 <b style="color:#15803d">${c.replied}</b>（${fmtPct(c.reply_rate)}）· 退信 ${c.bounced}（${fmtPct(c.bounce_rate)}）</div>
              </div>`).join("")}
          </div>
        </div>`;
      }

      if (chEl) {
        const webByCh = {};
        (wc.by_channel || []).forEach((r) => { webByCh[r.channel] = r; });
        const triByCh = {};
        (tq.by_channel || []).forEach((r) => { triByCh[r.channel] = r; });
        const prByCh = {};
        (cp.by_channel || []).forEach((r) => { prByCh[r.channel] = r; });
        const allCh = Array.from(new Set([...Object.keys(webByCh), ...Object.keys(triByCh), ...Object.keys(prByCh)]));
        chEl.innerHTML = `<div style="border:1px solid #e2e8f0;border-radius:8px;padding:10px 12px;background:#fff">
          <div style="font-weight:600;font-size:13px;margin-bottom:8px">各采集渠道背调质量（近 ${data.window_days} 天）</div>
          <table style="width:100%;border-collapse:collapse;font-size:12px">
            <thead><tr style="border-bottom:1px solid #e2e8f0;text-align:left">
              <th style="padding:5px 4px">渠道</th>
              <th style="padding:5px 4px">官网抓回</th>
              <th style="padding:5px 4px">非买家率</th>
              <th style="padding:5px 4px">采购命中</th>
            </tr></thead>
            <tbody>${allCh.length ? allCh.map((ch) => {
              const w = webByCh[ch] || {};
              const t = triByCh[ch] || {};
              const p = prByCh[ch] || {};
              const lbl = w.label || t.label || p.label || ch;
              return `<tr style="border-bottom:1px solid #f1f5f9">
                <td style="padding:5px 4px">${channelBadge(ch, lbl)}</td>
                <td style="padding:5px 4px">${w.total ? `${fmtPct(w.page_1plus_rate)} (${w.with_1plus_pages}/${w.total})` : "—"}</td>
                <td style="padding:5px 4px">${t.total ? `${fmtPct(t.nonbuyer_rate)} (${t.nonbuyer}/${t.total})` : "—"}</td>
                <td style="padding:5px 4px">${(p.done || 0) + (p.done_no_buyer || 0) ? `${fmtPct(p.hit_rate)} (${p.done}/${(p.done || 0) + (p.done_no_buyer || 0)})` : "—"}</td>
              </tr>`;
            }).join("") : '<tr><td colspan="4" class="faint" style="padding:8px 4px">暂无数据</td></tr>'}</tbody>
          </table>
        </div>`;
      }

      if (ctryEl) {
        const rows = cp.by_country || [];
        ctryEl.innerHTML = `<div style="border:1px solid #e2e8f0;border-radius:8px;padding:10px 12px;background:#fff">
          <div style="font-weight:600;font-size:13px;margin-bottom:8px">各重点市场采购背调命中率（近 ${data.window_days} 天）</div>
          <table style="width:100%;border-collapse:collapse;font-size:12px">
            <thead><tr style="border-bottom:1px solid #e2e8f0;text-align:left">
              <th style="padding:5px 4px">国家/市场</th>
              <th style="padding:5px 4px">命中 (done)</th>
              <th style="padding:5px 4px">未命中</th>
              <th style="padding:5px 4px">命中率</th>
            </tr></thead>
            <tbody>${rows.length ? rows.map((r) => `<tr style="border-bottom:1px solid #f1f5f9">
              <td style="padding:5px 4px">${esc(r.country)}</td>
              <td style="padding:5px 4px;font-weight:600;color:#15803d">${r.done}</td>
              <td style="padding:5px 4px">${r.done_no_buyer}${r.deferred ? ` <span class="faint">(跳${r.deferred})</span>` : ""}</td>
              <td style="padding:5px 4px;font-weight:600">${fmtPct(r.hit_rate)}</td>
            </tr>`).join("") : '<tr><td colspan="4" class="faint" style="padding:8px 4px">暂无数据</td></tr>'}</tbody>
          </table>
        </div>`;
      }
    } catch (err) {
      kpiEl.innerHTML = `<div style="color:#b91c1c;padding:10px">加载背调质量监控失败：${esc(err.message)}</div>`;
    }
  }

  async function loadResearchAuditSample() {
    const box = document.getElementById("rqAuditSampleBox");
    if (!box) return;
    box.innerHTML = '<div class="faint" style="padding:10px">正在分层抽样 20 家错题复核样本…</div>';
    try {
      const data = await apiJson(`/api/discovery/research-quality/audit-sample?days=${encodeURIComponent(state.rqDays)}&per_bucket=5`);
      const items = data.items || [];
      const bucketNames = {
        procurement_done: "采购命中复核",
        procurement_no_buyer: "漏挖复核 (no_buyer)",
        newly_promoted: "新晋升防误判",
        triage_edge: "初筛边界 (uncertain/nonbuyer)",
      };
      box.innerHTML = `<div style="border:1px solid #e2e8f0;border-radius:8px;padding:12px;background:#fff">
        <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:8px">
          <div style="font-weight:600;font-size:13px">周度分层抽检清单（共 ${items.length} 家，近 ${data.window_days} 天）</div>
          <span class="faint" style="font-size:11px">点击公司直接打开 CRM 档案或潜客详情复核</span>
        </div>
        <div style="overflow-x:auto">
          <table style="width:100%;border-collapse:collapse;font-size:12px">
            <thead><tr style="border-bottom:1px solid #e2e8f0;text-align:left">
              <th style="padding:6px 4px">抽检桶</th>
              <th style="padding:6px 4px">公司 &amp; 国家</th>
              <th style="padding:6px 4px">渠道</th>
              <th style="padding:6px 4px">背调摘要</th>
              <th style="padding:6px 4px">核对重点</th>
            </tr></thead>
            <tbody>${items.map((it) => {
              const linkAttr = it.entity_type === "customer"
                ? `data-rq-open-customer="${esc(it.entity_id)}"`
                : `data-rq-open-prospect="${esc(it.entity_id)}"`;
              return `<tr style="border-bottom:1px solid #f1f5f9">
                <td style="padding:6px 4px;white-space:nowrap"><b>${esc(bucketNames[it.bucket] || it.bucket)}</b></td>
                <td style="padding:6px 4px"><a href="#" ${linkAttr} style="font-weight:600">${esc(it.name)}</a> <span class="faint">(${esc(it.country || "-")})</span><div class="faint">${esc(it.domain || "")}</div></td>
                <td style="padding:6px 4px">${channelBadge(it.channel, it.channel_label)}</td>
                <td style="padding:6px 4px">${esc(it.summary)}</td>
                <td style="padding:6px 4px;color:#475569">${esc(it.audit_question)}</td>
              </tr>`;
            }).join("")}</tbody>
          </table>
        </div>
      </div>`;
      box.querySelectorAll("a[data-rq-open-customer]").forEach((a) => {
        a.addEventListener("click", (e) => { e.preventDefault(); openCustomerById(a.getAttribute("data-rq-open-customer")); });
      });
      box.querySelectorAll("a[data-rq-open-prospect]").forEach((a) => {
        a.addEventListener("click", (e) => { e.preventDefault(); openProspectById(a.getAttribute("data-rq-open-prospect")); });
      });
    } catch (err) {
      box.innerHTML = `<div style="color:#b91c1c;padding:10px">生成抽检清单失败：${esc(err.message)}</div>`;
    }
  }

  function loadAll() {
    loadGmapsStatus();
    loadLedger();
    if (state.activeTab === "quality") {
      loadResearchQuality();
    }
  }

  function ensureMounted() {
    const root = document.getElementById("promotionLedgerPageRoot");
    if (!root) return false;
    if (!state.initialized) {
      state.initialized = true;
      renderShell(root);
    }
    return true;
  }

  function renderPromotionLedger() {
    if (!ensureMounted()) return;
    loadAll();
  }

  window.renderPromotionLedger = renderPromotionLedger;

  function init() {
    if (!ensureMounted()) return;
    const viewEl = document.getElementById("view-promotion-ledger");
    if (viewEl && viewEl.classList.contains("active")) {
      loadAll();
    }
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
