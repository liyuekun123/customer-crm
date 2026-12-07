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
