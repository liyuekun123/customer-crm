/* Promotion Origin Ledger & Independent Google Maps Acquisition Panel.
 * Self-contained module mounted inside the Prospects (潜客发现) view.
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
    limit: 30,
    offset: 0,
    total: 0,
    loading: false,
    initialized: false,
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
    return `<span style="display:inline-block;padding:2px 7px;border-radius:999px;font-size:12px;font-weight:600;background:${st.bg};color:${st.fg};border:1px solid ${st.border};white-space:nowrap">${esc(text)}</span>`;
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

  function renderShell(root) {
    root.innerHTML = `
      <details id="promotionLedgerDetails" open>
        <summary style="cursor:pointer;display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;list-style:none">
          <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap">
            <b>潜客晋升台账（原始渠道 &amp; 时间线）</b>
            <span class="pill" id="promoLedgerTotalPill">加载中…</span>
            <span class="faint" style="font-size:12px">按晋升时间先后查阅每家入库客户的原始采集方式与后续转化</span>
          </div>
          <button type="button" class="mini ghost" id="btnPromoLedgerRefresh">刷新台账</button>
        </summary>

        <div id="gmapsIndependentBar" style="margin-top:10px;padding:8px 10px;border-radius:8px;background:#f8fafc;border:1px solid #e2e8f0;display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;font-size:12px">
          <div id="gmapsIndependentSummary"><span class="faint">正在读取 Google Maps 独立采集状态…</span></div>
          <div style="display:flex;gap:6px;align-items:center;flex-wrap:wrap">
            <button type="button" class="mini ghost" id="btnGmapsToggle">暂停/恢复</button>
            <button type="button" class="mini primary" id="btnGmapsRunOnce">Google Maps 立即采集一轮</button>
          </div>
        </div>

        <div id="promoLedgerChannelCards" style="display:flex;gap:8px;flex-wrap:wrap;margin-top:10px"></div>

        <div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin-top:10px">
          <select id="promoLedgerOrder" aria-label="按晋升时间排序" style="min-width:130px">
            <option value="desc">最新晋升在前</option>
            <option value="asc">最早晋升在前</option>
          </select>
          <select id="promoLedgerChannel" aria-label="按原始采集渠道筛选" style="min-width:165px">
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
          <input type="search" id="promoLedgerQ" placeholder="搜公司名 / 域名 / CUS / PRO…" style="flex:1;min-width:180px" />
          <button type="button" class="mini primary" id="btnPromoLedgerSearch">查询</button>
          <button type="button" class="mini ghost" id="btnPromoLedgerReset">重置</button>
        </div>

        <div id="promoLedgerMonthBar" class="faint" style="margin-top:8px;font-size:12px"></div>

        <div style="margin-top:8px;overflow-x:auto">
          <table class="data-table" style="width:100%;border-collapse:collapse;font-size:13px">
            <thead>
              <tr style="border-bottom:1px solid #e2e8f0;text-align:left">
                <th style="padding:7px 8px;white-space:nowrap">晋升时间</th>
                <th style="padding:7px 8px">客户 / 域名</th>
                <th style="padding:7px 8px;white-space:nowrap">国家</th>
                <th style="padding:7px 8px;white-space:nowrap">原始采集渠道</th>
                <th style="padding:7px 8px;white-space:nowrap">来源明细</th>
                <th style="padding:7px 8px;white-space:nowrap">评分</th>
                <th style="padding:7px 8px;white-space:nowrap">外联进展</th>
              </tr>
            </thead>
            <tbody id="promoLedgerTbody">
              <tr><td colspan="7" class="faint" style="padding:12px 8px">加载中…</td></tr>
            </tbody>
          </table>
        </div>

        <div style="display:flex;justify-content:space-between;align-items:center;margin-top:8px;font-size:12px">
          <span class="faint" id="promoLedgerPageInfo"></span>
          <div style="display:flex;gap:6px">
            <button type="button" class="mini ghost" id="btnPromoPrev">上一页</button>
            <button type="button" class="mini ghost" id="btnPromoNext">下一页</button>
          </div>
        </div>
      </details>
    `;

    root.querySelector("#btnPromoLedgerRefresh").addEventListener("click", (e) => {
      e.preventDefault();
      e.stopPropagation();
      loadAll();
    });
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
      const quotaTxt = `Google Places 额度：澜晶今日 ${Number(quota.lanjing_daily_used || 0)}/${Number(quota.lanjing_daily_cap || 10)} · 共用月度 ${Number(quota.used || 0)}/${Number(quota.monthly_cap || 1000)}`;
      sumEl.innerHTML = `<b>Google Maps 独立通道</b>：${badge} ｜ ${lastTxt} ｜ ${quotaTxt}`;
      const runBtn = document.getElementById("btnGmapsRunOnce");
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
      setTimeout(loadGmapsStatus, 1500);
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
    const pageInfo = document.getElementById("promoLedgerPageInfo");
    const prevBtn = document.getElementById("btnPromoPrev");
    const nextBtn = document.getElementById("btnPromoNext");
    if (!tbody || state.loading) return;

    state.loading = true;
    tbody.innerHTML = `<tr><td colspan="7" class="faint" style="padding:12px 8px">正在查询晋升台账…</td></tr>`;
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

      if (pillEl) pillEl.textContent = `共 ${state.total} 家`;

      if (cardsEl) {
        if (!byChannel.length) {
          cardsEl.innerHTML = `<span class="faint" style="font-size:12px">当前筛选条件下暂无晋升记录</span>`;
        } else {
          cardsEl.innerHTML = byChannel
            .map((ch) => {
              const st = CHANNEL_STYLES[ch.origin_channel] || CHANNEL_STYLES.other_discovery;
              const active = state.origin_channel === ch.origin_channel;
              return `<button type="button" data-ledger-channel="${esc(ch.origin_channel)}" style="cursor:pointer;text-align:left;padding:6px 10px;border-radius:8px;background:${active ? st.bg : "#fff"};border:1px solid ${active ? st.fg : "#e2e8f0"};font-size:12px">
                <div style="font-weight:600;color:${st.fg}">${esc(ch.origin_label)}</div>
                <div style="margin-top:2px;color:#334155">晋升 <b>${Number(ch.promoted_count || 0)}</b> · 已发 <b>${Number(ch.sent_customers || 0)}</b> · 回复 <b>${Number(ch.replied_customers || 0)}</b></div>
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
      }

      if (monthEl) {
        if (byMonth.length) {
          monthEl.innerHTML =
            "按月统计：" +
            byMonth
              .slice(0, 6)
              .map((m) => {
                const detail = Object.entries(m.by_channel || {})
                  .map(([k, v]) => `${(CHANNEL_STYLES[k] && CHANNEL_STYLES[k].label) || k} ${v}`)
                  .join(" / ");
                return `<b>${esc(m.month)}</b> (${m.total}家: ${esc(detail)})`;
              })
              .join(" ｜ ");
        } else {
          monthEl.textContent = "";
        }
      }

      if (!items.length) {
        tbody.innerHTML = `<tr><td colspan="7" class="faint" style="padding:14px 8px">没有符合条件的晋升记录</td></tr>`;
      } else {
        tbody.innerHTML = items
          .map((it) => {
            const detailParts = [];
            if (it.source_id) detailParts.push(it.source_id);
            if (it.candidate_id) detailParts.push(it.candidate_id);
            if (it.discovery_run_id) detailParts.push(it.discovery_run_id);
            const sentBadge =
              it.inbound_events == null && it.sent_emails == null
                ? `<span class="faint">${esc(it.customer_status || "已归属其他业务员")}</span>`
                : it.inbound_events > 0
                ? `<span style="color:#15803d;font-weight:600">已回复 ${it.inbound_events}</span>`
                : it.sent_emails > 0
                ? `<span style="color:#0369a1">已发 ${it.sent_emails} 封</span>`
                : `<span class="faint">${esc(it.customer_status || "待开发")}</span>`;
            const companyCell = it.customer_id
              ? `<a href="#" data-open-customer="${esc(it.customer_id)}" style="font-weight:600;color:#0f172a;text-decoration:underline">${esc(it.company_name || it.customer_id)}</a>
                 <div class="faint" style="font-size:11px">${esc(it.customer_id)}${it.domain ? " · " + esc(it.domain) : ""}</div>`
              : `<span style="font-weight:600;color:#0f172a">${esc(it.company_name || it.candidate_id || "-")}</span>
                 <div class="faint" style="font-size:11px">${it.domain ? esc(it.domain) : "-"}</div>`;
            return `<tr style="border-bottom:1px solid #f1f5f9">
              <td style="padding:7px 8px;white-space:nowrap;font-variant-numeric:tabular-nums">${esc(it.promoted_at || "-")}</td>
              <td style="padding:7px 8px">${companyCell}</td>
              <td style="padding:7px 8px;white-space:nowrap">${esc(it.country || "-")}</td>
              <td style="padding:7px 8px;white-space:nowrap">${channelBadge(it.origin_channel, it.origin_label)}</td>
              <td style="padding:7px 8px;font-size:11px" class="faint">${esc(detailParts.join(" / ") || "-")}</td>
              <td style="padding:7px 8px;white-space:nowrap">${Number(it.score || 0)}</td>
              <td style="padding:7px 8px;white-space:nowrap;font-size:12px">${sentBadge}</td>
            </tr>`;
          })
          .join("");

        tbody.querySelectorAll("a[data-open-customer]").forEach((a) => {
          a.addEventListener("click", (e) => {
            e.preventDefault();
            const cid = a.getAttribute("data-open-customer");
            if (cid && typeof window.openCustomerDrawer === "function") {
              window.openCustomerDrawer(cid);
            }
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
      tbody.innerHTML = `<tr><td colspan="7" style="padding:12px 8px;color:#b91c1c">加载晋升台账失败：${esc(err.message)}</td></tr>`;
    } finally {
      state.loading = false;
    }
  }

  function loadAll() {
    loadGmapsStatus();
    loadLedger();
  }

  function init() {
    const root = document.getElementById("promotionLedgerPanel");
    if (!root || state.initialized) return;
    state.initialized = true;
    renderShell(root);

    // Load immediately if Prospects view (#view-prospects.active) is visible, or when switched to it
    const prospectsView = document.getElementById("view-prospects") || root.closest("main[id^='view-']");
    const isVisible = () => !prospectsView || prospectsView.classList.contains("active");
    let loadedOnce = false;
    const ensureLoaded = () => {
      loadedOnce = true;
      loadAll();
    };
    if (isVisible()) {
      ensureLoaded();
    }
    const navButtons = document.querySelectorAll("[data-view='prospects'], [data-tab='prospects']");
    navButtons.forEach((btn) => {
      btn.addEventListener("click", () => {
        setTimeout(() => ensureLoaded(), 120);
      });
    });
    if (prospectsView && typeof MutationObserver !== "undefined") {
      const obs = new MutationObserver(() => {
        if (!loadedOnce && isVisible()) {
          ensureLoaded();
        }
      });
      obs.observe(prospectsView, { attributes: true, attributeFilter: ["class"] });
    }
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
