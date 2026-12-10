/* 海关提单异动探测工作台（Customs Radar）
 * 独立分析腾道海关提单数据（独立 PostgreSQL customs_radar_* 表，不与 CRM 老客户去重或联动写入）。
 * 复用 CRM 全局 api()/esc()/toast() 与亮/暗色主题变量，零外部 CDN 依赖（纯 SVG 图表）。
 */
(() => {
  const state = {
    mode: "buyers", // "buyers" | "suppliers" | "batches"
    overview: null,
    buyersData: null,
    batches: [],
    filters: {
      signal: "anomaly",
      market_group: "",
      country: "",
      category: "",
      size_band: "",
      mark: "active",
      q: "",
      sort: "score",
      page: 1,
      page_size: 40,
    },
    selectedBuyer: null,
    drawerData: null,
    drawerShipmentFilter: "",
    supplierQuery: "",
    supplierResult: null,
    supplierList: [],
    importModalOpen: false,
    importPreview: null,
    importFileB64: null,
    importQueue: [],
    importBusy: false,
    importReport: null,
    settingsModalOpen: false,
  };

  const PALETTE = [
    "#3b82f6", "#f59e0b", "#10b981", "#ef4444", "#a855f7",
    "#06b6d4", "#ec4899", "#84cc16",
  ];

  const CAT_LABELS = {
    antioxidant: "抗氧剂",
    uv: "UV 吸收剂",
    hals: "HALS 光稳",
    fr: "阻燃剂",
    ob: "荧光增白剂",
    nucleating: "成核剂",
    rubber: "橡胶助剂",
    inhibitor: "阻聚剂",
    unmatched: "其他/未归类",
  };

  const SIGNAL_META = {
    trial_lcl: { label: "🔥 拼箱/空运试样", cls: "cr-pill-trial" },
    supplier_drop: { label: "⚠️ 老供掉量/断供", cls: "cr-pill-drop" },
    volume_growth: { label: "📈 采购显著放量", cls: "cr-pill-growth" },
    high_price_single: { label: "💰 高价单一依赖", cls: "cr-pill-price" },
    normal: { label: "常规采购", cls: "cr-pill-normal" },
  };

  const COLUMN_LABELS = [
    ["trade_date", "交易日期 *", true],
    ["buyer_raw", "采购商/进口商 *", true],
    ["seller_raw", "供应商/出口商", false],
    ["buyer_country", "目的国/进口国", false],
    ["seller_country", "起运国/原产国", false],
    ["hs_code", "HS 编码", false],
    ["product_desc", "英文产品描述", false],
    ["weight_net", "净重", false],
    ["weight_gross", "毛重", false],
    ["weight_unit", "重量单位", false],
    ["value_usd", "金额 (USD)", false],
    ["unit_price", "单价", false],
    ["transport_mode", "运输方式", false],
    ["qty_text", "数量/包装", false],
    ["port_loading", "起运港", false],
    ["port_unloading", "目的港", false],
    ["bl_no", "提单号/报关单号", false],
  ];

  function _esc(v) {
    if (typeof esc === "function") return esc(v);
    return String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  }

  function _toast(msg) {
    if (typeof toast === "function") toast(msg);
    else console.log("[CustomsRadar]", msg);
  }

  async function reqJson(url, opts = {}) {
    const r = await fetch(url, {
      credentials: "same-origin",
      headers: { "Content-Type": "application/json", ...(opts.headers || {}) },
      ...opts,
    });
    const text = await r.text();
    let data = {};
    try { data = text ? JSON.parse(text) : {}; } catch (_) { data = { detail: text }; }
    if (!r.ok) {
      throw new Error(data.detail || data.message || `HTTP ${r.status}`);
    }
    return data;
  }

  function ensureStyles() {
    if (document.getElementById("customsRadarStyles")) return;
    const style = document.createElement("style");
    style.id = "customsRadarStyles";
    style.textContent = `
      .cr-wrap { display:flex; flex-direction:column; gap:14px; padding-bottom:32px; }
      .cr-header { display:flex; flex-wrap:wrap; align-items:center; justify-content:space-between; gap:10px; }
      .cr-title-group h2 { margin:0; font-size:18px; display:flex; align-items:center; gap:8px; }
      .cr-title-group .cr-sub { font-size:12px; opacity:.72; margin-top:3px; }
      .cr-actions { display:flex; flex-wrap:wrap; gap:8px; align-items:center; }
      .cr-kpis { display:grid; grid-template-columns:repeat(auto-fit, minmax(145px, 1fr)); gap:10px; }
      .cr-kpi { background:var(--panel-2, rgba(127,127,127,.08)); border:1px solid var(--border, rgba(127,127,127,.22)); border-radius:10px; padding:10px 12px; cursor:pointer; transition:border-color .15s; }
      .cr-kpi:hover { border-color:#3b82f6; }
      .cr-kpi .v { font-size:21px; font-weight:700; line-height:1.2; }
      .cr-kpi .k { font-size:12px; opacity:.75; margin-top:4px; }
      .cr-bar { display:flex; flex-wrap:wrap; gap:8px; align-items:center; }
      .cr-chips { display:flex; flex-wrap:wrap; gap:6px; align-items:center; }
      .cr-chip { padding:4px 11px; border-radius:999px; border:1px solid var(--border, rgba(127,127,127,.3)); background:transparent; color:inherit; cursor:pointer; font-size:12px; }
      .cr-chip.active { background:#2563eb; border-color:#2563eb; color:#fff; font-weight:600; }
      .cr-chip:hover:not(.active) { border-color:#3b82f6; }
      .cr-table-wrap { width:100%; overflow-x:auto; border:1px solid var(--border, rgba(127,127,127,.22)); border-radius:10px; background:var(--panel, transparent); }
      .cr-table { width:100%; border-collapse:collapse; font-size:13px; }
      .cr-table th, .cr-table td { padding:10px 11px; border-bottom:1px solid var(--border, rgba(127,127,127,.16)); text-align:left; vertical-align:middle; }
      .cr-table th { font-size:12px; opacity:.75; font-weight:600; white-space:nowrap; background:var(--panel-2, rgba(127,127,127,.06)); }
      .cr-table tbody tr.cr-row { cursor:pointer; transition:background .12s; }
      .cr-table tbody tr.cr-row:hover { background:rgba(59,130,246,.08); }
      .cr-table tbody tr.cr-row.selected { background:rgba(59,130,246,.16); }
      .cr-score { display:inline-flex; align-items:center; justify-content:center; min-width:36px; height:24px; padding:0 7px; border-radius:6px; font-weight:700; font-size:12px; }
      .cr-score-hi { background:rgba(239,68,68,.18); color:#ef4444; border:1px solid rgba(239,68,68,.35); }
      .cr-score-md { background:rgba(245,158,11,.18); color:#d97706; border:1px solid rgba(245,158,11,.35); }
      .cr-score-lo { background:rgba(59,130,246,.16); color:#3b82f6; border:1px solid rgba(59,130,246,.3); }
      .cr-score-zero { background:rgba(127,127,127,.12); opacity:.7; }
      .cr-pill { display:inline-block; padding:2px 8px; border-radius:999px; font-size:11px; font-weight:600; white-space:nowrap; }
      .cr-pill-trial { background:rgba(239,68,68,.16); color:#ef4444; }
      .cr-pill-drop { background:rgba(245,158,11,.16); color:#d97706; }
      .cr-pill-growth { background:rgba(16,185,129,.16); color:#10b981; }
      .cr-pill-price { background:rgba(59,130,246,.16); color:#3b82f6; }
      .cr-pill-normal { background:rgba(127,127,127,.14); opacity:.8; }
      .cr-grade-tag { display:inline-block; padding:1px 6px; border-radius:4px; font-size:11px; background:var(--panel-2, rgba(127,127,127,.14)); border:1px solid var(--border, rgba(127,127,127,.22)); margin:1px 2px 1px 0; }
      .cr-diag { font-size:12px; line-height:1.45; max-width:360px; }
      .cr-row-acts { display:flex; gap:4px; flex-wrap:nowrap; }
      .cr-icon-btn { padding:3px 7px; font-size:12px; border-radius:6px; border:1px solid var(--border, rgba(127,127,127,.26)); background:transparent; color:inherit; cursor:pointer; }
      .cr-icon-btn:hover { border-color:#3b82f6; }
      .cr-icon-btn.starred { background:rgba(245,158,11,.2); border-color:#f59e0b; color:#f59e0b; }
      .cr-drawer-backdrop { position:fixed; inset:0; background:rgba(0,0,0,.45); z-index:920; display:flex; justify-content:flex-end; }
      .cr-drawer { width:min(760px, 96vw); height:100vh; overflow-y:auto; background:var(--bg, #161a21); color:inherit; border-left:1px solid var(--border, rgba(127,127,127,.3)); padding:18px 20px 40px; box-shadow:-8px 0 32px rgba(0,0,0,.35); display:flex; flex-direction:column; gap:14px; }
      .cr-modal-backdrop { position:fixed; inset:0; background:rgba(0,0,0,.55); z-index:940; display:flex; align-items:center; justify-content:center; padding:16px; }
      .cr-modal { width:min(820px, 96vw); max-height:90vh; overflow-y:auto; background:var(--bg, #161a21); color:inherit; border:1px solid var(--border, rgba(127,127,127,.3)); border-radius:12px; padding:18px 20px; box-shadow:0 16px 48px rgba(0,0,0,.45); display:flex; flex-direction:column; gap:12px; }
      .cr-dropzone { border:2px dashed var(--border, rgba(127,127,127,.45)); border-radius:10px; padding:26px 18px; text-align:center; cursor:pointer; background:var(--panel-2, rgba(127,127,127,.06)); transition:border-color .15s, background .15s; }
      .cr-dropzone.dragover { border-color:#3b82f6; background:rgba(59,130,246,.12); }
      .cr-map-grid { display:grid; grid-template-columns:repeat(auto-fill, minmax(220px, 1fr)); gap:8px; }
      .cr-map-item { display:flex; flex-direction:column; gap:3px; font-size:12px; }
      .cr-chart-card { background:var(--panel-2, rgba(127,127,127,.06)); border:1px solid var(--border, rgba(127,127,127,.2)); border-radius:10px; padding:12px; }
      .cr-chart-title { font-size:13px; font-weight:600; margin-bottom:8px; display:flex; justify-content:space-between; align-items:center; }
      .cr-legend { display:flex; flex-wrap:wrap; gap:10px; margin-top:8px; font-size:11px; }
      .cr-legend-item { display:inline-flex; align-items:center; gap:5px; }
      .cr-swatch { width:10px; height:10px; border-radius:2px; display:inline-block; }
      .cr-empty-card { background:var(--panel-2, rgba(127,127,127,.06)); border:1px solid var(--border, rgba(127,127,127,.24)); border-radius:12px; padding:24px; display:flex; flex-direction:column; gap:12px; }
      .cr-steps { display:grid; grid-template-columns:repeat(auto-fit, minmax(210px, 1fr)); gap:10px; }
      .cr-step { background:var(--panel, rgba(127,127,127,.06)); border:1px solid var(--border, rgba(127,127,127,.2)); border-radius:8px; padding:12px; font-size:12px; line-height:1.5; }
      .cr-health-grid { display:grid; grid-template-columns:repeat(auto-fit, minmax(115px, 1fr)); gap:8px; }
      .cr-health-box { background:var(--panel-2, rgba(127,127,127,.1)); border-radius:8px; padding:8px 10px; text-align:center; }
      .cr-health-box b { font-size:18px; display:block; }
      .cr-health-box span { font-size:11px; opacity:.78; }
      .cr-settings-grid { display:grid; grid-template-columns:repeat(auto-fill, minmax(220px, 1fr)); gap:10px; }
      .cr-field { display:flex; flex-direction:column; gap:4px; font-size:12px; }
      .cr-field input, .cr-field select { padding:6px 8px; border-radius:6px; border:1px solid var(--border, rgba(127,127,127,.3)); background:var(--panel-2, transparent); color:inherit; }
      .cr-pager { display:flex; align-items:center; justify-content:space-between; font-size:12px; padding:8px 2px; }
      .cr-vuln { color:#ef4444; font-weight:700; }
    `;
    document.head.appendChild(style);
  }

  function formatDiagnosis(metrics) {
    if (!metrics || typeof metrics !== "object") return "常规稳定采购";
    const parts = [];
    if (metrics.trial) {
      const t = metrics.trial;
      const mode = t.air ? "空运" : "小批";
      parts.push(`🔥 近${t.days_ago}天向新供 <b>${_esc(t.seller)}</b> ${mode}试单 ${t.weight_kg}kg`);
    }
    if (metrics.drop) {
      const d = metrics.drop;
      if (Number(d.drop_pct || 0) >= 99.9) {
        parts.push(`⚠️ 原主供 <b>${_esc(d.seller)}</b>(占${d.share_pct}%) 已沉默${d.silent_days}天`);
      } else {
        parts.push(`⚠️ 原主供 <b>${_esc(d.seller)}</b> 出货骤降${d.drop_pct}%`);
      }
    }
    if (metrics.growth) {
      const g = metrics.growth;
      parts.push(`📈 近半年放量 +${g.growth_pct}%(+${g.delta_tons}t)`);
    }
    if (metrics.high_price) {
      const h = metrics.high_price;
      const prem = h.premium_pct != null ? `均价高于中位+${h.premium_pct}%` : "国际原厂单一依赖";
      parts.push(`💰 <b>${_esc(h.seller)}</b> 占${h.share_pct}% · ${prem}`);
    }
    return parts.length ? parts.join("<br/>") : "<span class='faint'>常规稳定采购</span>";
  }

  function renderSparklineSvg(points) {
    const arr = Array.isArray(points) && points.length ? points : [];
    if (!arr.length) return "<span class='faint'>—</span>";
    const w = 112, h = 28, pad = 2;
    const maxV = Math.max(1, ...arr.map((p) => Number(p.kg || 0)));
    const bw = Math.max(4, Math.floor((w - pad * 2) / arr.length) - 2);
    const bars = arr.map((p, idx) => {
      const val = Number(p.kg || 0);
      const bh = val > 0 ? Math.max(2, Math.round((val / maxV) * (h - pad * 2))) : 1;
      const x = pad + idx * (bw + 2);
      const y = h - pad - bh;
      const fill = val > 0 ? (idx >= arr.length - 2 ? "#f59e0b" : "#3b82f6") : "rgba(127,127,127,0.22)";
      return `<rect x="${x}" y="${y}" width="${bw}" height="${bh}" rx="1.5" fill="${fill}"><title>${_esc(p.m)}: ${(val / 1000).toFixed(2)} t (${Math.round(val)} kg)</title></rect>`;
    }).join("");
    return `<svg width="${w}" height="${h}" viewBox="0 0 ${w} ${h}" style="display:block">${bars}</svg>`;
  }

  function renderStackedChartSvg(stacked) {
    if (!stacked || !stacked.months || !stacked.months.length) {
      return "<div class='faint'>暂无月度供应商分布数据</div>";
    }
    const months = stacked.months;
    const legend = stacked.legend || [];
    const colorMap = {};
    legend.forEach((l, i) => { colorMap[l.key] = l.key === "__OTHER__" ? "#64748b" : PALETTE[i % PALETTE.length]; });

    const W = Math.max(580, months.length * 30 + 60);
    const H = 200;
    const padL = 44, padR = 14, padT = 14, padB = 34;
    const plotW = W - padL - padR;
    const plotH = H - padT - padB;
    const maxKg = Math.max(1, ...months.map((m) => Number(m.total_kg || 0)));
    const step = plotW / months.length;
    const bw = Math.max(10, Math.min(22, step - 6));

    // Y axis gridlines
    const grids = [0, 0.25, 0.5, 0.75, 1].map((frac) => {
      const y = padT + plotH * (1 - frac);
      const lbl = ((maxKg * frac) / 1000).toFixed(1) + "t";
      return `<line x1="${padL}" y1="${y}" x2="${W - padR}" y2="${y}" stroke="rgba(127,127,127,0.18)" stroke-dasharray="3,3"/>
              <text x="${padL - 5}" y="${y + 3}" text-anchor="end" font-size="10" fill="currentColor" opacity="0.65">${lbl}</text>`;
    }).join("");

    const bars = months.map((m, i) => {
      const cx = padL + i * step + (step - bw) / 2;
      let accY = padT + plotH;
      const rects = [];
      for (const leg of legend) {
        const val = Number((m.segments || {})[leg.key] || 0);
        if (val <= 0) continue;
        const bh = Math.max(2, (val / maxKg) * plotH);
        accY -= bh;
        rects.push(
          `<rect x="${cx.toFixed(1)}" y="${accY.toFixed(1)}" width="${bw}" height="${bh.toFixed(1)}" fill="${colorMap[leg.key]}" rx="1">
            <title>${_esc(m.month)} · ${_esc(leg.label)}: ${(val / 1000).toFixed(2)} t (${Math.round(val)} kg)</title>
          </rect>`
        );
      }
      const showLbl = months.length <= 14 || i % 2 === 0 || i === months.length - 1;
      const xLbl = showLbl
        ? `<text x="${(cx + bw / 2).toFixed(1)}" y="${H - 12}" text-anchor="middle" font-size="10" fill="currentColor" opacity="0.7">${_esc(m.month.slice(2))}</text>`
        : "";
      return rects.join("") + xLbl;
    }).join("");

    const legendHtml = legend.map((l) =>
      `<span class="cr-legend-item"><span class="cr-swatch" style="background:${colorMap[l.key]}"></span>${_esc(l.label)}</span>`
    ).join("");

    return `
      <div style="overflow-x:auto">
        <svg width="${W}" height="${H}" viewBox="0 0 ${W} ${H}" style="display:block;max-width:100%">${grids}${bars}</svg>
      </div>
      <div class="cr-legend">${legendHtml}</div>
    `;
  }

  function renderPriceChartSvg(points, peerMedian) {
    if (!points || !points.length) {
      return "<div class='faint'>该买家提单暂无有效单价记录（欧美船运提单常不含单价，不影响试样/断供探测）</div>";
    }
    const W = 620, H = 155, padL = 48, padR = 18, padT = 14, padB = 28;
    const plotW = W - padL - padR, plotH = H - padT - padB;
    const allPrices = points.map((p) => Number(p.price)).concat(peerMedian != null ? [Number(peerMedian)] : []);
    const minP = Math.max(0, Math.min(...allPrices) * 0.85);
    const maxP = Math.max(minP + 0.5, Math.max(...allPrices) * 1.12);
    const yOf = (v) => padT + plotH * (1 - (v - minP) / (maxP - minP));
    const xOf = (i) => points.length === 1 ? padL + plotW / 2 : padL + (i / (points.length - 1)) * plotW;

    const grids = [0, 0.5, 1].map((f) => {
      const val = minP + (maxP - minP) * f;
      const y = yOf(val);
      return `<line x1="${padL}" y1="${y}" x2="${W - padR}" y2="${y}" stroke="rgba(127,127,127,0.18)" stroke-dasharray="3,3"/>
              <text x="${padL - 6}" y="${y + 3}" text-anchor="end" font-size="10" fill="currentColor" opacity="0.65">$${val.toFixed(2)}</text>`;
    }).join("");

    const medLine = peerMedian != null
      ? `<line x1="${padL}" y1="${yOf(peerMedian)}" x2="${W - padR}" y2="${yOf(peerMedian)}" stroke="#10b981" stroke-width="1.6" stroke-dasharray="5,4"/>
         <text x="${W - padR}" y="${yOf(peerMedian) - 4}" text-anchor="end" font-size="10" fill="#10b981">同国同品类中位价 $${Number(peerMedian).toFixed(2)}/kg</text>`
      : "";

    const pathD = points.map((p, i) => `${i === 0 ? "M" : "L"}${xOf(i).toFixed(1)},${yOf(p.price).toFixed(1)}`).join(" ");
    const dots = points.map((p, i) => {
      const above = peerMedian != null && p.price > peerMedian * 1.15;
      return `<circle cx="${xOf(i).toFixed(1)}" cy="${yOf(p.price).toFixed(1)}" r="4" fill="${above ? "#ef4444" : "#3b82f6"}">
        <title>${_esc(p.date)} · ${_esc(p.seller)}: $${p.price}/kg (${p.weight_kg} kg)</title>
      </circle>`;
    }).join("");

    const firstLbl = `<text x="${padL}" y="${H - 8}" font-size="10" fill="currentColor" opacity="0.65">${_esc(points[0].date)}</text>`;
    const lastLbl = `<text x="${W - padR}" y="${H - 8}" text-anchor="end" font-size="10" fill="currentColor" opacity="0.65">${_esc(points[points.length - 1].date)}</text>`;

    return `<div style="overflow-x:auto"><svg width="${W}" height="${H}" viewBox="0 0 ${W} ${H}" style="display:block;max-width:100%">
      ${grids}${medLine}
      <path d="${pathD}" fill="none" stroke="#3b82f6" stroke-width="1.8" opacity="0.8"/>
      ${dots}${firstLbl}${lastLbl}
    </svg></div>`;
  }

  function buildFilterQuery() {
    const f = state.filters;
    const p = new URLSearchParams();
    p.set("signal", f.signal);
    if (f.market_group) p.set("market_group", f.market_group);
    if (f.country) p.set("country", f.country);
    if (f.category) p.set("category", f.category);
    if (f.size_band) p.set("size_band", f.size_band);
    p.set("mark", f.mark);
    if (f.q) p.set("q", f.q);
    p.set("sort", f.sort);
    p.set("page", String(f.page));
    p.set("page_size", String(f.page_size));
    return p.toString();
  }

  async function fetchAll() {
    const [ov, buyers] = await Promise.all([
      reqJson("/api/customs-radar/overview"),
      reqJson("/api/customs-radar/buyers?" + buildFilterQuery()),
    ]);
    state.overview = ov;
    state.buyersData = buyers;
  }

  async function refreshBuyersOnly() {
    state.buyersData = await reqJson("/api/customs-radar/buyers?" + buildFilterQuery());
    render();
  }

  async function loadBatches() {
    const res = await reqJson("/api/customs-radar/batches");
    state.batches = res.items || [];
    render();
  }

  async function loadSuppliers(q = "") {
    state.supplierQuery = q;
    const listRes = await reqJson("/api/customs-radar/suppliers?limit=60" + (q ? "&q=" + encodeURIComponent(q) : ""));
    state.supplierList = listRes.items || [];
    if (q.trim()) {
      state.supplierResult = await reqJson("/api/customs-radar/supplier-buyers?q=" + encodeURIComponent(q.trim()));
    } else {
      state.supplierResult = null;
    }
    render();
  }

  async function openBuyerDrawer(buyerNorm) {
    state.selectedBuyer = buyerNorm;
    state.drawerShipmentFilter = "";
    state.drawerData = null;
    render();
    try {
      state.drawerData = await reqJson("/api/customs-radar/buyers/" + encodeURIComponent(buyerNorm));
    } catch (err) {
      _toast("加载买家详情失败：" + err.message);
      state.selectedBuyer = null;
    }
    render();
  }

  function closeDrawer() {
    state.selectedBuyer = null;
    state.drawerData = null;
    render();
  }

  function fileToBase64(file) {
    return new Promise((resolve, reject) => {
      const reader = new FileReader();
      reader.onload = () => {
        const res = String(reader.result || "");
        const idx = res.indexOf(",");
        resolve(idx >= 0 ? res.slice(idx + 1) : res);
      };
      reader.onerror = () => reject(new Error("读取文件失败"));
      reader.readAsDataURL(file);
    });
  }

  async function handleFilesChosen(fileList) {
    const files = Array.from(fileList || []);
    if (!files.length) return;
    state.importReport = null;
    if (files.length === 1) {
      state.importBusy = true;
      state.importQueue = [];
      render();
      try {
        const b64 = await fileToBase64(files[0]);
        state.importFileB64 = b64;
        state.importPreview = await reqJson("/api/customs-radar/imports/preview", {
          method: "POST",
          body: JSON.stringify({ filename: files[0].name, content_b64: b64 }),
        });
      } catch (err) {
        _toast("预览失败：" + err.message);
        state.importPreview = null;
      } finally {
        state.importBusy = false;
        render();
      }
      return;
    }

    // Multi-file direct batch commit (auto-mapping)
    state.importBusy = true;
    state.importPreview = null;
    render();
    const summary = { files: 0, raw_rows: 0, inserted_rows: 0, duplicate_rows: 0, forwarder_rows: 0, noise_rows: 0, excluded_country_rows: 0, errors: [] };
    for (const f of files) {
      try {
        const b64 = await fileToBase64(f);
        const res = await reqJson("/api/customs-radar/imports/commit", {
          method: "POST",
          body: JSON.stringify({ filename: f.name, content_b64: b64 }),
        });
        summary.files += 1;
        summary.raw_rows += res.raw_rows || 0;
        summary.inserted_rows += res.inserted_rows || 0;
        summary.duplicate_rows += res.duplicate_rows || 0;
        summary.forwarder_rows += res.forwarder_rows || 0;
        summary.noise_rows += res.noise_rows || 0;
        summary.excluded_country_rows += res.excluded_country_rows || 0;
      } catch (err) {
        summary.errors.push(`${f.name}: ${err.message}`);
      }
    }
    state.importReport = summary;
    state.importBusy = false;
    await fetchAll();
    render();
  }

  async function commitPreviewImport() {
    if (!state.importPreview || !state.importFileB64) return;
    const colMap = {};
    document.querySelectorAll("[data-cr-colmap]").forEach((sel) => {
      const k = sel.dataset.crColmap;
      const v = sel.value;
      colMap[k] = v === "" ? null : Number(v);
    });
    state.importBusy = true;
    render();
    try {
      const res = await reqJson("/api/customs-radar/imports/commit", {
        method: "POST",
        body: JSON.stringify({
          filename: state.importPreview.filename,
          content_b64: state.importFileB64,
          column_map: colMap,
          header_row_index: state.importPreview.header_row_index,
        }),
      });
      state.importReport = { files: 1, ...res, errors: [] };
      state.importPreview = null;
      state.importFileB64 = null;
      _toast(`导入完成：新入库 ${res.inserted_rows} 条提单`);
      await fetchAll();
    } catch (err) {
      _toast("导入失败：" + err.message);
    } finally {
      state.importBusy = false;
      render();
    }
  }

  function renderEmptyGuide() {
    return `
      <div class="cr-empty-card">
        <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:10px">
          <div>
            <h3 style="margin:0 0 4px">海关提单基线库当前为空</h3>
            <div class="faint" style="font-size:13px">本模块完全独立于 CRM 老客户库（不做去重、不自动发信），只分析腾道导出的海关提单，抓“正在换供应商”的高意向买家。</div>
          </div>
          <button type="button" class="primary" data-cr-action="open-import">📤 立即拖入腾道 Excel / CSV</button>
        </div>
        <div class="cr-steps">
          <div class="cr-step"><b>第 1 步 · 建基线（1 次）</b><br/>在腾道按《澜晶腾道精准拉数清单》导出过去 <b>18–24 个月</b> 的核心助剂 HS 明细（.xlsx 或 .csv），一次拖入即可自动拼接。</div>
          <div class="cr-step"><b>第 2 步 · 每 60 天补数</b><br/>每 60 天在腾道拉一次 <b>最近 90 天</b> 增量（重叠 30 天自动按提单去重），精准捕获拼箱/空运试样与老供断供。</div>
          <div class="cr-step"><b>第 3 步 · 大厂事件秒反查</b><br/>遇到 BASF / Songwon / 同行停产涨价，切到「🎯 大厂/竞品反查」1 秒拉出全部受影响海外买家。</div>
        </div>
        <details>
          <summary style="cursor:pointer;font-size:12px;font-weight:600">📋 腾道导出必勾 15 列字段速查（展开对照）</summary>
          <div style="font-size:12px;margin-top:8px;line-height:1.7;opacity:.88">
            1. 交易日期 · 2. 采购商/进口商名称 · 3. 目的国 · 4. 供应商/出口商名称 · 5. 起运国 · 6. HS 编码 · 7. <b>英文产品描述（最关键）</b> · 8. 净重 · 9. 毛重 · 10. 重量单位 · 11. 金额 (USD) · 12. 单价 · 13. 运输方式（海/空） · 14. 起运港/目的港 · 15. 提单号/报关单号<br/>
            <span class="faint">提示：系统自动兼容腾道中英文表头、自动跳过前 1–3 行标题横幅、自动剔除货代/TO ORDER/PVC 热稳定剂杂货和禁联国。</span>
          </div>
        </details>
      </div>
    `;
  }

  function renderBuyersView() {
    const ov = state.overview || {};
    const f = state.filters;
    const data = state.buyersData || { total: 0, items: [] };
    const sigCounts = ov.signal_counts || {};

    if ((ov.active_shipments || 0) === 0 && f.mark === "active") {
      return renderEmptyGuide();
    }

    const signalTabs = [
      ["anomaly", `全部异动 (${ov.any_anomaly_buyers || 0})`],
      ["trial_lcl", `🔥 拼箱/空运试样 (${sigCounts.trial_lcl || 0})`],
      ["supplier_drop", `⚠️ 老供掉量/断供 (${sigCounts.supplier_drop || 0})`],
      ["volume_growth", `📈 采购放量 (${sigCounts.volume_growth || 0})`],
      ["high_price_single", `💰 高价单一依赖 (${sigCounts.high_price_single || 0})`],
      ["all", `全部买家 (${ov.total_buyers || 0})`],
      ["starred", "⭐ 已收藏"],
    ];

    const marketPills = [
      ["", "", "全部市场"],
      ["focus_5", "", "重点5区(越韩马新欧)"],
      ["", "Vietnam", "越南"],
      ["", "South Korea", "韩国"],
      ["", "Malaysia", "马来西亚"],
      ["", "Singapore", "新加坡"],
      ["europe_11", "", "欧洲11国"],
    ];

    const sizePills = [
      ["", "全部体量"],
      ["smb_sweet", "中小黄金段(5–200t)"],
      ["micro", "小微(<5t)"],
      ["large", "大厂(>200t)"],
    ];

    const rowsHtml = (data.items || []).map((it) => {
      const meta = SIGNAL_META[it.primary_signal] || SIGNAL_META.normal;
      const sc = Number(it.score_total || 0);
      const scCls = sc >= 40 ? "cr-score-hi" : sc >= 20 ? "cr-score-md" : sc > 0 ? "cr-score-lo" : "cr-score-zero";
      const grades = (it.grades || []).slice(0, 4).map((g) => `<span class="cr-grade-tag">${_esc(g)}</span>`).join("")
        + ((it.grades || []).length > 4 ? `<span class="faint" style="font-size:11px">+${it.grades.length - 4}</span>` : "");
      const cats = (it.categories || []).map((c) => CAT_LABELS[c] || c).join(" / ");
      const selected = state.selectedBuyer === it.buyer_norm ? "selected" : "";
      const starCls = it.mark_status === "starred" ? "starred" : "";
      return `
        <tr class="cr-row ${selected}" data-cr-open-buyer="${_esc(it.buyer_norm)}">
          <td>
            <div style="display:flex;align-items:center;gap:6px">
              <span class="cr-score ${scCls}">${sc}</span>
              <span class="cr-pill ${meta.cls}">${meta.label}</span>
            </div>
          </td>
          <td>
            <div style="font-weight:600;display:flex;align-items:center;gap:6px">
              <span>${_esc(it.buyer_display)}</span>
              <button type="button" class="cr-icon-btn" title="复制公司名" data-cr-copy="${_esc(it.buyer_display)}">📋</button>
            </div>
            <div class="faint" style="font-size:11px;margin-top:2px">
              ${_esc(it.buyer_country || "未知国家")} · ${cats ? _esc(cats) : "助剂相关"}
              ${it.mark_note ? ` · <span style="color:#f59e0b">📝 ${_esc(it.mark_note)}</span>` : ""}
            </div>
            <div style="margin-top:3px">${grades}</div>
          </td>
          <td class="cr-diag">${formatDiagnosis(it.signal_metrics)}</td>
          <td>
            ${renderSparklineSvg(it.sparkline_12m)}
            <div class="faint" style="font-size:11px;margin-top:2px">
              约 <b>${it.est_annual_tons}</b> t/年 · ${it.shipment_count}票/${it.supplier_count}供
            </div>
          </td>
          <td style="white-space:nowrap;font-size:12px">${_esc(it.last_date || "—")}</td>
          <td>
            <div class="cr-row-acts">
              <button type="button" class="cr-icon-btn ${starCls}" title="收藏重点跟进" data-cr-mark="${_esc(it.buyer_norm)}" data-cr-status="${it.mark_status === "starred" ? "normal" : "starred"}">⭐</button>
              <button type="button" class="cr-icon-btn" title="${it.mark_status === "ignored" ? "恢复显示" : "忽略"}" data-cr-mark="${_esc(it.buyer_norm)}" data-cr-status="${it.mark_status === "ignored" ? "normal" : "ignored"}">${it.mark_status === "ignored" ? "↩" : "✕"}</button>
              <button type="button" class="cr-icon-btn" title="标记为货代/物流并永久过滤" data-cr-block-fwd="${_esc(it.buyer_norm)}">🚫</button>
            </div>
          </td>
        </tr>
      `;
    }).join("");

    const totalPages = Math.max(1, Math.ceil((data.total || 0) / f.page_size));
    return `
      <div class="cr-chips">
        ${signalTabs.map(([k, lbl]) => `<button type="button" class="cr-chip ${f.signal === k ? "active" : ""}" data-cr-signal="${k}">${lbl}</button>`).join("")}
        <button type="button" class="cr-chip ${f.mark === "ignored" ? "active" : ""}" data-cr-toggle-ignored="1">查看已忽略</button>
      </div>
      <div class="cr-bar">
        <div class="cr-chips">
          ${marketPills.map(([mg, ct, lbl]) => {
            const act = f.market_group === mg && f.country === ct;
            return `<button type="button" class="cr-chip ${act ? "active" : ""}" data-cr-mkt-group="${mg}" data-cr-mkt-country="${ct}">${lbl}</button>`;
          }).join("")}
        </div>
        <div class="cr-chips">
          ${sizePills.map(([sb, lbl]) => `<button type="button" class="cr-chip ${f.size_band === sb ? "active" : ""}" data-cr-size="${sb}">${lbl}</button>`).join("")}
        </div>
      </div>
      <div class="cr-bar">
        <input id="crSearchInput" type="search" value="${_esc(f.q)}" placeholder="搜买家名 / 国家 / 牌号(如 UV-531) / 供应商名…" style="min-width:260px;flex:1;padding:6px 10px;border-radius:6px;border:1px solid var(--border,rgba(127,127,127,.3));background:var(--panel-2,transparent);color:inherit"/>
        <select id="crCatSelect" style="padding:6px 8px;border-radius:6px;border:1px solid var(--border,rgba(127,127,127,.3));background:var(--panel-2,transparent);color:inherit">
          <option value="">全部品类</option>
          ${Object.entries(CAT_LABELS).filter(([k]) => k !== "unmatched").map(([k, lbl]) => `<option value="${k}" ${f.category === k ? "selected" : ""}>${lbl}</option>`).join("")}
        </select>
        <select id="crSortSelect" style="padding:6px 8px;border-radius:6px;border:1px solid var(--border,rgba(127,127,127,.3));background:var(--panel-2,transparent);color:inherit">
          <option value="score" ${f.sort === "score" ? "selected" : ""}>按异动总分</option>
          <option value="tons" ${f.sort === "tons" ? "selected" : ""}>按年采购吨位</option>
          <option value="recent" ${f.sort === "recent" ? "selected" : ""}>按最近提单日</option>
          <option value="shipments" ${f.sort === "shipments" ? "selected" : ""}>按历史票数</option>
        </select>
      </div>
      <div class="cr-table-wrap">
        <table class="cr-table">
          <thead>
            <tr>
              <th>异动分 & 主信号</th>
              <th>买家 / 国家 / 识别牌号</th>
              <th>换供应商诊断（点行看堆叠图与原始提单）</th>
              <th>近12月节奏 & 体量</th>
              <th>末次提单</th>
              <th>操作</th>
            </tr>
          </thead>
          <tbody>
            ${rowsHtml || `<tr><td colspan="6" style="text-align:center;padding:28px;opacity:.7">当前筛选条件下暂无买家，可切换“全部买家”或放宽国家/体量筛选</td></tr>`}
          </tbody>
        </table>
      </div>
      <div class="cr-pager">
        <span>共 <b>${data.total || 0}</b> 家买家 · 第 ${f.page} / ${totalPages} 页</span>
        <div style="display:flex;gap:6px">
          <button type="button" class="mini ghost" ${f.page <= 1 ? "disabled" : ""} data-cr-page="${f.page - 1}">上一页</button>
          <button type="button" class="mini ghost" ${f.page >= totalPages ? "disabled" : ""} data-cr-page="${f.page + 1}">下一页</button>
        </div>
      </div>
    `;
  }

  function renderSuppliersView() {
    const quickChips = ["BASF", "SONGWON", "SI GROUP", "ADEKA", "CLARIANT", "ALBEMARLE", "RIANLON", "SUQIAN UNITECH"];
    const res = state.supplierResult;
    let bodyHtml = "";
    if (res && res.buyers && res.buyers.length) {
      bodyHtml = `
        <div class="cr-chart-card">
          <div class="cr-chart-title">
            <span>反查结果：「${_esc(res.query)}」 → 共 <b>${res.total_buyers}</b> 家海外买家（其中 <span class="cr-vuln">${res.vulnerable_buyers} 家单一依赖 ≥80%</span>）</span>
            <span class="faint" style="font-size:11px">命中抬头：${_esc((res.matched_sellers || []).slice(0, 4).join(" / "))}</span>
          </div>
          <div class="cr-table-wrap">
            <table class="cr-table">
              <thead><tr><th>海外买家 / 国家</th><th>向该供采购吨位 / 票数</th><th>对该供依赖度</th><th>识别牌号</th><th>均价</th><th>末次提单</th></tr></thead>
              <tbody>
                ${res.buyers.map((b) => `
                  <tr class="cr-row" data-cr-open-buyer="${_esc(b.buyer_norm)}">
                    <td><b>${_esc(b.buyer_display)}</b><div class="faint" style="font-size:11px">${_esc(b.buyer_country || "未知")} · 约 ${b.est_annual_tons} t/年</div></td>
                    <td><b>${b.supplier_tons} t</b> (${b.supplier_shipments} 票)</td>
                    <td>${b.single_source_vulnerable ? `<span class="cr-vuln">🔴 ${b.dependency_pct}% 单一依赖</span>` : `${b.dependency_pct}%`}</td>
                    <td>${(b.grades || []).map((g) => `<span class="cr-grade-tag">${_esc(g)}</span>`).join("") || "—"}</td>
                    <td>${b.avg_price != null ? `$${b.avg_price}/kg` : "—"}</td>
                    <td>${_esc(b.last_date)}</td>
                  </tr>
                `).join("")}
              </tbody>
            </table>
          </div>
        </div>
      `;
    } else if (res && res.query) {
      bodyHtml = `<div class="empty">基线库中暂未命中发货人「${_esc(res.query)}」的记录。</div>`;
    }

    const listRows = (state.supplierList || []).map((s) => `
      <tr class="cr-row" data-cr-pick-supplier="${_esc(s.seller_display)}">
        <td><b>${_esc(s.seller_display)}</b> ${s.seller_tier === "tier1_global" ? '<span class="cr-pill cr-pill-price">国际原厂</span>' : s.seller_tier === "asia_peer" ? '<span class="cr-pill cr-pill-growth">亚洲同行</span>' : ""}</td>
        <td>${_esc(s.seller_country || "—")}</td>
        <td><b>${s.buyer_count}</b> 家</td>
        <td>${s.total_tons} t (${s.shipments} 票)</td>
        <td>${_esc(s.first_date)} ~ ${_esc(s.last_date)}</td>
      </tr>
    `).join("");

    return `
      <div class="cr-bar">
        <input id="crSupSearchInput" type="search" value="${_esc(state.supplierQuery)}" placeholder="输入停产/涨价大厂或同行名（如 BASF / SONGWON / RIANLON），回车秒拉海外买家…" style="flex:1;min-width:280px;padding:7px 10px;border-radius:6px;border:1px solid var(--border,rgba(127,127,127,.3));background:var(--panel-2,transparent);color:inherit"/>
        <button type="button" class="primary" data-cr-action="run-supplier-search">反查受影响买家</button>
      </div>
      <div class="cr-chips">
        <span class="faint" style="font-size:12px">快捷反查：</span>
        ${quickChips.map((c) => `<button type="button" class="cr-chip ${state.supplierQuery.toUpperCase() === c ? "active" : ""}" data-cr-pick-supplier="${c}">${c}</button>`).join("")}
      </div>
      ${bodyHtml}
      <div class="cr-table-wrap">
        <table class="cr-table">
          <thead><tr><th>基线库内发货人/供应商（点行反查买家）</th><th>起运国</th><th>海外买家数</th><th>累计出口量</th><th>活跃区间</th></tr></thead>
          <tbody>${listRows || `<tr><td colspan="5" style="text-align:center;padding:24px;opacity:.7">暂无供应商数据，请先导入腾道提单</td></tr>`}</tbody>
        </table>
      </div>
    `;
  }

  function renderBatchesView() {
    const rows = (state.batches || []).map((b) => `
      <tr>
        <td><b>${_esc(b.filename)}</b><div class="faint" style="font-size:11px">${_esc(b.batch_id)} · ${_esc(b.uploaded_at)}</div></td>
        <td>${_esc(b.min_trade_date || "—")} ~ ${_esc(b.max_trade_date || "—")}</td>
        <td>读入 ${b.raw_rows} / <b>新入库 ${b.inserted_rows}</b> / 去重 ${b.duplicate_rows}</td>
        <td>货代 ${b.forwarder_rows} / 杂货 ${b.noise_rows} / 禁联国 ${b.excluded_country_rows}</td>
        <td><button type="button" class="mini ghost" style="color:#ef4444" data-cr-del-batch="${_esc(b.batch_id)}">删除整批并重算</button></td>
      </tr>
    `).join("");
    return `
      <div class="cr-table-wrap">
        <table class="cr-table">
          <thead><tr><th>导入文件名 / 批次</th><th>提单日期覆盖</th><th>入库与去重统计</th><th>自动清洗剔除</th><th>操作</th></tr></thead>
          <tbody>${rows || `<tr><td colspan="5" style="text-align:center;padding:24px;opacity:.7">暂无导入批次记录</td></tr>`}</tbody>
        </table>
      </div>
    `;
  }

  function renderDrawer() {
    if (!state.selectedBuyer) return "";
    const d = state.drawerData;
    if (!d) {
      return `<div class="cr-drawer-backdrop" data-cr-close-drawer="1"><div class="cr-drawer"><div class="empty">加载供应商切换透视数据…</div></div></div>`;
    }
    const b = d.buyer;
    const shipFilter = (state.drawerShipmentFilter || "").trim().toLowerCase();
    const filteredShips = (d.shipments || []).filter((s) => {
      if (!shipFilter) return true;
      return `${s.seller_display} ${s.product_desc} ${s.hs_code} ${(s.matched_grades || []).join(" ")}`.toLowerCase().includes(shipFilter);
    });

    const supRows = (d.suppliers || []).map((s) => {
      const stBadge = s.status === "new_trial"
        ? '<span class="cr-pill cr-pill-trial">新晋试单</span>'
        : s.status === "silent_drop"
          ? `<span class="cr-pill cr-pill-drop">沉默 ${s.silent_days}天</span>`
          : '<span class="cr-pill cr-pill-growth">活跃供应</span>';
      return `<tr>
        <td><b>${_esc(s.seller_display)}</b><div class="faint" style="font-size:11px">${_esc(s.seller_country || "—")}</div></td>
        <td>${stBadge}</td>
        <td><b>${s.share_pct}%</b> (${s.total_tons}t / ${s.shipments}票)</td>
        <td>${s.avg_price != null ? `$${s.avg_price}/kg` : "—"}</td>
        <td style="font-size:11px">${_esc(s.first_date)} ~ ${_esc(s.last_date)}</td>
      </tr>`;
    }).join("");

    const shipRows = filteredShips.slice(0, 80).map((s) => `
      <tr>
        <td style="white-space:nowrap">${_esc(s.trade_date)}</td>
        <td><b>${_esc(s.seller_display)}</b><div class="faint" style="font-size:11px">${_esc(s.seller_country || "")} · ${_esc(s.transport_mode)}</div></td>
        <td><code>${_esc(s.hs_code)}</code><div style="font-size:11px;max-width:260px;word-break:break-word">${_esc(s.product_desc)}</div></td>
        <td style="white-space:nowrap">${s.weight_kg != null ? `${s.weight_kg} kg` : "—"}<div class="faint" style="font-size:11px">${s.unit_price_usd_kg != null ? `$${s.unit_price_usd_kg}/kg` : ""}</div></td>
      </tr>
    `).join("");

    return `
      <div class="cr-drawer-backdrop" data-cr-close-drawer="1">
        <div class="cr-drawer" onclick="event.stopPropagation()">
          <div style="display:flex;justify-content:space-between;align-items:flex-start;gap:10px">
            <div>
              <h3 style="margin:0;font-size:17px">${_esc(b.buyer_display)}</h3>
              <div class="faint" style="font-size:12px;margin-top:3px">
                ${_esc(b.buyer_country || "未知国家")} · 约 <b>${b.est_annual_tons} t/年</b> · ${b.shipment_count} 票 / ${b.supplier_count} 家供应商 · 锚点日 ${_esc(d.anchor_date)}
              </div>
              <div style="margin-top:6px">${formatDiagnosis(b.signal_metrics)}</div>
            </div>
            <button type="button" class="mini ghost" data-cr-close-drawer="1">关闭 ✕</button>
          </div>

          <div class="cr-chart-card">
            <div class="cr-chart-title">
              <span>📊 供应商份额迁移月度堆叠图（按重量 kg）</span>
              <span class="faint" style="font-size:11px">悬停柱块查看精确吨数</span>
            </div>
            ${renderStackedChartSvg(d.stacked_series)}
          </div>

          <div class="cr-chart-card">
            <div class="cr-chart-title">
              <span>💰 采购单价走势 vs 同国同品类中位价</span>
              <span class="faint" style="font-size:11px">${d.peer_median_price != null ? `参考中位价 $${d.peer_median_price}/kg` : "样本不足"}</span>
            </div>
            ${renderPriceChartSvg(d.price_series, d.peer_median_price)}
          </div>

          <div class="cr-chart-card">
            <div class="cr-chart-title"><span>🏭 历史合作供应商状态明细</span></div>
            <div class="cr-table-wrap">
              <table class="cr-table" style="font-size:12px">
                <thead><tr><th>供应商</th><th>状态</th><th>份额/总量</th><th>均价</th><th>合作时间</th></tr></thead>
                <tbody>${supRows}</tbody>
              </table>
            </div>
          </div>

          <div class="cr-chart-card">
            <div class="cr-chart-title"><span>📝 人工标记与备注（仅存于海关分析表，不改 CRM 客户表）</span></div>
            <div class="cr-bar">
              <input id="crDrawerNote" type="text" value="${_esc(b.mark_note || "")}" placeholder="记录跟进想法或客户判断…" style="flex:1;padding:6px 8px;border-radius:6px;border:1px solid var(--border,rgba(127,127,127,.3));background:var(--panel,transparent);color:inherit"/>
              <button type="button" class="mini primary" data-cr-save-note="${_esc(b.buyer_norm)}">保存备注</button>
              <button type="button" class="mini ghost" data-cr-mark="${_esc(b.buyer_norm)}" data-cr-status="${b.mark_status === "starred" ? "normal" : "starred"}">${b.mark_status === "starred" ? "取消收藏" : "⭐ 重点收藏"}</button>
              <button type="button" class="mini ghost" style="color:#ef4444" data-cr-block-fwd="${_esc(b.buyer_norm)}">🚫 标为货代</button>
            </div>
          </div>

          <div class="cr-chart-card">
            <div class="cr-chart-title">
              <span>📄 原始英文提单明细（共 ${d.shipments_total} 票，展示最近 ${filteredShips.length} 票）</span>
              <input id="crDrawerShipFilter" type="search" value="${_esc(state.drawerShipmentFilter)}" placeholder="过滤供应商/牌号/货描…" style="width:190px;padding:4px 8px;font-size:12px;border-radius:6px;border:1px solid var(--border,rgba(127,127,127,.3));background:var(--panel,transparent);color:inherit"/>
            </div>
            <div class="cr-table-wrap">
              <table class="cr-table" style="font-size:12px">
                <thead><tr><th>日期</th><th>发货人 / 运输</th><th>HS & 原始英文货描</th><th>重量 / 单价</th></tr></thead>
                <tbody>${shipRows}</tbody>
              </table>
            </div>
          </div>
        </div>
      </div>
    `;
  }

  function renderImportModal() {
    if (!state.importModalOpen) return "";
    const prev = state.importPreview;
    const rep = state.importReport;

    let body = "";
    if (state.importBusy) {
      body = `<div class="empty">正在流式解析提单、去重清洗并重算 4 类异动评分，请稍候…</div>`;
    } else if (rep) {
      body = `
        <div class="cr-chart-card">
          <div class="cr-chart-title"><span>✅ 导入与清洗体检报告（${rep.files || 1} 个文件）</span></div>
          <div class="cr-health-grid">
            <div class="cr-health-box"><b>${rep.raw_rows || 0}</b><span>原始读取</span></div>
            <div class="cr-health-box"><b style="color:#10b981">${rep.inserted_rows || 0}</b><span>新入库</span></div>
            <div class="cr-health-box"><b>${rep.duplicate_rows || 0}</b><span>重叠去重</span></div>
            <div class="cr-health-box"><b>${rep.forwarder_rows || 0}</b><span>剔除货代</span></div>
            <div class="cr-health-box"><b>${rep.noise_rows || 0}</b><span>剔除杂货</span></div>
            <div class="cr-health-box"><b>${rep.excluded_country_rows || 0}</b><span>剔除禁联国</span></div>
          </div>
          ${(rep.errors || []).length ? `<div style="margin-top:10px;color:#ef4444;font-size:12px">失败明细：${_esc(rep.errors.join("；"))}</div>` : ""}
        </div>
        <div style="display:flex;justify-content:flex-end;gap:8px">
          <button type="button" class="ghost" data-cr-action="reset-import">继续导入下一批</button>
          <button type="button" class="primary" data-cr-action="close-import">完成并查看异动榜单</button>
        </div>
      `;
    } else if (prev) {
      const headers = prev.headers || [];
      const sug = prev.suggested_map || {};
      const optsHtml = (selectedIdx) =>
        `<option value="">— 不映射 —</option>`
        + headers.map((h, i) => `<option value="${i}" ${selectedIdx === i ? "selected" : ""}>[${i + 1}] ${_esc(h)}</option>`).join("");
      const sampleHead = headers.slice(0, 8).map((h) => `<th>${_esc(h)}</th>`).join("");
      const sampleBody = (prev.sample_rows || []).slice(0, 4).map((r) =>
        `<tr>${r.slice(0, 8).map((c) => `<td>${_esc(c).slice(0, 40)}</td>`).join("")}</tr>`
      ).join("");

      body = `
        <div style="font-size:13px">
          文件：<b>${_esc(prev.filename)}</b> · 检测到 <b>${prev.total_data_rows}</b> 行数据（表头位于第 ${prev.header_row_index + 1} 行）
          ${(prev.missing_required || []).length ? `<span style="color:#ef4444;margin-left:8px">⚠ 请补选必填列：${_esc(prev.missing_required.join(", "))}</span>` : `<span style="color:#10b981;margin-left:8px">✓ 关键列已自动匹配</span>`}
        </div>
        <div class="cr-map-grid">
          ${COLUMN_LABELS.map(([key, lbl]) => `
            <label class="cr-map-item">
              <span>${lbl}</span>
              <select data-cr-colmap="${key}">${optsHtml(sug[key])}</select>
            </label>
          `).join("")}
        </div>
        <div class="cr-table-wrap">
          <table class="cr-table" style="font-size:11px">
            <thead><tr>${sampleHead}</tr></thead>
            <tbody>${sampleBody}</tbody>
          </table>
        </div>
        <div style="display:flex;justify-content:flex-end;gap:8px">
          <button type="button" class="ghost" data-cr-action="reset-import">重选文件</button>
          <button type="button" class="primary" data-cr-action="commit-import">确认映射并导入分析</button>
        </div>
      `;
    } else {
      body = `
        <div class="cr-dropzone" id="crDropZone">
          <div style="font-size:28px;margin-bottom:6px">📂</div>
          <div style="font-weight:600;margin-bottom:4px">拖拽腾道 .xlsx / .csv 文件到这里，或点击选择文件</div>
          <div class="faint" style="font-size:12px">选 1 个文件可预览并微调列映射；一次选多个文件将自动映射批量入库（重叠 30 天提单自动幂等去重）</div>
          <input id="crFileInput" type="file" accept=".xlsx,.csv,.txt" multiple style="display:none"/>
        </div>
      `;
    }

    return `
      <div class="cr-modal-backdrop" data-cr-action="close-import">
        <div class="cr-modal" onclick="event.stopPropagation()">
          <div style="display:flex;justify-content:space-between;align-items:center">
            <h3 style="margin:0">📤 导入腾道海关提单（.xlsx / .csv）</h3>
            <button type="button" class="mini ghost" data-cr-action="close-import">关闭 ✕</button>
          </div>
          ${body}
        </div>
      </div>
    `;
  }

  function renderSettingsModal() {
    if (!state.settingsModalOpen || !state.overview) return "";
    const s = state.overview.settings || {};
    const bl = state.overview.blocklist || [];
    const fields = [
      ["trial_window_days", "试样时间窗（天）", s.trial_window_days],
      ["trial_max_kg", "拼箱试样重量上限（kg）", s.trial_max_kg],
      ["trial_min_history_shipments", "试样买家最少历史票数", s.trial_min_history_shipments],
      ["drop_silent_days", "老供断供沉默天数（天）", s.drop_silent_days],
      ["drop_pct_threshold", "老供掉量判定降幅（%）", s.drop_pct_threshold],
      ["core_supplier_min_share", "主力供应商最低占比（0–1）", s.core_supplier_min_share],
      ["growth_pct_threshold", "采购放量同比增幅（%）", s.growth_pct_threshold],
      ["growth_min_delta_kg", "采购放量最小增量（kg）", s.growth_min_delta_kg],
      ["single_supplier_share", "单一依赖占比门槛（0–1）", s.single_supplier_share],
      ["high_price_premium_pct", "高价溢价判定门槛（%）", s.high_price_premium_pct],
    ];
    const manualBl = bl.filter((x) => x.source === "manual");
    return `
      <div class="cr-modal-backdrop" data-cr-action="close-settings">
        <div class="cr-modal" onclick="event.stopPropagation()">
          <div style="display:flex;justify-content:space-between;align-items:center">
            <h3 style="margin:0">⚙ 异动探测阈值 & 自定义黑名单</h3>
            <button type="button" class="mini ghost" data-cr-action="close-settings">关闭 ✕</button>
          </div>
          <div class="cr-settings-grid">
            ${fields.map(([k, lbl, val]) => `
              <label class="cr-field">
                <span>${lbl}</span>
                <input type="number" step="any" data-cr-setting="${k}" value="${val ?? ""}"/>
              </label>
            `).join("")}
          </div>
          <div style="display:flex;justify-content:flex-end;gap:8px">
            <button type="button" class="primary" data-cr-action="save-settings">保存阈值并立即重算</button>
          </div>
          <hr style="border:none;border-top:1px solid var(--border,rgba(127,127,127,.2))"/>
          <div style="font-size:13px;font-weight:600">自定义货代 / 杂货过滤黑名单（内置 ${bl.length - manualBl.length} 条种子规则 + ${manualBl.length} 条手动规则）</div>
          <div class="cr-bar">
            <select id="crBlKind" style="padding:6px 8px;border-radius:6px;border:1px solid var(--border,rgba(127,127,127,.3));background:var(--panel-2,transparent);color:inherit">
              <option value="forwarder_name">货代/物流抬头词</option>
              <option value="noise_keyword">无关杂货货描词</option>
            </select>
            <input id="crBlPattern" type="text" placeholder="输入关键词（如某报关行或无关化学品名）…" style="flex:1;padding:6px 8px;border-radius:6px;border:1px solid var(--border,rgba(127,127,127,.3));background:var(--panel-2,transparent);color:inherit"/>
            <button type="button" class="mini primary" data-cr-action="add-blocklist">添加并重算</button>
          </div>
          <div class="cr-chips">
            ${manualBl.map((x) => `<span class="cr-grade-tag">${x.kind === "forwarder_name" ? "货代" : "杂货"}: ${_esc(x.pattern)} <a href="#" data-cr-del-bl="${x.id}" style="color:#ef4444;text-decoration:none;margin-left:4px">✕</a></span>`).join("") || "<span class='faint' style='font-size:12px'>暂无手动新增规则</span>"}
          </div>
        </div>
      </div>
    `;
  }

  function render() {
    ensureStyles();
    const root = document.getElementById("customsRadarBody");
    if (!root) return;
    const ov = state.overview || { active_shipments: 0, total_buyers: 0, any_anomaly_buyers: 0, signal_counts: {} };
    const sc = ov.signal_counts || {};
    const exportQs = buildFilterQuery();

    root.innerHTML = `
      <div class="cr-wrap">
        <div class="cr-header">
          <div class="cr-title-group">
            <h2>🚢 海关提单异动探测 <span class="cr-pill cr-pill-normal" style="font-weight:500">独立海关分析 · 不改 CRM 老客户库</span></h2>
            <div class="cr-sub">
              数据覆盖：${_esc(ov.min_trade_date || "—")} ~ <b>${_esc(ov.max_trade_date || "尚无数据")}</b>（相对各国最新提单日锚定，防延迟误报） · 已导入 ${ov.batch_count || 0} 批
            </div>
          </div>
          <div class="cr-actions">
            <button type="button" class="primary" data-cr-action="open-import">📤 导入腾道表</button>
            <button type="button" class="mini ${state.mode === "buyers" ? "primary" : "ghost"}" data-cr-mode="buyers">异动雷达</button>
            <button type="button" class="mini ${state.mode === "suppliers" ? "primary" : "ghost"}" data-cr-mode="suppliers">🎯 大厂/竞品反查</button>
            <button type="button" class="mini ${state.mode === "batches" ? "primary" : "ghost"}" data-cr-mode="batches">📦 批次管理</button>
            <button type="button" class="mini ghost" data-cr-action="open-settings">⚙ 阈值设置</button>
            <a class="mini ghost" style="text-decoration:none" href="/api/customs-radar/export/xlsx?${exportQs}">⬇ Excel</a>
            <a class="mini ghost" style="text-decoration:none" href="/api/customs-radar/export/html?${exportQs}" target="_blank">📄 离线战报</a>
          </div>
        </div>

        <div class="cr-kpis">
          <div class="cr-kpi" data-cr-kpi-signal="all"><div class="v">${ov.active_shipments || 0}</div><div class="k">有效基线提单 / ${ov.total_buyers || 0} 家买家</div></div>
          <div class="cr-kpi" data-cr-kpi-signal="trial_lcl"><div class="v" style="color:#ef4444">${sc.trial_lcl || 0}</div><div class="k">🔥 拼箱/空运试样（正在换二供）</div></div>
          <div class="cr-kpi" data-cr-kpi-signal="supplier_drop"><div class="v" style="color:#f59e0b">${sc.supplier_drop || 0}</div><div class="k">⚠️ 老供应商掉量 / 断供</div></div>
          <div class="cr-kpi" data-cr-kpi-signal="volume_growth"><div class="v" style="color:#10b981">${sc.volume_growth || 0}</div><div class="k">📈 近半年采购显著放量</div></div>
          <div class="cr-kpi" data-cr-kpi-signal="high_price_single"><div class="v" style="color:#3b82f6">${sc.high_price_single || 0}</div><div class="k">💰 高价 / 原厂单一依赖</div></div>
        </div>

        ${state.mode === "buyers" ? renderBuyersView() : state.mode === "suppliers" ? renderSuppliersView() : renderBatchesView()}
      </div>
      ${renderDrawer()}
      ${renderImportModal()}
      ${renderSettingsModal()}
    `;

    bindEvents(root);
  }

  let searchTimer = null;

  function bindEvents(root) {
    root.onclick = async (ev) => {
      const target = ev.target.closest("[data-cr-action],[data-cr-mode],[data-cr-signal],[data-cr-kpi-signal],[data-cr-mkt-group],[data-cr-size],[data-cr-page],[data-cr-copy],[data-cr-mark],[data-cr-block-fwd],[data-cr-open-buyer],[data-cr-close-drawer],[data-cr-save-note],[data-cr-pick-supplier],[data-cr-del-batch],[data-cr-del-bl],[data-cr-toggle-ignored]");
      if (!target) return;

      if (target.dataset.crCopy) {
        ev.stopPropagation();
        try { await navigator.clipboard.writeText(target.dataset.crCopy); _toast("已复制：" + target.dataset.crCopy); } catch (_) {}
        return;
      }
      if (target.dataset.crMark) {
        ev.stopPropagation();
        const bn = target.dataset.crMark;
        const st = target.dataset.crStatus;
        try {
          await reqJson("/api/customs-radar/buyer-mark?buyer_norm=" + encodeURIComponent(bn), {
            method: "POST",
            body: JSON.stringify({ mark_status: st }),
          });
          _toast(st === "starred" ? "已收藏为重点" : st === "ignored" ? "已忽略" : "已恢复");
          await refreshBuyersOnly();
          if (state.selectedBuyer === bn) await openBuyerDrawer(bn);
        } catch (err) { _toast("操作失败：" + err.message); }
        return;
      }
      if (target.dataset.crBlockFwd) {
        ev.stopPropagation();
        const bn = target.dataset.crBlockFwd;
        if (!confirm(`确认将「${bn}」加入货代黑名单并永久从榜单剔除？`)) return;
        try {
          await reqJson("/api/customs-radar/blocklist", {
            method: "POST",
            body: JSON.stringify({ kind: "forwarder_name", pattern: bn }),
          });
          _toast("已加入货代黑名单并重算榜单");
          if (state.selectedBuyer === bn) closeDrawer();
          await fetchAll();
          render();
        } catch (err) { _toast("拉黑失败：" + err.message); }
        return;
      }
      if (target.dataset.crSaveNote) {
        ev.stopPropagation();
        const bn = target.dataset.crSaveNote;
        const note = document.getElementById("crDrawerNote")?.value || "";
        try {
          await reqJson("/api/customs-radar/buyer-mark?buyer_norm=" + encodeURIComponent(bn), {
            method: "POST",
            body: JSON.stringify({ note }),
          });
          _toast("备注已保存");
          await refreshBuyersOnly();
        } catch (err) { _toast("保存失败：" + err.message); }
        return;
      }
      if (target.dataset.crCloseDrawer) {
        closeDrawer();
        return;
      }
      if (target.dataset.crOpenBuyer) {
        openBuyerDrawer(target.dataset.crOpenBuyer);
        return;
      }
      if (target.dataset.crMode) {
        state.mode = target.dataset.crMode;
        if (state.mode === "batches") await loadBatches();
        else if (state.mode === "suppliers") await loadSuppliers(state.supplierQuery);
        else render();
        return;
      }
      if (target.dataset.crKpiSignal) {
        state.mode = "buyers";
        state.filters.signal = target.dataset.crKpiSignal;
        state.filters.mark = "active";
        state.filters.page = 1;
        await refreshBuyersOnly();
        return;
      }
      if (target.dataset.crSignal) {
        state.filters.signal = target.dataset.crSignal;
        state.filters.mark = target.dataset.crSignal === "starred" ? "starred" : "active";
        state.filters.page = 1;
        await refreshBuyersOnly();
        return;
      }
      if (target.dataset.crToggleIgnored) {
        state.filters.mark = state.filters.mark === "ignored" ? "active" : "ignored";
        state.filters.signal = "all";
        state.filters.page = 1;
        await refreshBuyersOnly();
        return;
      }
      if (target.dataset.crMktGroup !== undefined) {
        state.filters.market_group = target.dataset.crMktGroup;
        state.filters.country = target.dataset.crMktCountry || "";
        state.filters.page = 1;
        await refreshBuyersOnly();
        return;
      }
      if (target.dataset.crSize !== undefined) {
        state.filters.size_band = target.dataset.crSize;
        state.filters.page = 1;
        await refreshBuyersOnly();
        return;
      }
      if (target.dataset.crPage) {
        state.filters.page = Math.max(1, Number(target.dataset.crPage));
        await refreshBuyersOnly();
        return;
      }
      if (target.dataset.crPickSupplier) {
        await loadSuppliers(target.dataset.crPickSupplier);
        return;
      }
      if (target.dataset.crDelBatch) {
        const bid = target.dataset.crDelBatch;
        if (!confirm(`确认删除批次 ${bid} 的全部提单并重新计算异动榜单？`)) return;
        try {
          await reqJson("/api/customs-radar/batches/" + encodeURIComponent(bid), { method: "DELETE" });
          _toast("已删除该批次并重算");
          await fetchAll();
          await loadBatches();
        } catch (err) { _toast("删除失败：" + err.message); }
        return;
      }
      if (target.dataset.crDelBl) {
        ev.preventDefault();
        try {
          await reqJson("/api/customs-radar/blocklist/" + Number(target.dataset.crDelBl), { method: "DELETE" });
          _toast("已移除该规则并重算");
          await fetchAll();
          render();
        } catch (err) { _toast("移除失败：" + err.message); }
        return;
      }

      const act = target.dataset.crAction;
      if (act === "open-import") {
        state.importModalOpen = true;
        state.importPreview = null;
        state.importReport = null;
        render();
      } else if (act === "close-import") {
        state.importModalOpen = false;
        render();
      } else if (act === "reset-import") {
        state.importPreview = null;
        state.importFileB64 = null;
        state.importReport = null;
        render();
      } else if (act === "commit-import") {
        await commitPreviewImport();
      } else if (act === "open-settings") {
        state.settingsModalOpen = true;
        render();
      } else if (act === "close-settings") {
        state.settingsModalOpen = false;
        render();
      } else if (act === "save-settings") {
        const patch = {};
        document.querySelectorAll("[data-cr-setting]").forEach((inp) => {
          if (inp.value !== "") patch[inp.dataset.crSetting] = Number(inp.value);
        });
        try {
          await reqJson("/api/customs-radar/settings", { method: "PUT", body: JSON.stringify(patch) });
          _toast("阈值已保存并完成全库重算");
          state.settingsModalOpen = false;
          await fetchAll();
          render();
        } catch (err) { _toast("保存失败：" + err.message); }
      } else if (act === "add-blocklist") {
        const kind = document.getElementById("crBlKind")?.value || "forwarder_name";
        const pattern = document.getElementById("crBlPattern")?.value || "";
        if (!pattern.trim()) return;
        try {
          await reqJson("/api/customs-radar/blocklist", { method: "POST", body: JSON.stringify({ kind, pattern }) });
          _toast("已添加黑名单规则并重算");
          await fetchAll();
          render();
        } catch (err) { _toast("添加失败：" + err.message); }
      } else if (act === "run-supplier-search") {
        const q = document.getElementById("crSupSearchInput")?.value || "";
        await loadSuppliers(q);
      }
    };

    const searchInp = document.getElementById("crSearchInput");
    if (searchInp) {
      searchInp.oninput = () => {
        state.filters.q = searchInp.value;
        state.filters.page = 1;
        clearTimeout(searchTimer);
        searchTimer = setTimeout(() => refreshBuyersOnly(), 260);
      };
    }
    const catSel = document.getElementById("crCatSelect");
    if (catSel) {
      catSel.onchange = () => { state.filters.category = catSel.value; state.filters.page = 1; refreshBuyersOnly(); };
    }
    const sortSel = document.getElementById("crSortSelect");
    if (sortSel) {
      sortSel.onchange = () => { state.filters.sort = sortSel.value; state.filters.page = 1; refreshBuyersOnly(); };
    }
    const supInp = document.getElementById("crSupSearchInput");
    if (supInp) {
      supInp.onkeydown = (e) => { if (e.key === "Enter") loadSuppliers(supInp.value); };
    }
    const drawerShipInp = document.getElementById("crDrawerShipFilter");
    if (drawerShipInp) {
      drawerShipInp.oninput = () => {
        state.drawerShipmentFilter = drawerShipInp.value;
        render();
        const el = document.getElementById("crDrawerShipFilter");
        if (el) { el.focus(); el.setSelectionRange(el.value.length, el.value.length); }
      };
    }
    const dz = document.getElementById("crDropZone");
    const fi = document.getElementById("crFileInput");
    if (dz && fi) {
      dz.onclick = () => fi.click();
      fi.onchange = () => handleFilesChosen(fi.files);
      dz.ondragover = (e) => { e.preventDefault(); dz.classList.add("dragover"); };
      dz.ondragleave = () => dz.classList.remove("dragover");
      dz.ondrop = (e) => {
        e.preventDefault();
        dz.classList.remove("dragover");
        handleFilesChosen(e.dataTransfer?.files);
      };
    }
  }

  window.renderCustomsRadar = async function renderCustomsRadar() {
    ensureStyles();
    const root = document.getElementById("customsRadarBody");
    if (root && !state.overview) {
      root.innerHTML = `<div class="empty">正在加载海关提单异动数据…</div>`;
    }
    try {
      await fetchAll();
      render();
    } catch (err) {
      if (root) root.innerHTML = `<div class="empty">加载海关异动模块失败：${_esc(err.message)}</div>`;
    }
  };
})();
