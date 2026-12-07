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
