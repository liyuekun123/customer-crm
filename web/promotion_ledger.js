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
          <div style="display:flex;gap:8px;align-items:center">
            <button type="button" class="mini ghost" id="btnPromoLedgerRefresh">刷新数据</button>
          </div>
        </div>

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
      </section>

      <section class="panel" style="margin-top:12px;padding:16px 18px">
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

    root.querySelector("#btnPromoLedgerRefresh").addEventListener("click", () => loadAll());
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

  function loadAll() {
    loadGmapsStatus();
    loadLedger();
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
