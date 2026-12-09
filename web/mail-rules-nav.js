"use strict";
(async()=>{const link=document.getElementById("mailRulesAuditLink");if(!link)return;
try{const res=await fetch("/api/admin/mail-gates?days=1&page=1&page_size=1",
{credentials:"same-origin",cache:"no-store"});if(res.ok)link.style.display="inline-flex";}catch(_){/* offline/unauthenticated: hidden */}})();

(() => {
  // Upgrade global toast UX: errors stay pinned at top-center with copy + close
  // buttons (no auto-dismiss flash); success/info toasts auto-dismiss after 4.5s
  // and pause on hover.
  let timer = null;
  let hovered = false;
  let currentSticky = false;

  function hideToast() {
    const t = document.getElementById("toast");
    if (!t) return;
    clearTimeout(timer);
    timer = null;
    currentSticky = false;
    t.className = "toast hidden";
    t.innerHTML = "";
  }

  function scheduleHide(ms) {
    clearTimeout(timer);
    if (currentSticky || hovered) return;
    timer = setTimeout(hideToast, ms);
  }

  function nowClock() {
    try {
      return new Date().toLocaleTimeString("zh-CN", { hour12: false });
    } catch (_) {
      return "";
    }
  }

  window.toast = function enhancedToast(msg, kind) {
    const t = document.getElementById("toast");
    if (!t) return;
    const text = String(msg == null ? "" : msg);
    const isErr = kind === "bad" || /^(?:失败|错误|报错)[：:]/.test(text.trim());
    const finalKind = isErr ? "bad" : (kind || "");
    currentSticky = isErr;
    clearTimeout(timer);
    timer = null;

    t.className = "toast" + (finalKind ? " " + finalKind : "");
    t.setAttribute("role", isErr ? "alert" : "status");
    t.innerHTML = "";

    const body = document.createElement("div");
    body.className = "toast-body";
    const main = document.createElement("div");
    main.textContent = text;
    body.appendChild(main);
    if (isErr) {
      const meta = document.createElement("div");
      meta.className = "toast-meta";
      const clock = nowClock();
      meta.textContent = (clock ? clock + " · " : "") + "错误提示保持显示，方便阅读/截图（可点右侧复制或关闭，按 Esc 关闭）";
      body.appendChild(meta);
    }

    const actions = document.createElement("div");
    actions.className = "toast-actions";
    if (isErr) {
      const copyBtn = document.createElement("button");
      copyBtn.type = "button";
      copyBtn.className = "toast-btn";
      copyBtn.textContent = "复制";
      copyBtn.addEventListener("click", async () => {
        try {
          if (navigator.clipboard && navigator.clipboard.writeText) {
            await navigator.clipboard.writeText(text);
          } else {
            const ta = document.createElement("textarea");
            ta.value = text;
            ta.style.position = "fixed";
            ta.style.opacity = "0";
            document.body.appendChild(ta);
            ta.select();
            document.execCommand("copy");
            ta.remove();
          }
          copyBtn.textContent = "已复制";
          setTimeout(() => { copyBtn.textContent = "复制"; }, 1800);
        } catch (_) {
          copyBtn.textContent = "请手动选中";
        }
      });
      actions.appendChild(copyBtn);
    }
    const closeBtn = document.createElement("button");
    closeBtn.type = "button";
    closeBtn.className = "toast-btn toast-close";
    closeBtn.setAttribute("aria-label", "关闭提示");
    closeBtn.textContent = "×";
    closeBtn.addEventListener("click", hideToast);
    actions.appendChild(closeBtn);

    t.appendChild(body);
    t.appendChild(actions);

    if (!t.dataset.toastHoverBound) {
      t.dataset.toastHoverBound = "1";
      t.addEventListener("mouseenter", () => {
        hovered = true;
        clearTimeout(timer);
      });
      t.addEventListener("mouseleave", () => {
        hovered = false;
        if (!currentSticky && !t.classList.contains("hidden")) {
          scheduleHide(2500);
        }
      });
    }

    if (!isErr) {
      scheduleHide(4500);
    }
  };

  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") {
      const t = document.getElementById("toast");
      if (t && !t.classList.contains("hidden")) hideToast();
    }
  });
})();

(() => {
  // Approval-page responsiveness upgrade (preserves every hash/tracking/owner gate):
  // 1) Parallelize prepareTrackingBeforeApproval (3 serial GETs -> 1 parallel round).
  // 2) Reuse the just-fetched preview draft inside approveConfirmedPersonalVersion
  //    when content_hash matches and age < 15s (always fetches fresh after prepare).
  // 3) Never block refreshApprovalsAfterAction on loadStats(); parallelize loadStats().
  // 4) Provide instant button feedback while approval actions are in flight.
  let lastPreviewDraft = null;
  const DRAFT_REUSE_TTL_MS = 15000;

  if (typeof window.loadEmailPreviewDraft === "function") {
    const origLoadDraft = window.loadEmailPreviewDraft;
    window.loadEmailPreviewDraft = async function trackedLoadEmailPreviewDraft(emailId) {
      const draft = await origLoadDraft(emailId);
      if (emailId && draft && draft.content_hash) {
        lastPreviewDraft = { id: emailId, draft, at: Date.now() };
      }
      return draft;
    };
  }

  if (typeof window.prepareTrackingBeforeApproval === "function") {
    window.prepareTrackingBeforeApproval = async function fastPrepareTrackingBeforeApproval(draft) {
      if (!draft?.id || !draft?.customer_id || !draft?.content_hash) return false;
      const [live, customerSwitch, tracking] = await Promise.all([
        api("/api/employee-workspace/engagement/v1/status", { cache: "no-store" }),
        api(`/api/employee-workspace/engagement/v1/customers/${encodeURIComponent(draft.customer_id)}/switch`, { cache: "no-store" }).catch(() => null),
        api(`/api/employee-workspace/engagement/v1/emails/${encodeURIComponent(draft.id)}`, { cache: "no-store" }).catch(() => null),
      ]);
      if (!live?.enabled || live.tracking_mode !== "live") return false;
      const sw = customerSwitch || await api(
        `/api/employee-workspace/engagement/v1/customers/${encodeURIComponent(draft.customer_id)}/switch`,
        { cache: "no-store" }
      );
      if (!sw?.effective_enabled) return false;
      const tr = tracking || await api(
        `/api/employee-workspace/engagement/v1/emails/${encodeURIComponent(draft.id)}`,
        { cache: "no-store" }
      );
      if (tr?.tracking) {
        if (!tr.tracking.enabled)
          throw new Error("旧追踪令牌已撤销，请新建待审批草稿，或关闭该客户追踪后批准");
        if (tr.tracking.rendered_hash === draft.content_hash
            && tr.tracking_integrity_ok === true) return false;
      }
      const prepared = await post(
        `/api/employee-workspace/engagement/v1/emails/${encodeURIComponent(draft.id)}/prepare`,
        { expected_content_hash: draft.content_hash }
      );
      if (!prepared?.tracking_enabled || !prepared?.hash)
        throw new Error("追踪准备未返回最终邮件版本，已停止批准");
      lastPreviewDraft = null;
      return prepared;
    };
  }

  if (typeof window.approveConfirmedPersonalVersion === "function") {
    window.approveConfirmedPersonalVersion = async function fastApproveConfirmedPersonalVersion(draft, session, reason, options = {}) {
      let original;
      if (
        lastPreviewDraft
        && lastPreviewDraft.id === draft.id
        && lastPreviewDraft.draft?.content_hash === draft.content_hash
        && (Date.now() - lastPreviewDraft.at) < DRAFT_REUSE_TTL_MS
      ) {
        original = lastPreviewDraft.draft;
        lastPreviewDraft = null;
      } else {
        original = await loadEmailPreviewDraft(draft.id);
      }
      if (original.content_hash !== draft.content_hash)
        throw new Error("邮件版本已变化，请刷新预览后重新批准");
      personalApprovalPayload(original, session, reason);
      const prepared = await prepareTrackingBeforeApproval(original);
      if (options.requireTracking && !prepared)
        throw new Error("追踪未成功准备，已停止重新审批；请刷新追踪状态后重试");
      let finalVersion = original;
      if (prepared) {
        finalVersion = await loadEmailPreviewDraft(draft.id);
        if (finalVersion.content_hash !== prepared.hash)
          throw new Error("追踪版本哈希不一致，请刷新预览后重试");
        const invariantFields = [
          "customer_id","contact_id","sales_owner_user_id","mailbox_account_id",
          "to_addr","cc","bcc","subject","body_text","attachments_json",
          "send_at_beijing","in_reply_to","references_json","reply_to_inbound_id",
        ];
        for (const field of invariantFields) {
          if (JSON.stringify(original[field] ?? null) !== JSON.stringify(finalVersion[field] ?? null))
            throw new Error("准备追踪时邮件字段发生变化（" + field + "），已停止批准");
        }
      }
      const approved = await post(
        `/api/email-outbox/${encodeURIComponent(draft.id)}/approve-and-schedule`,
        personalApprovalPayload(finalVersion, session, reason)
      );
      if (approved?.approved !== true || approved.email_sent !== false)
        throw new Error("未取得本人邮件批准回执，请刷新状态核实；不会自动重试");
      return {
        approved,
        trackingPrepared: Boolean(prepared),
        scheduled: approved.ok === true && approved.scheduled === true,
        scheduleState: approved.queue_state || "unknown",
      };
    };
  }

  let statsInFlight = null;
  if (typeof window.loadStats === "function") {
    window.loadStats = async function fastLoadStats() {
      if (statsInFlight) return statsInFlight;
      statsInFlight = (async () => {
        const isToday = (typeof currentView !== "undefined" && currentView === "today");
        const [statsRes, wbRes, clarRes, pulseRes, attnRes] = await Promise.all([
          api("/api/stats").catch(() => null),
          isToday ? Promise.resolve(null) : api("/api/workbench?compact=1&summary=1").catch(() => null),
          isToday ? Promise.resolve(null) : api("/api/ai-reply/clarifications").catch(() => null),
          api("/api/ui-pulse").catch(() => null),
          api("/api/attention-center?limit=200").catch(() => null),
        ]);
        try {
          const s = statsRes;
          const statsEl = document.getElementById("stats");
          if (s && statsEl) {
            statsEl.innerHTML = `
              <span class="stat-item"><span class="stat-label">客户</span><b>${s.customers}</b></span>
              <span class="stat-item"><span class="stat-label">排除</span><b>${s.excluded}</b></span>
              <span class="stat-item"><span class="stat-label">事件</span><b>${s.events}</b></span>
              <span class="stat-item"><span class="stat-label">回复</span><b>${s.inbound}</b></span>
              <span class="stat-item" id="p1Stat" title="点击查看 P1 风险历史"><span class="stat-label">P1</span><b>${(s.p1 || {}).open || 0}</b></span>
              <span class="stat-item"><span class="stat-label">需处理</span><b id="actionableCount">—</b></span>`;
            const p1s = document.getElementById("p1Stat");
            if (p1s) p1s.addEventListener("click", () => { currentTool = "p1-history"; p1HistoryPreset = { status: "open" }; setView("tools"); });
            const nd = document.getElementById("notificationDot");
            const nn = Number(s.notifications_unread || 0);
            if (nd) {
              nd.className = "dot" + (nn ? " on" : "");
              nd.title = nn ? `${nn} 条未读系统消息` : "没有未读系统消息";
            }
          }
        } catch (_) {}
        if (isToday) {
          try {
            if (typeof currentSignedActorId !== "undefined" && currentSignedActorId
                && typeof todayHeaderSnapshot !== "undefined" && todayHeaderSnapshot?.actor === currentSignedActorId
                && Date.now() - todayHeaderSnapshot.at < 60000) {
              applyTodayHeaderCounts(todayHeaderSnapshot.counts);
            }
          } catch (_) {}
        } else if (wbRes && wbRes.counts) {
          try {
            const n = Number(wbRes.counts.reply_pending || 0) + Number(wbRes.counts.overdue || 0) + Number(wbRes.counts.due_today || 0);
            applyTodayHeaderCounts(wbRes.counts);
            if (clarRes) updateAiAnswerIndicator(clarRes?.counts?.pending ?? clarRes?.items?.length ?? 0, n);
          } catch (_) {}
        }
        if (pulseRes) {
          try { applyUiPulseIndicators(pulseRes); } catch (_) {}
        }
        if (attnRes) {
          try {
            const n = Number((attnRes.counts || {}).total || 0);
            const d = document.getElementById("attentionDot");
            if (d) {
              d.className = "dot" + (n ? " on" : "");
              d.title = n ? `${n} 条异常待处理` : "当前没有异常待处理";
            }
          } catch (_) {}
        }
      })().finally(() => { statsInFlight = null; });
      return statsInFlight;
    };
  }

  if (typeof window.refreshApprovalsAfterAction === "function") {
    window.refreshApprovalsAfterAction = async function fastRefreshApprovalsAfterAction(anchorId = null, options = {}) {
      lastPreviewDraft = null;
      if (options.revealApprovedAction && anchorId) {
        try { approvalsNextActionToReveal = anchorId; } catch (_) {}
      }
      // Refresh the approval list immediately; refresh global topbar stats in background.
      const listDone = renderApprovals({ preservePosition: true, anchorId });
      void loadStats();
      await listDone;
    };
  }

  // 1) Smart approvals auto-load & visibility-aware /api/ui-pulse polling:
  //    - Pause background polling when tab is hidden.
  //    - When returning to the tab (visibilitychange / window focus), do NOT pass
  //      initial=true if we already had a pulse snapshot; otherwise the top badge
  //      updates to "待审批 • 2" while the visible approvals list stays frozen at 0.
  //    - Track the last rendered approvals count/version so any drift between the
  //      badge and the visible approvals list self-heals on the next idle pulse,
  //      even after a modal or card detail prevented an earlier refresh.
  //    - Tighten heartbeat to 15s while actively viewing the approvals tab.
  //    - Clicking the active "待审批" tab immediately refreshes the queue.
  let approvalsRenderedCount = null;
  let approvalsRenderedVersion = null;
  let lastDriftRefreshVersion = null;
  let lastDriftRefreshAt = 0;
  let pulseInFlight = null;
  let lastFocusPulseAt = 0;

  function computeRenderedPendingApprovalCount() {
    const emailCount = (Array.isArray(approvalItems) ? approvalItems : []).filter((x) => {
      if (x.review_held_at) return false;
      if (x.status === "draft" || x.status === "awaiting_approval") return true;
      return x.legacy_unbound_cutover_blocked === true && x.status === "approved";
    }).length;
    const waCount = (Array.isArray(waApprovalItems) ? waApprovalItems : []).filter(
      (x) => x.status === "draft" || x.status === "awaiting_approval"
    ).length;
    return emailCount + waCount;
  }

  if (typeof window.renderApprovals === "function") {
    const origRenderApprovals = window.renderApprovals;
    window.renderApprovals = async function trackedRenderApprovals(options = {}) {
      const pulseBefore = uiPulseSnapshot && uiPulseSnapshot.approvals
        ? {
            count: Number(uiPulseSnapshot.approvals.count || 0),
            version: uiPulseSnapshot.approvals.version || null,
          }
        : null;
      const result = await origRenderApprovals.call(this, options);
      const body = $("#approvalsBody");
      if (body && body.querySelector(".approval-head")) {
        const renderedCount = computeRenderedPendingApprovalCount();
        approvalsRenderedCount = renderedCount;
        const pulseNow = uiPulseSnapshot && uiPulseSnapshot.approvals ? uiPulseSnapshot.approvals : null;
        if (pulseBefore && pulseNow && pulseNow.version === pulseBefore.version && Number(pulseNow.count || 0) === renderedCount) {
          approvalsRenderedVersion = pulseBefore.version;
        } else if (pulseNow && Number(pulseNow.count || 0) === renderedCount && pulseNow.version) {
          approvalsRenderedVersion = pulseNow.version;
        } else {
          approvalsRenderedVersion = null;
        }
        if (typeof hideApprovalLiveNotice === "function" && (!pulseNow || renderedCount >= Number(pulseNow.count || 0))) {
          hideApprovalLiveNotice();
        }
      }
      return result;
    };
  }

  if (typeof window.refreshVisibleApprovalsIfIdle === "function") {
    window.refreshVisibleApprovalsIfIdle = async function smartRefreshVisibleApprovalsIfIdle({
      initial = false,
      approvalChanged = false,
      transportChanged = false,
    } = {}) {
      if (currentView !== "approvals" || document.hidden || approvalsRenderBusy) return false;
      const body = $("#approvalsBody");
      if (!body) return false;
      const pulseApprovals = (uiPulseSnapshot && uiPulseSnapshot.approvals) || {};
      const pulseCount = Number(pulseApprovals.count || 0);
      const pulseVersion = pulseApprovals.version || null;
      const effectiveRenderedCount = approvalsRenderedCount !== null
        ? approvalsRenderedCount
        : (body.querySelector(".approval-head") ? computeRenderedPendingApprovalCount() : null);
      const viewDrifted = (
        (effectiveRenderedCount !== null && pulseCount !== effectiveRenderedCount)
        || (approvalsRenderedVersion !== null && !!pulseVersion && pulseVersion !== approvalsRenderedVersion)
      );
      if ((initial && !viewDrifted) || (!approvalChanged && !transportChanged && !viewDrifted)) return false;
      if ($("#modal")?.classList.contains("show")) return false;
      const activeEl = document.activeElement;
      if (activeEl && body.contains(activeEl) && /^(INPUT|TEXTAREA|SELECT)$/.test(activeEl.tagName)) {
        return false;
      }
      // Never freeze an empty (0-item) approvals page just because an outer recovery/history
      // <details> is expanded; only defer for an expanded individual email card when cards exist.
      const cardDetailsOpen = !!body.querySelector(".approval-card details[open]");
      if (cardDetailsOpen && Number(effectiveRenderedCount || 0) > 0) return false;
      const nowMs = Date.now();
      if (!approvalChanged && !transportChanged && viewDrifted
          && lastDriftRefreshVersion === pulseVersion
          && (nowMs - lastDriftRefreshAt) < 15000) {
        return false;
      }
      lastDriftRefreshVersion = pulseVersion;
      lastDriftRefreshAt = nowMs;
      await renderApprovals({ preservePosition: true });
      return true;
    };
  }

  if (typeof window.pollUiPulse === "function") {
    const origPollUiPulse = window.pollUiPulse;
    window.pollUiPulse = async function visibilityAwarePollUiPulse(opts = {}) {
      if (document.hidden) {
        try { clearTimeout(uiPulseTimer); uiPulseTimer = null; } catch (_) {}
        return;
      }
      if (pulseInFlight) return pulseInFlight;
      // Returning to the browser tab fires visibilitychange -> pollUiPulse({ initial: true }).
      // Once we already have a baseline snapshot, treat tab return as a real delta poll so
      // newly arrived emails auto-load instead of updating only the navbar badge.
      const effectiveOpts = (opts && opts.initial && uiPulseSnapshot)
        ? { ...opts, initial: false }
        : opts;
      pulseInFlight = (async () => {
        try {
          await origPollUiPulse.call(this, effectiveOpts);
          const pulseApprovals = (uiPulseSnapshot && uiPulseSnapshot.approvals) || {};
          const pulseCount = Number(pulseApprovals.count || 0);
          if (currentView === "approvals" && !document.hidden) {
            if (approvalsRenderedCount !== null && pulseCount > approvalsRenderedCount
                && typeof showApprovalLiveNotice === "function") {
              const notice = $("#approvalLiveNotice");
              if (!notice || notice.hidden) {
                showApprovalLiveNotice(pulseCount - approvalsRenderedCount, pulseCount);
              }
            }
            // Faster 15s cadence while actively on the approvals page.
            try {
              clearTimeout(uiPulseTimer);
              uiPulseTimer = setTimeout(() => window.pollUiPulse(), 15000);
            } catch (_) {}
          }
        } finally {
          pulseInFlight = null;
        }
      })();
      return pulseInFlight;
    };

    window.addEventListener("focus", () => {
      if (document.hidden || !uiPulseSnapshot) return;
      const nowMs = Date.now();
      if ((nowMs - lastFocusPulseAt) < 4000) return;
      lastFocusPulseAt = nowMs;
      void window.pollUiPulse({ initial: false });
    });
  }

  // Clicking the active "待审批" tab refreshes the queue immediately instead of no-op.
  // Capture phase checks currentView BEFORE app.js's tab listener switches views.
  document.addEventListener("click", (e) => {
    const tab = e.target && e.target.closest ? e.target.closest('.tab[data-view="approvals"]') : null;
    if (!tab) return;
    if (currentView === "approvals" && !approvalsRenderBusy && !$("#modal")?.classList.contains("show")) {
      void renderApprovals({ preservePosition: true });
    }
  }, true);

  // 2) Parallelize Today page modules (1 parallel wave instead of 3 serial waves)
  //    and coalesce repaints so the workbench appears immediately without 6x full DOM wipes.
  if (typeof window.renderToday === "function" && typeof window.renderTodayContent === "function") {
    window.renderToday = async function fastRenderToday() {
      if (todayRenderBusy) { todayRenderPending = true; return; }
      todayRenderBusy = true;
      const body = $("#todayBody");
      if (!body) { todayRenderBusy = false; return; }
      const hadContent = !!body.querySelector(".today-kpi");
      if (!hadContent) body.innerHTML = '<div class="empty">加载今日业务数据…</div>';
      const actor = currentSignedActorId;
      const stillCurrent = () => currentView === "today" && (!actor || currentSignedActorId === actor);
      const qs = `?wa_in_hours=${waFilter.inHours ? 1 : 0}&wa_window=${waFilter.waWindow ? 1 : 0}`;
      const core = [
        { url: "/api/workbench" + qs + "&compact=1", label: "今日工作总览" },
        { url: "/api/today/owner-work", label: "本人任务及 Agent 工作" },
        { url: "/api/ai-reply/clarifications", label: "AI 待答问题" },
      ];
      const optional = [
        { url: "/api/agent-daily-activity?limit=30", label: "Agent 今日活动" },
        { url: "/api/daily-acquisition/today-results", label: "潜客开发结果" },
        { url: "/api/outreach-plan", label: "今日外联计划" },
      ];
      const primary = new Array(core.length);
      const secondary = new Array(optional.length);
      let rendered = false;
      let paintTimer = null;

      function doPaint() {
        if (paintTimer) { clearTimeout(paintTimer); paintTimer = null; }
        if (!stillCurrent()) return;
        if (!primary[0]?.value?.counts) return;
        const savedScrollY = window.scrollY;
        const owner = primary[1];
        const task = { value: owner?.value?.task_work, error: owner?.error };
        const agent = { value: owner?.value?.agent_work, error: owner?.error };
        const health = owner?.value?.health;
        const healthResult = { value: health?.data, meta: health };
        const partialNotice = todayLoadNotice([...core, ...optional], [...primary, ...secondary]);
        renderTodayContent(
          body,
          rendered || hadContent,
          savedScrollY,
          [primary[0], task, agent, primary[2]],
          [healthResult, ...secondary],
          partialNotice
        );
        rendered = true;
      }

      function schedulePaint(immediate = false) {
        if (!stillCurrent() || !primary[0]?.value?.counts) return;
        if (immediate || !rendered) {
          doPaint();
          return;
        }
        if (paintTimer) return;
        paintTimer = setTimeout(doPaint, 60);
      }

      try {
        const corePromises = core.map((entry, idx) =>
          readTodayModule(entry.url).then((result) => {
            primary[idx] = result;
            schedulePaint(idx === 0);
          })
        );
        const optPromises = optional.map((entry, idx) =>
          readTodayModule(entry.url).then((result) => {
            secondary[idx] = result;
            schedulePaint(false);
          })
        );
        await Promise.all(corePromises);
        if (!stillCurrent()) return;
        if (!primary[0]?.value?.counts) {
          if (hadContent && currentSignedActorId && todayHeaderSnapshot?.actor === currentSignedActorId) {
            body.querySelector("[data-today-stale-notice]")?.remove();
            body.insertAdjacentHTML(
              "afterbegin",
              `<div class="alert warn" data-today-stale-notice>今日总览刷新失败，以下为上一次已加载的数据。${esc(todayRecoveryMessage(primary) || "请重新加载确认最新状态。")} <button class="mini ghost" type="button" data-today-retry>重新加载</button></div>`
            );
          } else {
            body.innerHTML = todayPartialHtml(
              [{ label: "今日工作总览" }, { label: "人工任务总览" }, { label: "Agent 工作队列" }, { label: "AI 待答问题" }],
              [primary[0], { value: primary[1]?.value?.task_work, error: primary[1]?.error }, { value: primary[1]?.value?.agent_work, error: primary[1]?.error }, primary[2]]
            );
          }
          bindTodayLoadControls(body);
          return;
        }
        doPaint();
        await Promise.all(optPromises);
        if (!stillCurrent()) return;
        doPaint();
      } catch (error) {
        if (stillCurrent()) {
          if (!rendered) {
            body.innerHTML = todayPartialHtml(
              [{ label: "今日工作总览" }, { label: "人工任务总览" }, { label: "Agent 工作队列" }, { label: "AI 待答问题" }],
              [primary[0], { value: primary[1]?.value?.task_work, error: primary[1]?.error }, { value: primary[1]?.value?.agent_work, error: primary[1]?.error }, primary[2]]
            );
          }
          body.insertAdjacentHTML(
            "afterbegin",
            `<div class="alert warn">今日部分数据读取失败：${esc(error.message || error)}。 <button class="mini ghost" type="button" data-today-retry>重新加载</button></div>`
          );
          bindTodayLoadControls(body);
        }
      } finally {
        if (paintTimer) { clearTimeout(paintTimer); paintTimer = null; }
        if (stillCurrent()) rememberTodayRecovery(actor, [...primary, ...secondary]);
        todayRenderBusy = false;
        if (todayRenderPending) {
          todayRenderPending = false;
          if (stillCurrent()) void window.renderToday();
        }
      }
    };
  }

  // 3) Progressive non-blocking selectCustomer: paint immediately once the 5 core
  //    endpoints resolve, and hydrate the 6 secondary/advisory panels asynchronously.
  let customerDetailSerial = 0;
  if (typeof window.selectCustomer === "function") {
    window.selectCustomer = async function fastSelectCustomer(id, opts = {}) {
      const serial = ++customerDetailSerial;
      currentId = id;
      const opportunityId = opts.opportunityId || null;
      if (opts.history !== false && !routeRestoring) updateRoute("customers", { customer: id, opportunity: opportunityId });
      const keepScroll = opts && opts.keepScroll ? $("#detail").scrollTop : 0;
      markActiveCustomerInList(id);

      const secondaryState = {
        p1h: { done: false, value: { items: [] } },
        policyShadow: { done: false, value: null },
        legacyKnowledge: { done: false, value: null },
        initialOutreach: { done: false, value: null },
        retainedGrowth: { done: false, value: null },
        intakeProgress: { done: false, value: null },
      };

      const secondaryPromises = {
        p1h: api(`/api/customers/${id}/p1-history`).catch(() => ({ items: [] })).then((v) => { secondaryState.p1h = { done: true, value: v || { items: [] } }; return v; }),
        policyShadow: api(`/api/customers/${id}/policy-v2-shadow`).catch(() => null).then((v) => { secondaryState.policyShadow = { done: true, value: v }; return v; }),
        legacyKnowledge: api(`/api/lanjing/accounts/${id}/historical-context`).catch(() => null).then((v) => { secondaryState.legacyKnowledge = { done: true, value: v }; return v; }),
        initialOutreach: api(`/api/customers/${id}/initial-outreach-readiness`).catch(() => null).then((v) => { secondaryState.initialOutreach = { done: true, value: v }; return v; }),
        retainedGrowth: api(`/api/v3/customers/${id}/growth`).catch(() => null).then((v) => { secondaryState.retainedGrowth = { done: true, value: v }; return v; }),
        intakeProgress: api(`/api/intake/customers/${id}/progress`).catch(() => null).then((v) => { secondaryState.intakeProgress = { done: true, value: v }; return v; }),
      };

      const [t, det, qs, ems, oppCards] = await Promise.all([
        api(`/api/customers/${id}/timeline`),
        api(`/api/customers/${id}`),
        api(`/api/quotes?customer=${id}`).catch(() => ({ items: [] })),
        api(`/api/customers/${id}/email-outbox?active_only=1`).catch(() => ({ items: [] })),
        api(`/api/v3/customers/${id}/opportunity-cards`).catch((e) => ({
          items: [], total: 0, unavailable: true, error: e?.message || String(e),
        })),
      ]);
      if (serial !== customerDetailSerial || currentId !== id) return;

      const c = det.customer; currentCustomer = c;
      const researchContacts = Array.isArray(det.prospect_research_contacts) ? det.prospect_research_contacts : [];
      const linkedSources = Array.isArray(det.linked_source_customers) ? det.linked_source_customers : [];
      currentTimelineEvents = t.events || [];
      currentEngagementByEvent = new Map();
      currentContacts = det.contacts || []; currentChanges = [];
      currentTasks = t.tasks || []; currentEmails = ems.items || [];
      currentQuotes = qs.items || []; currentOpportunities = oppCards.items || [];

      const bindIntakeRelease = () => {
        $("#btnIntakeManualRelease")?.addEventListener("click", async () => {
          if (!confirm("仅允许你手动创建首封待审批草稿，仍需通过真实禁联检查和最终邮件人工审批。确认执行准入核验？")) return;
          const btn = $("#btnIntakeManualRelease");
          if (btn) btn.disabled = true;
          try {
            await post(`/api/intake/customers/${id}/manual-first-touch-release`, {});
            toast("已核准人工首封准备。请在客户详情的「邮件草稿」点击「＋ 新建邮件草稿」，之后仍须审批。", "ok");
            await selectCustomer(id, { keepScroll: true });
          } catch (e) {
            toast("准入核验未通过：" + e.message, "bad");
            if (btn) btn.disabled = false;
          }
        });
      };

      const bindInitialOutreach = (initialOutreach) => {
        if (!initialOutreach) return;
        $$("#detail [data-first-stage]").forEach((b) => b.addEventListener("click", async () => {
          const suggestion = initialOutreach.historical_contact_suggestions?.[Number(b.dataset.firstStage)];
          if (!suggestion) return;
          b.disabled = true;
          try {
            await guard(() => post(`/api/customers/${id}/initial-outreach-contacts`, {
              legacy_contact_id: suggestion.legacy_contact_id, email: suggestion.email,
            }), "已加入待核验联系人，请在联系人模块核验邮箱");
            await selectCustomer(id, { keepScroll: true });
          } finally { b.disabled = false; }
        }));
        $("#btnGenerateInitialOutreach")?.addEventListener("click", async (ev) => {
          const contactId = $("#firstOutreachContact")?.value;
          if (!contactId) return;
          const button = ev.currentTarget;
          button.disabled = true;
          button.textContent = "正在根据证据生成…";
          try {
            const result = await guard(() => post(`/api/customers/${id}/generate-initial-outreach`, { contact_id: contactId }));
            toast(`邮件 ${result.outbox_id} 已进入待审批`, "ok");
            await selectCustomer(id, { keepScroll: true });
          } finally {
            button.disabled = false;
            button.textContent = "生成首封待审批邮件";
          }
        });
      };

      const head = `
        <div class="detail-head customer-detail-head">
          <button id="btnBack" class="ghost mobile-only">← 返回客户列表</button>
          <div class="head-row customer-detail-titlebar">
            <h1>${esc(c.name)}</h1>
            <div class="actions customer-detail-actions">
              <select id="statusSel" title="客户状态">${(c.status && !TAX.statuses.includes(c.status) ? [c.status, ...TAX.statuses] : TAX.statuses).map((s) =>
                `<option ${s === c.status ? "selected" : ""}>${esc(s)}</option>`).join("")}</select>
              <button id="btnAdd" class="primary">＋ 记录互动</button>
              <button id="btnQuote" class="ghost">报价</button>
              <span id="slotLuokeArchiveLink">${secondaryState.legacyKnowledge.done ? luokeArchiveLink(c, secondaryState.legacyKnowledge.value) : ""}</span>
              <button id="btnRefresh" class="ghost" title="重新拉取该客户最新信息（在 CRM 维护后点此刷新查看）"><span class="ico">↻</span> 刷新</button>
            </div>
          </div>
          <div class="cmeta customer-detail-meta">
            <span>${esc(c.id)}</span>
            ${c.owner ? `<span class="pill st">负责人：${esc(c.owner)}</span>` : ""}
            ${c.country ? `<span>${esc(c.country)}${c.region ? " · " + esc(c.region) : ""}</span>` : `<span class="pill warn">缺国家</span>`}
            <button class="mini" id="btnCustomerLocation" type="button">设置国家／时区</button>
            <span class="pill st">${esc(c.stage || "—")}</span>
            ${c.customer_type ? `<span>${esc(c.customer_type)}</span>` : ""}
            ${c.priority ? `<span class="pill ${esc(c.priority)}">${esc(c.priority)}</span>` : `<span class="pill warn">缺优先级</span>`}
            ${c.score ? `<span>${c.score} 分</span>` : ""}
            ${c.tz ? `<span class="faint">${esc(c.tz)}</span>` : ""}
            ${c.domain ? `<span>· ${esc(c.domain)}</span>` : ""}
            ${c.n_inbound_real > 0 ? `<span class="pill reply">有效回复 ${c.n_inbound_real}</span>` : ""}
            ${c.excluded ? (c.source_primary === "Customer Intake" && c.status === "待背调"
              ? `<span class="pill warn">已建档 · 技术核验暂挂（非客户排除）</span>`
              : c.exclude_reason === "需审查洛可历史联系限制（不代表澜晶已接触）"
              ? `<span class="pill warn">历史联系限制待审 · 当前禁止开发</span>`
              : `<span class="pill ex">已排除：${esc(c.exclude_reason || "")}</span>`) : ""}
            ${c.merged_into ? `<span class="pill ex">已合并到 ${esc(c.merged_into)}</span>` : ""}
            ${c.merged_into ? `<button class="mini" id="btnGoCanonicalCustomer" type="button">查看主客户 ${esc(c.merged_into)}</button>` : ""}
          </div>
          ${c.notes ? `<div class="notes">${esc(c.notes)}</div>` : ""}
          ${c.status === "不再开发" ? `<section class="stop-development-panel">
            <div class="stop-development-panel-head"><b>停止开发信息</b><button class="mini" id="btnEditStopDevelopment" type="button">${c.stop_reason ? "编辑" : "补充停止原因"}</button></div>
            <div class="stop-development-field"><span>停止开发原因</span><b>${esc(c.stop_reason || "尚未填写")}</b></div>
            <div class="stop-development-field"><span>停止开发备注</span><div class="stop-development-note">${esc(c.stop_note || "尚未填写人工判断依据")}</div></div>
          </section>` : ""}
          ${cadenceHtml(c)}
        </div>`;

      const openTasks = t.tasks.filter((k) => k.status === "open").length;

      $("#detail").innerHTML = `<div class="customer-detail-v2">` + head
        + `<div id="slotIntakeProgress">${secondaryState.intakeProgress.done ? intakeProgressHtml(secondaryState.intakeProgress.value) : ""}</div>`
        + `<div id="slotInitialOutreach">${secondaryState.initialOutreach.done ? lanjingInitialOutreachHtml(secondaryState.initialOutreach.value) : ""}</div>`
        + (typeof externalAdvisoriesHtml === "function" ? externalAdvisoriesHtml(det.external_advisories, c) : "")
        + `<div id="slotPolicyShadow">${secondaryState.policyShadow.done ? policyShadowHtml(secondaryState.policyShadow.value) : ""}</div>`
        + `<div id="slotProfileBox">${profileHtml(c, secondaryState.legacyKnowledge.done ? secondaryState.legacyKnowledge.value : null)}</div>`
        + `<div id="slotLuokeArchivePanel">${secondaryState.legacyKnowledge.done ? luokeArchivePanel(c, secondaryState.legacyKnowledge.value) : ""}</div>`
        + linkedSourceCustomersHtml(linkedSources)
        + `<div class="section-title">推荐发送时间（自动处理夏令时）</div>${sendPlanHtml(c.send)}`
        + `<div class="section-title">联系人 · ${currentContacts.length + researchContacts.length}
             ${researchContacts.length ? `<span class="faint">正式 ${currentContacts.length} · 研究 ${researchContacts.length}</span>` : ""}
             <button class="mini" id="btnAddContact">＋ 添加联系人</button>
             <button class="mini" id="btnCustomerTrackingSwitch" title="客户关闭优先于全局开启">客户邮件追踪开关</button>
             <button class="mini" id="btnVerifyAll">全部核验邮箱</button>
             <button class="mini" id="btnResearchBuyers" title="适用于所有客户及个人联系人，不要求先发送或暂停邮件">重新背调采购／供应商合作联系人</button>
             ${c.domain ? `<button class="mini ghost" id="btnHunterEnrichCustomerContacts" title="调用 Hunter Domain Search（消耗 1 Credit）拉取该域名公开联系人，自动与现有联系人去重，仅补充新联系人及缺失信息">Hunter 补联系人 (1 Credit)</button>` : ""}</div>
           ${c.manual_buyer_research ?
              `<div class="faint" style="margin:4px 0 10px">人工发起的联系人研究：
                ${esc(({budget_wait:"今日额度耗尽",queued:"排队中",running:"研究中",provider_wait:"等待 Provider 恢复",owner_wait:"研究权限待确认",deferred:"等待重试",retry:"等待重试",done:"本轮已完成",done_no_buyer:"本轮暂无合格采购联系人"})[c.manual_buyer_research.research_worker?.display_status]||c.manual_buyer_research.state||"research")} ·
                申请时间 ${esc(c.manual_buyer_research.last_requested_at||"—")}
                ${c.manual_buyer_research.research_worker?.next_due_at?" · 最早下次可执行："+esc(c.manual_buyer_research.research_worker.next_due_at):""}
                · 发起人 ${esc(c.manual_buyer_research.requested_by||"—")}
                · 原邮件不受影响
              </div>`:""}
           <div class="contacts" id="contactsBox">${qevRecoveryProgressHtml(c.contact_recovery_jobs)}${contactsHtml(c, currentContacts)}${prospectResearchContactsHtml(researchContacts)}</div>`
        + `<div class="section-title opportunity-section-title">商机 · ${oppCards.total || 0} 个 <button class="mini" id="btnAddOpportunity">＋ 新建商机</button></div><div id="opportunityCardsBox">${opportunityCardsHtml(oppCards)}</div>`
        + `<div id="slotRetainedGrowth">${secondaryState.retainedGrowth.done ? retainedGrowthHtml(secondaryState.retainedGrowth.value) : ""}</div>`
        + `<div class="section-title">待办 · ${openTasks} 项未完成</div><div class="timeline">${tasksHtml(t.tasks)}</div>`
        + `<div class="section-title">邮件草稿 · ${currentEmails.length}<button class="mini" id="btnEmailDraft">＋ 新建邮件草稿</button></div><div class="timeline" id="emailDraftsBox">${emailDraftsHtml(currentEmails)}</div>`
        + `<div class="section-title">报价历史 · ${(qs.items || []).length}</div><div id="quotesBox">${quotesHtml(qs.items || [])}</div>`
        + `<div class="section-title">时间线 · ${t.events.length} 条
             <select id="timelineSalesFilter" aria-label="按销售负责人筛选时间线">
               <option value="">全部员工</option>
               ${[...new Map(t.events.filter((e) => e.sales_owner_user_id && e.sales_owner_name)
                 .map((e) => [e.sales_owner_user_id, e.sales_owner_name])).entries()]
                 .map(([uid, name]) => `<option value="${esc(uid)}">${esc(name)}</option>`).join("")}
             </select></div><div class="timeline" id="customerTimelineEvents">${eventsHtml(t.events)}</div>`
        + `<div id="slotCustomerP1">${secondaryState.p1h.done ? customerP1HistoryHtml(secondaryState.p1h.value?.items || []) : ""}</div>`
        + `<details class="sect customer-system-history" id="customerSystemHistory"><summary>变更历史 · 展开后加载</summary><div id="customerChangesBody"><div class="faint">仅在展开时读取系统变更日志。</div></div></details></div>`;

      bindDetail(id, c);
      $$("#detail [data-linked-source]").forEach((b) => b.addEventListener("click", () => selectCustomer(b.dataset.linkedSource)));
      void loadCustomerEngagement(id);
      if (secondaryState.legacyKnowledge.done) {
        bindLuokeArchiveInline(id);
        $$("#detail [data-legacy-merge]").forEach((b) => b.addEventListener("click", () => selectCustomer(b.dataset.legacyMerge)));
      }
      if (secondaryState.intakeProgress.done) bindIntakeRelease();
      if (secondaryState.initialOutreach.done) bindInitialOutreach(secondaryState.initialOutreach.value);
      applyEmployeeCustomerPermissions(c);

      $("#timelineSalesFilter")?.addEventListener("change", (ev) => {
        const uid = ev.currentTarget.value;
        const filtered = uid ? t.events.filter((e) => e.sales_owner_user_id === uid) : t.events;
        const panel = $("#customerTimelineEvents");
        if (panel) panel.innerHTML = eventsHtml(filtered);
      });
      $("#btnGoCanonicalCustomer")?.addEventListener("click", () => selectCustomer(c.merged_into));

      const history = $("#customerSystemHistory");
      if (history) history.addEventListener("toggle", async () => {
        if (!history.open || history.dataset.loaded) return;
        history.dataset.loaded = "1";
        const box = $("#customerChangesBody");
        if (box) box.innerHTML = `<div class="faint">正在加载变更历史…</div>`;
        try {
          const ch = await api(`/api/customers/${id}/changes`);
          currentChanges = ch.items || [];
          history.querySelector("summary").textContent = `变更历史 · ${currentChanges.length} 条`;
          if (box) box.innerHTML = changesHtml(currentChanges);
        } catch (e) {
          history.dataset.loaded = "";
          if (box) box.innerHTML = `<div class="alert bad">变更历史加载失败：${esc(e.message)}</div>`;
        }
      });

      document.body.classList.add("show-detail");
      $("#detail").scrollTop = keepScroll;
      if (opportunityId) requestAnimationFrame(() => focusOpportunityTarget(opportunityId, { smooth: opts.history !== false }));

      // Hydrate any secondary sections that arrived after core paint without blocking first paint.
      const stillSame = () => serial === customerDetailSerial && currentId === id;
      if (!secondaryState.intakeProgress.done) {
        void secondaryPromises.intakeProgress.then((val) => {
          if (!stillSame()) return;
          const slot = $("#slotIntakeProgress");
          if (slot) {
            slot.innerHTML = intakeProgressHtml(val);
            bindIntakeRelease();
            applyEmployeeCustomerPermissions(c);
          }
        });
      }
      if (!secondaryState.initialOutreach.done) {
        void secondaryPromises.initialOutreach.then((val) => {
          if (!stillSame()) return;
          const slot = $("#slotInitialOutreach");
          if (slot) {
            slot.innerHTML = lanjingInitialOutreachHtml(val);
            bindInitialOutreach(val);
            applyEmployeeCustomerPermissions(c);
          }
        });
      }
      if (!secondaryState.policyShadow.done) {
        void secondaryPromises.policyShadow.then((val) => {
          if (!stillSame()) return;
          const slot = $("#slotPolicyShadow");
          if (slot) slot.innerHTML = policyShadowHtml(val);
        });
      }
      if (!secondaryState.legacyKnowledge.done) {
        void secondaryPromises.legacyKnowledge.then((val) => {
          if (!stillSame()) return;
          const linkSlot = $("#slotLuokeArchiveLink");
          if (linkSlot) linkSlot.innerHTML = luokeArchiveLink(c, val);
          const profileSlot = $("#slotProfileBox");
          if (profileSlot && val) {
            const nextHtml = profileHtml(c, val);
            if (profileSlot.innerHTML !== nextHtml) profileSlot.innerHTML = nextHtml;
          }
          const panelSlot = $("#slotLuokeArchivePanel");
          if (panelSlot) {
            panelSlot.innerHTML = luokeArchivePanel(c, val);
            bindLuokeArchiveInline(id);
            $$("#detail [data-legacy-merge]").forEach((b) => b.addEventListener("click", () => selectCustomer(b.dataset.legacyMerge)));
          }
        });
      }
      if (!secondaryState.retainedGrowth.done) {
        void secondaryPromises.retainedGrowth.then((val) => {
          if (!stillSame()) return;
          const slot = $("#slotRetainedGrowth");
          if (slot) slot.innerHTML = retainedGrowthHtml(val);
        });
      }
      if (!secondaryState.p1h.done) {
        void secondaryPromises.p1h.then((val) => {
          if (!stillSame()) return;
          const slot = $("#slotCustomerP1");
          if (slot) slot.innerHTML = customerP1HistoryHtml(val?.items || []);
        });
      }
    };
  }

  // Instant visual feedback when clicking refresh-local or approve buttons.
  document.addEventListener("click", (e) => {
    const btn = e.target && e.target.closest ? e.target.closest("#approvalsBody [data-approval-refresh-local]") : null;
    if (btn && !btn.disabled) {
      const orig = btn.textContent;
      btn.dataset.origLabel = orig;
      btn.textContent = "更新时间中…";
      setTimeout(() => {
        if (btn.isConnected && !btn.disabled && btn.textContent === "更新时间中…") {
          btn.textContent = btn.dataset.origLabel || orig;
        }
      }, 8000);
    }
  }, true);
})();
