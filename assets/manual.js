(() => {
  "use strict";

  /** 构建左侧多级章节目录、GPU 滑动指示器与滚动高亮（ScrollSpy） */
  function initManualToc() {
    const article = document.getElementById("manualArticle");
    const tocNav = document.getElementById("manualTocNav");
    const scrollHost = document.getElementById("manualContentScroll");
    const searchInput = document.getElementById("manualTocSearch");
    const progressFill = document.getElementById("manualProgressFill");
    if (!article || !tocNav || !scrollHost) return;

    const headings = Array.from(article.querySelectorAll("h2[id], h3[id]"));
    tocNav.innerHTML = "";
    tocNav.classList.add("has-sliding-indicator");

    const indicator = document.createElement("span");
    indicator.className = "nav-indicator";
    indicator.setAttribute("aria-hidden", "true");
    tocNav.appendChild(indicator);

    const linkById = new Map();
    headings.forEach((h) => {
      const a = document.createElement("a");
      a.className = h.tagName === "H3" ? "manual-toc-link is-sub" : "manual-toc-link";
      a.href = `#${h.id}`;
      a.dataset.targetId = h.id;
      a.textContent = h.textContent.replace(/\s+/g, " ").trim();
      a.addEventListener("click", (ev) => {
        ev.preventDefault();
        h.scrollIntoView({ behavior: "smooth", block: "start" });
        setActive(h.id);
        try {
          window.history.replaceState(null, "", `#${h.id}`);
        } catch (_) {}
      });
      tocNav.appendChild(a);
      linkById.set(h.id, a);
    });

    let activeId = headings[0]?.id || "";
    let indicatorReady = false;

    const syncIndicator = (instant = false) => {
      const activeEl = linkById.get(activeId);
      if (!activeEl || activeEl.hidden || activeEl.offsetParent === null) {
        indicator.style.opacity = "0";
        return;
      }
      const cRect = tocNav.getBoundingClientRect();
      const aRect = activeEl.getBoundingClientRect();
      const y = aRect.top - cRect.top + tocNav.scrollTop;
      const h = Math.max(16, Math.round(aRect.height - 6));
      const topOffset = Math.round(y + (aRect.height - h) / 2);
      if (instant) indicator.style.transition = "none";
      indicator.style.transform = `translate3d(0, ${topOffset}px, 0)`;
      indicator.style.height = `${h}px`;
      indicator.style.opacity = "1";
      indicator.classList.add("is-ready");
      if (instant) {
        indicator.getBoundingClientRect();
        indicator.style.transition = "";
      }
    };

    const setActive = (id, instant = false) => {
      if (!id || !linkById.has(id)) return;
      activeId = id;
      linkById.forEach((el, key) => {
        el.classList.toggle("is-active", key === id);
      });
      const el = linkById.get(id);
      if (el && !instant) {
        const cRect = tocNav.getBoundingClientRect();
        const aRect = el.getBoundingClientRect();
        if (aRect.top < cRect.top + 16 || aRect.bottom > cRect.bottom - 16) {
          el.scrollIntoView({ block: "nearest" });
        }
      }
      syncIndicator(instant || !indicatorReady);
      indicatorReady = true;
    };

    // 滚动监听：同步阅读进度条与当前激活章节
    let scrollRaf = 0;
    const onScroll = () => {
      if (scrollRaf) return;
      scrollRaf = window.requestAnimationFrame(() => {
        scrollRaf = 0;
        const maxScroll = Math.max(1, scrollHost.scrollHeight - scrollHost.clientHeight);
        const pct = Math.min(100, Math.max(0, (scrollHost.scrollTop / maxScroll) * 100));
        if (progressFill) progressFill.style.width = `${pct.toFixed(1)}%`;

        const hostTop = scrollHost.getBoundingClientRect().top;
        let current = headings[0]?.id || "";
        for (const h of headings) {
          if (h.getBoundingClientRect().top - hostTop <= 72) {
            current = h.id;
          } else {
            break;
          }
        }
        if (current && current !== activeId) {
          setActive(current, false);
        }
      });
    };

    scrollHost.addEventListener("scroll", onScroll, { passive: true });
    window.addEventListener("resize", () => syncIndicator(true));

    // 目录搜索筛选
    if (searchInput) {
      const applyFilter = () => {
        const q = searchInput.value.trim().toLowerCase();
        linkById.forEach((el) => {
          const matched = !q || el.textContent.toLowerCase().includes(q);
          el.hidden = !matched;
        });
        syncIndicator(true);
      };
      searchInput.addEventListener("input", applyFilter);
      searchInput.addEventListener("keydown", (ev) => {
        if (ev.key === "Enter") {
          const first = Array.from(linkById.values()).find((el) => !el.hidden);
          if (first) first.click();
        }
      });
    }

    // 处理初始 hash
    const hashId = window.location.hash ? decodeURIComponent(window.location.hash.slice(1)) : "";
    if (hashId && linkById.has(hashId)) {
      const target = document.getElementById(hashId);
      if (target) target.scrollIntoView({ behavior: "auto", block: "start" });
      setActive(hashId, true);
    } else if (headings[0]) {
      setActive(headings[0].id, true);
    }
    onScroll();
  }

  /** 左侧目录一键折叠/展开 */
  function initTocCollapse() {
    const ws = document.getElementById("manualWorkspace");
    const btn = document.getElementById("manualTocToggle");
    if (!ws || !btn) return;
    btn.addEventListener("click", () => {
      const collapsed = ws.classList.toggle("is-toc-collapsed");
      btn.setAttribute("aria-expanded", String(!collapsed));
    });
  }

  /** 高清截图灯箱（支持上一张/下一张/Esc 退出） */
  function initLightbox() {
    const lightbox = document.getElementById("manualLightbox");
    const imgEl = document.getElementById("manualLightboxImg");
    const captionEl = document.getElementById("manualLightboxCaption");
    const prevBtn = document.getElementById("manualLightboxPrev");
    const nextBtn = document.getElementById("manualLightboxNext");
    const closeBtn = document.getElementById("manualLightboxClose");
    if (!lightbox || !imgEl) return;

    const figures = Array.from(document.querySelectorAll(".manual-figure"));
    let currentIdx = -1;

    const showAt = (idx) => {
      if (!figures.length) return;
      currentIdx = (idx + figures.length) % figures.length;
      const fig = figures[currentIdx];
      const srcImg = fig.querySelector("img");
      const cap = fig.querySelector("figcaption");
      if (!srcImg) return;
      imgEl.src = srcImg.src;
      imgEl.alt = srcImg.alt || "";
      if (captionEl) {
        captionEl.textContent = `[${currentIdx + 1}/${figures.length}] ${cap ? cap.textContent.trim() : srcImg.alt || ""}`;
      }
      lightbox.hidden = false;
    };

    const close = () => {
      lightbox.hidden = true;
    };

    figures.forEach((fig, idx) => {
      const frame = fig.querySelector(".manual-figure-frame");
      if (frame) {
        frame.addEventListener("click", () => showAt(idx));
      }
    });

    prevBtn?.addEventListener("click", (e) => { e.stopPropagation(); showAt(currentIdx - 1); });
    nextBtn?.addEventListener("click", (e) => { e.stopPropagation(); showAt(currentIdx + 1); });
    closeBtn?.addEventListener("click", close);
    lightbox.addEventListener("click", (e) => {
      if (e.target === lightbox) close();
    });
    document.addEventListener("keydown", (e) => {
      if (lightbox.hidden) return;
      if (e.key === "Escape") close();
      else if (e.key === "ArrowLeft") showAt(currentIdx - 1);
      else if (e.key === "ArrowRight") showAt(currentIdx + 1);
    });
  }

  /** 下载 HTML / PDF 按钮交互反馈 */
  function initDownloadActions() {
    document.querySelectorAll("[data-manual-download]").forEach((btn) => {
      btn.addEventListener("click", async (ev) => {
        const format = btn.dataset.manualDownload === "pdf" ? "pdf" : "html";
        if (btn.tagName === "A") {
          // 允许原生链接下载，同时给用户轻量 Toast 提示
          window.PowerPlanUI?.toast?.(
            format === "pdf" ? "正在生成并下载 PDF 说明书，请稍候..." : "正在打包并下载离线 HTML 说明书...",
            { level: "info" },
          );
          return;
        }
        ev.preventDefault();
        window.location.href = `/api/manual/download?format=${format}`;
      });
    });

    document.getElementById("manualPrintBtn")?.addEventListener("click", () => {
      window.print();
    });
  }

  /** A4 白纸打印预览切换（记忆状态，方便用户对照白纸印刷效果） */
  function initPaperPreviewMode() {
    const scrollHost = document.getElementById("manualContentScroll");
    const btn = document.getElementById("manualPaperModeBtn");
    if (!scrollHost || !btn) return;
    const STORAGE_KEY = "powerPlanManualPaperMode";
    const apply = (enabled, persist = false) => {
      scrollHost.classList.toggle("is-a4-paper", enabled);
      btn.setAttribute("aria-pressed", String(enabled));
      btn.classList.toggle("primary", enabled);
      btn.classList.toggle("secondary", !enabled);
      btn.textContent = enabled ? "跟随界面主题" : "A4 白纸预览";
      if (persist) {
        try { localStorage.setItem(STORAGE_KEY, enabled ? "1" : "0"); } catch (_) {}
      }
    };
    try {
      if (localStorage.getItem(STORAGE_KEY) === "1") apply(true, false);
    } catch (_) {}
    btn.addEventListener("click", () => {
      apply(!scrollHost.classList.contains("is-a4-paper"), true);
    });
  }

  function boot() {
    initManualToc();
    initTocCollapse();
    initLightbox();
    initDownloadActions();
    initPaperPreviewMode();
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", boot);
  } else {
    boot();
  }
})();
