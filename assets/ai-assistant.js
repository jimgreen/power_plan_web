/**
 * Power Plan Web — DeepSeek + Agent Harness 全站 AI 规划助手控制台
 * 能力特性：
 * 1. 窗口大小可自由调节：悬浮窗标题栏拖拽移动 + 8 向缩放 + 停靠左缘调宽 + 最大化切换 + 尺寸持久化；
 * 2. 风格 100% 跟随主画面：绑定 ui-theme.css 10 套深浅主题变量，监听 powerplan:themechange 同步弹窗与内嵌 HTML 预览；
 * 3. 历史指令侧边栏：关键词 / 时间 / 状态多维筛选、GPU 滑动指示条、↳ 子指令展示、右键菜单、悬停删除、↑/↓ 键翻阅；
 * 4. 独立「结果」页与宽窗「分屏」：代码块一键复制、HTML 沙盒主题同步预览、上一份/下一份、打印、全屏、复制、下载；
 * 5. 指令排队与实时插入（Steer）：运行中不锁输入框、等候序列拖拽排序/上下移/撤回/删除、一键「插入当前」实时注入 ReAct 循环；
 * 6. 多账号本地命名空间隔离与高危操作二次模态确认。
 */
(() => {
  "use strict";

  const STORAGE_PREFIX = "powerPlanAiConsole_v2";
  const MODE_KEY = `${STORAGE_PREFIX}_mode`;
  const RECT_KEY = `${STORAGE_PREFIX}_rect`;
  const DOCK_WIDTH_KEY = `${STORAGE_PREFIX}_dockWidth`;
  const SIDEBAR_WIDTH_KEY = `${STORAGE_PREFIX}_sidebarWidth`;
  const SIDEBAR_OPEN_KEY = `${STORAGE_PREFIX}_sidebarOpen`;
  const VIEW_KEY = `${STORAGE_PREFIX}_view`;
  const SPLIT_RATIO_KEY = `${STORAGE_PREFIX}_splitRatio`;

  const RISK_LABELS = {
    read_only: "只读",
    write: "写操作",
    control: "控机任务",
    destructive: "高危删除",
  };

  const STATUS_LABELS = {
    done: "已完成",
    working: "处理中",
    waiting_approval: "待审批",
    error: "失败",
    cancelled: "已中止",
  };

  const tr = (text) => {
    const i18n = window.PowerPlanI18n;
    if (i18n && typeof i18n.translate === "function") {
      return i18n.translate(text, i18n.currentLanguage());
    }
    return text;
  };

  const escapeHtml = (value) =>
    String(value ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");

  function readJsonStorage(key, fallback) {
    try {
      const raw = localStorage.getItem(key);
      if (!raw) return fallback;
      return JSON.parse(raw);
    } catch {
      return fallback;
    }
  }

  function writeJsonStorage(key, val) {
    try {
      localStorage.setItem(key, JSON.stringify(val));
    } catch {
      /* ignore quota */
    }
  }

  function parseTimestampMs(str) {
    if (!str) return 0;
    const norm = String(str).replace(" ", "T");
    const t = Date.parse(norm);
    return Number.isFinite(t) ? t : 0;
  }

  function formatShortTime(str) {
    if (!str) return "—";
    const s = String(str);
    const today = new Date();
    const ymd = `${today.getFullYear()}-${String(today.getMonth() + 1).padStart(2, "0")}-${String(today.getDate()).padStart(2, "0")}`;
    if (s.startsWith(ymd)) return s.slice(11, 16);
    return s.slice(5, 16);
  }

  function formatDuration(ms) {
    const n = Number(ms || 0);
    if (!Number.isFinite(n) || n <= 0) return "";
    if (n < 1000) return `${n}ms`;
    return `${(n / 1000).toFixed(1)}s`;
  }

  /** 读取当前主画面主题变量，供内嵌 HTML 预览沙盒实时同步 */
  function collectHostThemeCss() {
    const cs = getComputedStyle(document.documentElement);
    const vars = [
      "--bg-canvas",
      "--bg-surface",
      "--bg-surface-solid",
      "--bg-subtle",
      "--bg-elevated",
      "--text-primary",
      "--text-secondary",
      "--text-muted",
      "--accent",
      "--accent-soft",
      "--accent-border",
      "--border-color",
      "--border-strong",
      "--ok",
      "--warn",
      "--danger",
      "--font-sans",
      "--font-mono",
    ];
    const decls = vars
      .map((name) => {
        const val = cs.getPropertyValue(name).trim();
        return val ? `${name}:${val};` : "";
      })
      .filter(Boolean)
      .join("");
    const themeAttr = document.documentElement.getAttribute("data-theme") || "";
    const isLight =
      themeAttr.includes("light") ||
      themeAttr.includes("ivory") ||
      themeAttr.includes("glacier") ||
      themeAttr.includes("jade") ||
      themeAttr.includes("mist");
    return { decls, colorScheme: isLight ? "light" : "dark", themeAttr };
  }

  function injectThemeIntoHtmlPreview(rawHtml) {
    const { decls, colorScheme } = collectHostThemeCss();
    const patchStyle = `<style id="__pp_host_theme__">:root{color-scheme:${colorScheme};${decls}}html,body{background:var(--bg-canvas,#0f172a)!important;color:var(--text-primary,#e2e8f0)!important;font-family:var(--font-sans,system-ui,sans-serif);margin:0;padding:12px;box-sizing:border-box;}table{border-collapse:collapse;width:100%;}th,td{border:1px solid var(--border-color,#334155);padding:5px 8px;vertical-align:middle;}a{color:var(--accent,#38bdf8);}</style><script>window.addEventListener("message",function(e){if(!e.data||e.data.type!=="pp-theme-sync")return;var el=document.getElementById("__pp_host_theme__");if(el){el.textContent=":root{color-scheme:"+e.data.colorScheme+";"+e.data.decls+"}html,body{background:var(--bg-canvas,#0f172a)!important;color:var(--text-primary,#e2e8f0)!important;font-family:var(--font-sans,system-ui,sans-serif);margin:0;padding:12px;box-sizing:border-box;}table{border-collapse:collapse;width:100%;}th,td{border:1px solid var(--border-color,#334155);padding:5px 8px;vertical-align:middle;}a{color:var(--accent,#38bdf8);}";}});</script>`;
    const s = String(rawHtml || "");
    if (/<\/head>/i.test(s)) return s.replace(/<\/head>/i, `${patchStyle}</head>`);
    if (/<html[^>]*>/i.test(s)) return s.replace(/<html[^>]*>/i, (m) => `${m}<head>${patchStyle}</head>`);
    return `<!doctype html><html><head><meta charset="utf-8">${patchStyle}</head><body>${s}</body></html>`;
  }

  /** 检测 Markdown 回复中是否包含完整 HTML 代码块，用于结果页沙盒可视化预览 */
  function extractHtmlReportBlock(rawText) {
    const text = String(rawText || "");
    const re = /```html\s*\n([\s\S]*?)```/gi;
    let match;
    while ((match = re.exec(text)) !== null) {
      const code = (match[1] || "").trim();
      if (/<!doctype\s+html|<html[\s>]|<svg[\s>]|<div[\s>]/i.test(code) && code.length >= 60) {
        return code;
      }
    }
    return "";
  }

  /** 安全高密度 Markdown 渲染（先全量 HTML 转义防 XSS，代码块带语言栏与复制按钮） */
  function renderSafeMarkdown(rawText) {
    const text = String(rawText || "").replace(/\r\n/g, "\n");
    if (!text.trim()) return "";

    const codeBlocks = [];
    const withPlaceholders = text.replace(/```([\w-]*)\n([\s\S]*?)```/g, (_, lang, code) => {
      const idx = codeBlocks.length;
      const cleanLang = String(lang || "text").trim() || "text";
      const trimmedCode = code.trimEnd();
      const encoded = encodeURIComponent(trimmedCode);
      codeBlocks.push(
        `<div class="ai-code-block"><div class="ai-code-head"><span>${escapeHtml(cleanLang)}</span><button type="button" class="ai-code-copy-btn" data-copy-code="${encoded}">${escapeHtml(tr("复制"))}</button></div><pre><code class="lang-${escapeHtml(cleanLang)}">${escapeHtml(trimmedCode)}</code></pre></div>`,
      );
      return `\u0000CODEBLOCK_${idx}\u0000`;
    });

    const lines = withPlaceholders.split("\n");
    const htmlParts = [];
    let i = 0;

    const inlineFmt = (line) => {
      let s = escapeHtml(line);
      s = s.replace(/`([^`]+)`/g, "<code>$1</code>");
      s = s.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
      s = s.replace(/\*([^*]+)\*/g, "<em>$1</em>");
      return s;
    };

    while (i < lines.length) {
      const line = lines[i];
      const trimmed = line.trim();
      if (!trimmed) {
        i += 1;
        continue;
      }
      if (/^\u0000CODEBLOCK_\d+\u0000$/.test(trimmed)) {
        const idx = Number(trimmed.match(/\d+/)[0]);
        htmlParts.push(codeBlocks[idx] || "");
        i += 1;
        continue;
      }
      if (/^-{3,}$/.test(trimmed)) {
        htmlParts.push("<hr>");
        i += 1;
        continue;
      }
      if (trimmed.includes("|") && i + 1 < lines.length && /^\s*\|?[\s:-]+\|[\s|:-]*$/.test(lines[i + 1])) {
        const splitRow = (r) =>
          r
            .trim()
            .replace(/^\|/, "")
            .replace(/\|$/, "")
            .split("|")
            .map((c) => inlineFmt(c.trim()));
        const headers = splitRow(line);
        i += 2;
        const bodyRows = [];
        while (i < lines.length && lines[i].trim().includes("|") && !/^\s*$/.test(lines[i])) {
          bodyRows.push(splitRow(lines[i]));
          i += 1;
        }
        htmlParts.push(
          `<table><thead><tr>${headers.map((h) => `<th>${h}</th>`).join("")}</tr></thead><tbody>${bodyRows
            .map((cols) => `<tr>${headers.map((_, ci) => `<td>${cols[ci] ?? ""}</td>`).join("")}</tr>`)
            .join("")}</tbody></table>`,
        );
        continue;
      }
      const heading = trimmed.match(/^(#{1,4})\s+(.+)$/);
      if (heading) {
        const level = heading[1].length;
        htmlParts.push(`<h${level}>${inlineFmt(heading[2])}</h${level}>`);
        i += 1;
        continue;
      }
      if (/^[-*•]\s+/.test(trimmed)) {
        const items = [];
        while (i < lines.length && /^[-*•]\s+/.test(lines[i].trim())) {
          items.push(`<li>${inlineFmt(lines[i].trim().replace(/^[-*•]\s+/, ""))}</li>`);
          i += 1;
        }
        htmlParts.push(`<ul>${items.join("")}</ul>`);
        continue;
      }
      if (/^\d+\.\s+/.test(trimmed)) {
        const items = [];
        while (i < lines.length && /^\d+\.\s+/.test(lines[i].trim())) {
          items.push(`<li>${inlineFmt(lines[i].trim().replace(/^\d+\.\s+/, ""))}</li>`);
          i += 1;
        }
        htmlParts.push(`<ol>${items.join("")}</ol>`);
        continue;
      }
      const para = [];
      while (
        i < lines.length &&
        lines[i].trim() &&
        !/^(#{1,4}\s+|[-*•]\s+|\d+\.\s+|-{3,}$|\u0000CODEBLOCK_\d+\u0000$)/.test(lines[i].trim())
      ) {
        if (lines[i].includes("|") && i + 1 < lines.length && /^\s*\|?[\s:-]+\|[\s|:-]*$/.test(lines[i + 1])) {
          break;
        }
        para.push(inlineFmt(lines[i]));
        i += 1;
      }
      htmlParts.push(`<p>${para.join("<br>")}</p>`);
    }
    return htmlParts.join("");
  }

  /** 检测当前主页面文件名与已选方案上下文 */
  function detectPageContext(overrideScheme) {
    const file = (window.location.pathname.split("/").pop() || "index.html").trim() || "index.html";
    const params = new URLSearchParams(window.location.search);
    let scheme = overrideScheme || params.get("scheme") || "";
    if (!scheme) {
      const sel = document.querySelector("#schemeSelect, #evalSchemeSelect, #optSchemeSelect, #relSchemeSelect, #freqSchemeSelect, select[name='scheme']");
      if (sel && sel.value) scheme = sel.value;
    }
    if (!scheme) {
      try {
        scheme = localStorage.getItem("powerPlanActiveScheme") || "";
      } catch {
        /* ignore */
      }
    }
    let resultFile = params.get("result") || "";
    if (!resultFile) {
      const rsel = document.querySelector("#resultFileSelect, #evalResultSelect");
      if (rsel && rsel.value) resultFile = rsel.value;
    }
    const language = window.PowerPlanI18n && typeof window.PowerPlanI18n.currentLanguage === "function"
      ? window.PowerPlanI18n.currentLanguage()
      : "zh-CN";
    return { page: file, scheme: String(scheme || ""), result_file: String(resultFile || ""), language };
  }

  /** 通用 JSON 请求 */
  async function apiJson(url, options = {}) {
    const resp = await fetch(url, {
      credentials: "same-origin",
      headers: { "Content-Type": "application/json", ...(options.headers || {}) },
      ...options,
    });
    const text = await resp.text();
    let data = {};
    try {
      data = text ? JSON.parse(text) : {};
    } catch {
      data = { message: text };
    }
    if (!resp.ok) {
      const err = new Error(data.message || data.error || `HTTP ${resp.status}`);
      err.status = resp.status;
      err.payload = data;
      throw err;
    }
    return data;
  }

  /** 流式消费 SSE POST 接口 */
  async function streamSsePost(url, payload, { signal, onEvent }) {
    const resp = await fetch(url, {
      method: "POST",
      credentials: "same-origin",
      headers: { "Content-Type": "application/json", Accept: "text/event-stream" },
      body: JSON.stringify(payload),
      signal,
    });
    if (!resp.ok) {
      let msg = `HTTP ${resp.status}`;
      try {
        const j = await resp.json();
        msg = j.message || j.error || msg;
      } catch {
        /* ignore */
      }
      throw new Error(msg);
    }
    if (!resp.body) throw new Error("浏览器不支持流式响应");
    const reader = resp.body.getReader();
    const decoder = new TextDecoder("utf-8");
    let buffer = "";
    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      let sepIdx;
      while ((sepIdx = buffer.indexOf("\n\n")) !== -1) {
        const rawBlock = buffer.slice(0, sepIdx);
        buffer = buffer.slice(sepIdx + 2);
        const lines = rawBlock.split(/\r?\n/);
        let evtName = "message";
        const dataLines = [];
        for (const ln of lines) {
          if (ln.startsWith("event:")) evtName = ln.slice(6).trim();
          else if (ln.startsWith("data:")) dataLines.push(ln.slice(5).trim());
        }
        if (!dataLines.length) continue;
        try {
          const parsed = JSON.parse(dataLines.join("\n"));
          onEvent(parsed.type || evtName, parsed);
        } catch {
          /* skip malformed */
        }
      }
    }
  }

  /** 快捷只读诊断预设（无需 DeepSeek Key 也能立即出结果） */
  const QUICK_DIAG_ITEMS = [
    { id: "schemes", label: "全部方案", tool: "powerplan_scheme_list", needScheme: false },
    { id: "precheck", label: "优化预检", tool: "powerplan_opt_precheck", needScheme: true },
    { id: "status", label: "系统状态", tool: "powerplan_system_status", needScheme: false },
    { id: "tasks", label: "后台任务", tool: "powerplan_tasks_list", needScheme: false },
    { id: "insights", label: "方案简报", tool: "powerplan_report_insights", needScheme: true },
  ];

  const SAMPLE_PROMPTS = [
    "对比当前所有方案的装机与经济指标，给出推荐配置表",
    "对当前方案做优化预检并分析潜在约束风险",
    "查看当前后台任务队列与系统运行状态",
    "诊断当前方案供电可靠性与频率安全指标",
  ];

  class PowerPlanAiConsole {
    constructor() {
      this.isOpen = false;
      this.mode = localStorage.getItem(MODE_KEY) || "modal"; // modal | dock | max
      if (!["modal", "dock", "max"].includes(this.mode)) this.mode = "modal";
      this.prevModeBeforeMax = "modal";
      this.view = localStorage.getItem(VIEW_KEY) || "log"; // log | result | split
      if (!["log", "result", "split"].includes(this.view)) this.view = "log";
      this.resultFullscreen = false;
      this.sidebarOpen = localStorage.getItem(SIDEBAR_OPEN_KEY) !== "0";
      this.sidebarWidth = Number(localStorage.getItem(SIDEBAR_WIDTH_KEY)) || 236;
      this.dockWidth = Number(localStorage.getItem(DOCK_WIDTH_KEY)) || 580;
      this.splitRatio = Number(localStorage.getItem(SPLIT_RATIO_KEY)) || 48;
      this.modalRect = readJsonStorage(RECT_KEY, null);

      this.username = "local";
      this.config = null;
      this.schemes = [];
      this.selectedScheme = "";
      this.selectedModel = "deepseek-chat";

      this.sessionId = "";
      this.commands = []; // 从服务端加载的全部历史指令（最新在前）
      this.selectedCommandId = "";
      this.activeCommandId = ""; // 当前正在流式执行的指令 ID
      this.isStreaming = false;
      this.abortController = null;
      this.liveAssistantTurn = null;

      // 筛选条件
      this.filterKeyword = "";
      this.filterTime = "all"; // all | today | 24h | 7d | 30d
      this.filterStatus = "all"; // all | done | working | waiting_approval | error | cancelled

      // 排队托盘（按用户名隔离存储）
      this.queue = [];
      this.queueCollapsed = false;
      this.dragQueueIndex = -1;

      // 输入框 ↑/↓ 历史翻阅游标
      this.historyCursor = -1;
      this.historyDraft = "";

      // 右键菜单上下文
      this.ctxTargetId = "";
      this.confirmResolver = null;
      this.toastTimer = null;
      this.htmlPreviewMode = "render"; // render | source

      this.mount();
    }

    userKey(suffix) {
      return `${STORAGE_PREFIX}_u_${this.username}_${suffix}`;
    }

    mount() {
      this.injectTopbarButton();
      this.buildDom();
      this.bindEvents();
      this.applyLayoutMode();
      this.applyViewMode();
      this.bootstrapData();
    }

    injectTopbarButton() {
      if (document.getElementById("topbarAiBtn")) return;
      const rightHost =
        document.querySelector(".topbar-right") ||
        document.querySelector(".topbar-actions") ||
        document.querySelector(".topbar");
      if (!rightHost) return;
      const btn = document.createElement("button");
      btn.type = "button";
      btn.id = "topbarAiBtn";
      btn.className = "topbar-ai-btn";
      btn.title = `${tr("AI 规划助手")} (Ctrl+J)`;
      btn.innerHTML = `<span class="ai-btn-dot"></span><span data-ai-t="AI 助手">${escapeHtml(tr("AI 助手"))}</span>`;
      btn.addEventListener("click", () => this.toggle());
      rightHost.insertBefore(btn, rightHost.firstChild);
      this.topbarBtn = btn;
    }

    buildDom() {
      // 悬浮轻遮罩
      const backdrop = document.createElement("div");
      backdrop.className = "ai-assistant-backdrop";
      document.body.appendChild(backdrop);
      this.backdrop = backdrop;

      // 主窗口容器
      const shell = document.createElement("section");
      shell.className = "ai-assistant-shell";
      shell.setAttribute("role", "dialog");
      shell.setAttribute("aria-label", tr("AI 规划助手"));
      shell.innerHTML = `
        <div class="ai-resize-edge ai-resize-n" data-resize="n"></div>
        <div class="ai-resize-edge ai-resize-s" data-resize="s"></div>
        <div class="ai-resize-edge ai-resize-w" data-resize="w"></div>
        <div class="ai-resize-edge ai-resize-e" data-resize="e"></div>
        <div class="ai-resize-edge ai-resize-nw" data-resize="nw"></div>
        <div class="ai-resize-edge ai-resize-ne" data-resize="ne"></div>
        <div class="ai-resize-edge ai-resize-sw" data-resize="sw"></div>
        <div class="ai-resize-edge ai-resize-se" data-resize="se" title="${escapeHtml(tr("拖拽调节大小，双击复位"))}"></div>
        <div class="ai-dock-resizer" data-role="dockResizer" title="${escapeHtml(tr("拖拽调节停靠宽度"))}"></div>

        <header class="ai-header" data-role="header">
          <div class="ai-header-left">
            <button type="button" class="ai-icon-btn" data-action="toggleSidebar" title="${escapeHtml(tr("历史指令栏"))}">☰</button>
            <div class="ai-title-wrap">
              <h2 class="ai-title" data-ai-t="AI 规划助手">${escapeHtml(tr("AI 规划助手"))}</h2>
              <span class="ai-status-pill" data-role="statusPill"><span class="ai-dot"></span><span data-role="statusText">${escapeHtml(tr("就绪"))}</span></span>
            </div>
            <select class="ai-select-compact" data-role="schemeSelect" title="${escapeHtml(tr("目标方案"))}"></select>
            <select class="ai-select-compact" data-role="modelSelect" title="${escapeHtml(tr("模型"))}"></select>
          </div>
          <div class="ai-header-actions">
            <button type="button" class="ai-icon-btn" data-action="newSession" title="${escapeHtml(tr("新建对话"))}" data-ai-t="新对话">${escapeHtml(tr("新对话"))}</button>
            <button type="button" class="ai-icon-btn" data-action="toggleSettings" title="${escapeHtml(tr("模型与审批设置"))}">⚙</button>
            <button type="button" class="ai-icon-btn" data-action="toggleDock" title="${escapeHtml(tr("悬浮 / 右侧停靠"))}">◫</button>
            <button type="button" class="ai-icon-btn" data-action="toggleMax" title="${escapeHtml(tr("最大化 / 还原"))}">⛶</button>
            <button type="button" class="ai-icon-btn" data-action="close" title="${escapeHtml(tr("关闭"))} (Esc)">✕</button>
          </div>
        </header>

        <div class="ai-settings-drawer" data-role="settingsDrawer">
          <div class="ai-settings-grid">
            <div class="ai-field">
              <label data-ai-t="DeepSeek API Key">${escapeHtml(tr("DeepSeek API Key"))}</label>
              <input type="password" data-role="cfgApiKey" placeholder="sk-..." autocomplete="off">
            </div>
            <div class="ai-field">
              <label data-ai-t="接口地址">${escapeHtml(tr("接口地址"))}</label>
              <input type="text" data-role="cfgBaseUrl" placeholder="https://api.deepseek.com">
            </div>
            <div class="ai-field">
              <label data-ai-t="默认模型">${escapeHtml(tr("默认模型"))}</label>
              <select data-role="cfgModel">
                <option value="deepseek-chat">deepseek-chat</option>
                <option value="deepseek-reasoner">deepseek-reasoner</option>
              </select>
            </div>
            <div class="ai-field">
              <label data-ai-t="审批策略">${escapeHtml(tr("审批策略"))}</label>
              <select data-role="cfgPolicy">
                <option value="write_and_control">${escapeHtml(tr("写与控机均需审批"))}</option>
                <option value="destructive_only">${escapeHtml(tr("仅高危删除审批"))}</option>
              </select>
            </div>
            <div class="ai-field">
              <label data-ai-t="温度">${escapeHtml(tr("温度"))}</label>
              <input type="number" step="0.1" min="0" max="1.5" data-role="cfgTemp" value="0.2">
            </div>
          </div>
          <div class="ai-settings-footer">
            <span class="ai-settings-msg" data-role="cfgMsg"></span>
            <div style="display:flex;gap:6px;flex-wrap:wrap;">
              <button type="button" class="ai-btn" data-action="testConfig" data-ai-t="测连通">${escapeHtml(tr("测连通"))}</button>
              <button type="button" class="ai-btn ai-btn-primary" data-action="saveConfig" data-ai-t="保存设置">${escapeHtml(tr("保存设置"))}</button>
            </div>
          </div>
        </div>

        <div class="ai-workspace" data-role="workspace">
          <div class="ai-sidebar-backdrop" data-role="sidebarBackdrop"></div>
          <aside class="ai-history-sidebar" data-role="historySidebar">
            <div class="ai-history-head">
              <div class="ai-history-head-row">
                <span class="ai-history-title"><span data-ai-t="历史指令">${escapeHtml(tr("历史指令"))}</span><span class="ai-count-badge" data-role="historyCount">0</span></span>
                <div style="display:flex;gap:3px;">
                  <button type="button" class="ai-icon-btn" style="height:22px;min-width:22px;padding:0 5px;" data-action="refreshHistory" title="${escapeHtml(tr("刷新历史"))}">↻</button>
                  <button type="button" class="ai-icon-btn is-danger" style="height:22px;min-width:22px;padding:0 5px;" data-action="clearHistory" title="${escapeHtml(tr("清空全部历史"))}">🗑</button>
                </div>
              </div>
              <div class="ai-search-box">
                <input type="text" class="ai-search-input" data-role="historySearch" placeholder="${escapeHtml(tr("搜索历史指令..."))}">
                <button type="button" class="ai-search-clear" data-role="historySearchClear" title="${escapeHtml(tr("清除"))}">×</button>
              </div>
              <div class="ai-filter-row">
                <select class="ai-filter-select" data-role="filterTime">
                  <option value="all">${escapeHtml(tr("全部时间"))}</option>
                  <option value="today">${escapeHtml(tr("今天"))}</option>
                  <option value="24h">${escapeHtml(tr("近 24 小时"))}</option>
                  <option value="7d">${escapeHtml(tr("近 7 天"))}</option>
                  <option value="30d">${escapeHtml(tr("近 30 天"))}</option>
                </select>
                <select class="ai-filter-select" data-role="filterStatus">
                  <option value="all">${escapeHtml(tr("全部状态"))}</option>
                  <option value="done">${escapeHtml(tr("已完成"))}</option>
                  <option value="working">${escapeHtml(tr("处理中"))}</option>
                  <option value="waiting_approval">${escapeHtml(tr("待审批"))}</option>
                  <option value="error">${escapeHtml(tr("失败"))}</option>
                  <option value="cancelled">${escapeHtml(tr("已中止"))}</option>
                </select>
              </div>
              <div class="ai-filter-meta" data-role="filterMeta">
                <span data-role="filterSummary"></span>
                <div style="display:flex;gap:6px;">
                  <button type="button" class="ai-link-btn" data-action="resetFilters" data-ai-t="重置">${escapeHtml(tr("重置"))}</button>
                  <button type="button" class="ai-link-btn is-danger" data-action="deleteFiltered" data-ai-t="删筛选">${escapeHtml(tr("删筛选"))}</button>
                </div>
              </div>
            </div>
            <div class="ai-history-list" data-role="historyList">
              <div class="ai-sidebar-indicator" data-role="sidebarIndicator"></div>
            </div>
          </aside>
          <div class="ai-sidebar-resizer" data-role="sidebarResizer"></div>

          <div class="ai-main-pane">
            <div class="ai-view-bar">
              <div class="ai-tabs" role="tablist">
                <button type="button" class="ai-tab-btn" data-view="log" data-ai-t="日志">${escapeHtml(tr("日志"))}</button>
                <button type="button" class="ai-tab-btn" data-view="result"><span data-ai-t="结果">${escapeHtml(tr("结果"))}</span><span class="ai-tab-badge" data-role="resultDot" style="display:none;"></span></button>
                <button type="button" class="ai-tab-btn ai-tab-split" data-view="split" data-ai-t="分屏">${escapeHtml(tr("分屏"))}</button>
              </div>
              <div class="ai-view-tools" data-role="resultToolbar">
                <button type="button" class="ai-icon-btn" data-action="prevResult" title="${escapeHtml(tr("上一份结果"))}">‹</button>
                <button type="button" class="ai-icon-btn" data-action="nextResult" title="${escapeHtml(tr("下一份结果"))}">›</button>
                <button type="button" class="ai-icon-btn" data-action="copyResult" title="${escapeHtml(tr("复制结果"))}" data-ai-t="复制">${escapeHtml(tr("复制"))}</button>
                <button type="button" class="ai-icon-btn" data-action="downloadResult" title="${escapeHtml(tr("下载 Markdown"))}" data-ai-t="下载">${escapeHtml(tr("下载"))}</button>
                <button type="button" class="ai-icon-btn" data-action="printResult" title="${escapeHtml(tr("打印 / 另存 PDF"))}" data-ai-t="打印">${escapeHtml(tr("打印"))}</button>
                <button type="button" class="ai-icon-btn" data-action="toggleResultFs" title="${escapeHtml(tr("结果全屏"))}" data-role="resultFsBtn">⤢</button>
              </div>
            </div>

            <div class="ai-quick-strip" data-role="quickStrip"></div>

            <div class="ai-views-stage view-log" data-role="viewsStage">
              <div class="ai-log-pane" data-role="logPane">
                <div class="ai-messages" data-role="messages"></div>
              </div>
              <div class="ai-split-resizer" data-role="splitResizer"></div>
              <div class="ai-result-pane" data-role="resultPane">
                <div class="ai-result-meta-bar" data-role="resultMetaBar" style="display:none;">
                  <div class="ai-result-title-group">
                    <div class="ai-result-prompt" data-role="resultPrompt"></div>
                    <div class="ai-result-sub" data-role="resultSub"></div>
                  </div>
                  <div style="display:flex;gap:4px;flex-shrink:0;">
                    <button type="button" class="ai-icon-btn" data-action="refillSelected" data-ai-t="填入重发">${escapeHtml(tr("填入重发"))}</button>
                    <button type="button" class="ai-icon-btn is-danger" data-action="deleteSelected" data-ai-t="删除">${escapeHtml(tr("删除"))}</button>
                  </div>
                </div>
                <div class="ai-result-body" data-role="resultBody"></div>
              </div>
            </div>

            <div class="ai-composer-wrap">
              <div class="ai-queue-tray" data-role="queueTray">
                <div class="ai-queue-head" data-action="toggleQueueCollapse">
                  <span><span data-ai-t="等候序列">${escapeHtml(tr("等候序列"))}</span> <span class="ai-count-badge" data-role="queueCount">0</span></span>
                  <div style="display:flex;align-items:center;gap:8px;">
                    <button type="button" class="ai-link-btn is-danger" data-action="clearQueue" data-ai-t="清空队列">${escapeHtml(tr("清空队列"))}</button>
                    <span data-role="queueArrow">▾</span>
                  </div>
                </div>
                <div class="ai-queue-list" data-role="queueList"></div>
              </div>

              <div class="ai-composer">
                <div class="ai-input-row">
                  <textarea class="ai-textarea" rows="1" data-role="input" placeholder="${escapeHtml(tr("输入规划/分析/求解指令（Enter 发送或排队，Shift+Enter 换行，↑/↓ 翻阅历史）"))}"></textarea>
                  <div class="ai-send-stack">
                    <button type="button" class="ai-btn" data-action="enqueueInput" title="${escapeHtml(tr("加入等候队列"))}" data-ai-t="排队">${escapeHtml(tr("排队"))}</button>
                    <button type="button" class="ai-btn" data-action="steerInput" data-role="steerBtn" style="display:none;" title="${escapeHtml(tr("实时插入当前执行中的指令"))}" data-ai-t="插入">${escapeHtml(tr("插入"))}</button>
                    <button type="button" class="ai-btn ai-btn-danger" data-action="stopStream" data-role="stopBtn" style="display:none;" data-ai-t="中止">${escapeHtml(tr("中止"))}</button>
                    <button type="button" class="ai-btn ai-btn-primary" data-action="sendInput" data-role="sendBtn" data-ai-t="发送">${escapeHtml(tr("发送"))}</button>
                  </div>
                </div>
                <div class="ai-composer-foot">
                  <span data-role="composerHint">Ctrl+J</span>
                  <span data-role="concurrencyInfo"></span>
                </div>
              </div>
            </div>
          </div>
        </div>
      `;
      document.body.appendChild(shell);
      this.shell = shell;

      // 右键上下文菜单
      const ctxMenu = document.createElement("div");
      ctxMenu.className = "ai-ctx-menu";
      ctxMenu.innerHTML = `
        <button type="button" class="ai-ctx-item" data-ctx="openResult"><span data-ai-t="在结果页查看">${escapeHtml(tr("在结果页查看"))}</span></button>
        <button type="button" class="ai-ctx-item" data-ctx="refill"><span data-ai-t="填入编辑重发">${escapeHtml(tr("填入编辑重发"))}</span></button>
        <button type="button" class="ai-ctx-item" data-ctx="enqueue"><span data-ai-t="加入等候队列">${escapeHtml(tr("加入等候队列"))}</span></button>
        <div class="ai-ctx-sep"></div>
        <button type="button" class="ai-ctx-item is-danger" data-ctx="deleteOne"><span data-ai-t="删除该条指令">${escapeHtml(tr("删除该条指令"))}</span></button>
        <button type="button" class="ai-ctx-item is-danger" data-ctx="deleteFiltered"><span data-ai-t="删除当前筛选">${escapeHtml(tr("删除当前筛选"))}</span></button>
        <button type="button" class="ai-ctx-item is-danger" data-ctx="clearAll"><span data-ai-t="清空全部历史">${escapeHtml(tr("清空全部历史"))}</span></button>
      `;
      document.body.appendChild(ctxMenu);
      this.ctxMenu = ctxMenu;

      // 高危二次确认弹窗
      const confirmMask = document.createElement("div");
      confirmMask.className = "ai-confirm-mask";
      confirmMask.innerHTML = `
        <div class="ai-confirm-box" role="alertdialog" aria-modal="true">
          <h3 class="ai-confirm-title" data-role="confirmTitle"></h3>
          <p class="ai-confirm-body" data-role="confirmBody"></p>
          <div class="ai-confirm-actions">
            <button type="button" class="ai-btn ai-btn-ghost" data-role="confirmCancel">${escapeHtml(tr("取消"))}</button>
            <button type="button" class="ai-btn ai-btn-danger" data-role="confirmOk">${escapeHtml(tr("确认删除"))}</button>
          </div>
        </div>
      `;
      document.body.appendChild(confirmMask);
      this.confirmMask = confirmMask;

      // Toast
      const toast = document.createElement("div");
      toast.className = "ai-toast";
      document.body.appendChild(toast);
      this.toastEl = toast;

      // 缓存高频节点
      this.el = {};
      shell.querySelectorAll("[data-role]").forEach((node) => {
        this.el[node.getAttribute("data-role")] = node;
      });
      this.el.confirmTitle = confirmMask.querySelector("[data-role='confirmTitle']");
      this.el.confirmBody = confirmMask.querySelector("[data-role='confirmBody']");
      this.el.confirmCancel = confirmMask.querySelector("[data-role='confirmCancel']");
      this.el.confirmOk = confirmMask.querySelector("[data-role='confirmOk']");

      this.renderQuickStrip();
      this.renderEmptyMessages();
      this.renderResultPane();
    }

    bindEvents() {
      // 全局快捷键 Ctrl+J / Esc
      document.addEventListener("keydown", (e) => {
        if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "j") {
          e.preventDefault();
          this.toggle();
          return;
        }
        if (e.key === "Escape") {
          if (this.confirmMask.classList.contains("is-open")) {
            this.resolveConfirm(false);
            return;
          }
          if (this.ctxMenu.classList.contains("is-open")) {
            this.closeContextMenu();
            return;
          }
          if (this.resultFullscreen) {
            this.toggleResultFullscreen(false);
            return;
          }
          if (this.isOpen && this.mode === "max") {
            this.mode = this.prevModeBeforeMax || "modal";
            this.applyLayoutMode();
            return;
          }
          if (this.isOpen && this.mode === "modal") {
            this.close();
          }
        }
      });

      // 点击页面空白关闭右键菜单
      document.addEventListener("click", (e) => {
        if (this.ctxMenu.classList.contains("is-open") && !this.ctxMenu.contains(e.target)) {
          this.closeContextMenu();
        }
      });

      // 主题 & 语言变更联动主画面
      window.addEventListener("powerplan:themechange", () => this.syncIframeTheme());
      window.addEventListener("powerplan:langchange", () => this.refreshTranslations());
      window.addEventListener("resize", () => this.handleViewportResize());

      // 主窗口内声明式按钮代理
      this.shell.addEventListener("click", (e) => {
        // 代码块复制按钮
        const copyBtn = e.target.closest("[data-copy-code]");
        if (copyBtn) {
          const raw = decodeURIComponent(copyBtn.getAttribute("data-copy-code") || "");
          this.copyText(raw, tr("代码已复制"));
          return;
        }
        // HTML 预览切换按钮
        const htmlToggle = e.target.closest("[data-html-preview-toggle]");
        if (htmlToggle) {
          this.htmlPreviewMode = this.htmlPreviewMode === "render" ? "source" : "render";
          this.renderResultPane();
          return;
        }
        // 视图标签切换
        const tabBtn = e.target.closest("[data-view]");
        if (tabBtn) {
          this.setView(tabBtn.getAttribute("data-view"));
          return;
        }
        // 动作按钮
        const actBtn = e.target.closest("[data-action]");
        if (!actBtn) return;
        const action = actBtn.getAttribute("data-action");
        if (action === "clearQueue") {
          e.stopPropagation();
        }
        this.dispatchAction(action);
      });

      // 右键菜单项
      this.ctxMenu.addEventListener("click", (e) => {
        const item = e.target.closest("[data-ctx]");
        if (!item) return;
        const act = item.getAttribute("data-ctx");
        const targetId = this.ctxTargetId;
        this.closeContextMenu();
        this.handleContextAction(act, targetId);
      });

      // 二次确认弹窗按钮
      this.el.confirmCancel.addEventListener("click", () => this.resolveConfirm(false));
      this.el.confirmOk.addEventListener("click", () => this.resolveConfirm(true));
      this.confirmMask.addEventListener("click", (e) => {
        if (e.target === this.confirmMask) this.resolveConfirm(false);
      });

      // 窄窗侧边栏遮罩点击关闭
      this.el.sidebarBackdrop.addEventListener("click", () => this.toggleSidebar(false));

      // 方案/模型选择
      this.el.schemeSelect.addEventListener("change", () => {
        this.selectedScheme = this.el.schemeSelect.value;
      });
      this.el.modelSelect.addEventListener("change", () => {
        this.selectedModel = this.el.modelSelect.value;
      });

      // 历史筛选联动
      this.el.historySearch.addEventListener("input", () => {
        this.filterKeyword = this.el.historySearch.value.trim();
        this.el.historySearchClear.classList.toggle("is-visible", Boolean(this.filterKeyword));
        this.renderHistoryList();
      });
      this.el.historySearchClear.addEventListener("click", () => {
        this.el.historySearch.value = "";
        this.filterKeyword = "";
        this.el.historySearchClear.classList.remove("is-visible");
        this.renderHistoryList();
      });
      this.el.filterTime.addEventListener("change", () => {
        this.filterTime = this.el.filterTime.value;
        this.renderHistoryList();
      });
      this.el.filterStatus.addEventListener("change", () => {
        this.filterStatus = this.el.filterStatus.value;
        this.renderHistoryList();
      });

      // 历史列表点击与右键
      this.el.historyList.addEventListener("click", (e) => {
        const delBtn = e.target.closest("[data-cmd-del]");
        if (delBtn) {
          e.stopPropagation();
          this.confirmDeleteCommand(delBtn.getAttribute("data-cmd-del"));
          return;
        }
        const card = e.target.closest("[data-cmd-id]");
        if (card) {
          const cid = card.getAttribute("data-cmd-id");
          this.selectCommand(cid, { openResultIfLog: true });
          if (this.el.workspace.classList.contains("is-narrow")) {
            this.toggleSidebar(false);
          }
        }
      });

      this.el.historyList.addEventListener("contextmenu", (e) => {
        const card = e.target.closest("[data-cmd-id]");
        if (!card) return;
        e.preventDefault();
        this.openContextMenu(e.clientX, e.clientY, card.getAttribute("data-cmd-id"));
      });

      // 输入框自适应高度、Enter 发送/排队、Ctrl+Shift+Enter 插入、↑/↓ 翻阅历史
      const ta = this.el.input;
      ta.addEventListener("input", () => {
        this.autoResizeTextarea();
        this.historyCursor = -1;
      });
      ta.addEventListener("keydown", (e) => {
        if (e.key === "Enter" && !e.shiftKey && !e.isComposing) {
          e.preventDefault();
          if (e.ctrlKey && this.isStreaming) {
            this.handleSteerFromInput();
          } else {
            this.handleSendOrQueue();
          }
          return;
        }
        if (e.key === "ArrowUp" && !e.shiftKey && !e.ctrlKey && !e.altKey) {
          const pos = ta.selectionStart;
          const firstLineEnd = ta.value.indexOf("\n");
          if (pos === 0 || firstLineEnd === -1 || pos <= firstLineEnd) {
            const prompts = this.commands.map((c) => c.prompt).filter(Boolean);
            if (!prompts.length) return;
            e.preventDefault();
            if (this.historyCursor === -1) this.historyDraft = ta.value;
            this.historyCursor = Math.min(prompts.length - 1, this.historyCursor + 1);
            ta.value = prompts[this.historyCursor];
            this.autoResizeTextarea();
          }
        } else if (e.key === "ArrowDown" && !e.shiftKey && !e.ctrlKey && !e.altKey && this.historyCursor >= 0) {
          const pos = ta.selectionStart;
          const lastNl = ta.value.lastIndexOf("\n");
          if (lastNl === -1 || pos > lastNl) {
            const prompts = this.commands.map((c) => c.prompt).filter(Boolean);
            e.preventDefault();
            this.historyCursor -= 1;
            ta.value = this.historyCursor < 0 ? this.historyDraft : prompts[this.historyCursor];
            this.autoResizeTextarea();
          }
        }
      });

      // 排队列表操作与拖拽排序
      this.bindQueueEvents();
      // 窗口拖动、8向缩放、停靠调宽、侧边栏调宽、分屏分隔条拖动
      this.bindDragAndResize();
    }

    bindQueueEvents() {
      const list = this.el.queueList;
      list.addEventListener("click", (e) => {
        const btn = e.target.closest("[data-q-act]");
        if (!btn) return;
        const idx = Number(btn.getAttribute("data-q-idx"));
        const act = btn.getAttribute("data-q-act");
        if (!Number.isInteger(idx) || idx < 0 || idx >= this.queue.length) return;
        if (act === "up" && idx > 0) {
          [this.queue[idx - 1], this.queue[idx]] = [this.queue[idx], this.queue[idx - 1]];
          this.saveAndRenderQueue();
        } else if (act === "down" && idx < this.queue.length - 1) {
          [this.queue[idx + 1], this.queue[idx]] = [this.queue[idx], this.queue[idx + 1]];
          this.saveAndRenderQueue();
        } else if (act === "recall") {
          const [item] = this.queue.splice(idx, 1);
          this.el.input.value = item.text;
          this.autoResizeTextarea();
          this.el.input.focus();
          this.saveAndRenderQueue();
        } else if (act === "delete") {
          this.queue.splice(idx, 1);
          this.saveAndRenderQueue();
        } else if (act === "steer") {
          this.steerQueueItem(idx);
        }
      });

      list.addEventListener("dragstart", (e) => {
        const row = e.target.closest(".ai-queue-item");
        if (!row) return;
        this.dragQueueIndex = Number(row.getAttribute("data-q-idx"));
        e.dataTransfer.effectAllowed = "move";
      });
      list.addEventListener("dragover", (e) => {
        const row = e.target.closest(".ai-queue-item");
        if (!row || this.dragQueueIndex < 0) return;
        e.preventDefault();
        list.querySelectorAll(".ai-queue-item.is-drag-over").forEach((n) => n.classList.remove("is-drag-over"));
        row.classList.add("is-drag-over");
      });
      list.addEventListener("dragleave", (e) => {
        const row = e.target.closest(".ai-queue-item");
        if (row) row.classList.remove("is-drag-over");
      });
      list.addEventListener("drop", (e) => {
        e.preventDefault();
        const row = e.target.closest(".ai-queue-item");
        list.querySelectorAll(".ai-queue-item.is-drag-over").forEach((n) => n.classList.remove("is-drag-over"));
        if (!row || this.dragQueueIndex < 0) return;
        const targetIdx = Number(row.getAttribute("data-q-idx"));
        if (targetIdx !== this.dragQueueIndex && targetIdx >= 0 && targetIdx < this.queue.length) {
          const [moved] = this.queue.splice(this.dragQueueIndex, 1);
          this.queue.splice(targetIdx, 0, moved);
          this.saveAndRenderQueue();
        }
        this.dragQueueIndex = -1;
      });
      list.addEventListener("dragend", () => {
        this.dragQueueIndex = -1;
        list.querySelectorAll(".ai-queue-item.is-drag-over").forEach((n) => n.classList.remove("is-drag-over"));
      });
    }

    bindDragAndResize() {
      // 1. 悬浮窗标题栏拖拽移动
      this.el.header.addEventListener("mousedown", (e) => {
        if (this.mode !== "modal") return;
        if (e.target.closest("button, select, input, a")) return;
        e.preventDefault();
        const rect = this.shell.getBoundingClientRect();
        const startX = e.clientX;
        const startY = e.clientY;
        const origLeft = rect.left;
        const origTop = rect.top;
        this.shell.classList.add("is-dragging");
        const onMove = (mv) => {
          const w = rect.width;
          const h = rect.height;
          const nextLeft = Math.max(6, Math.min(window.innerWidth - w - 6, origLeft + (mv.clientX - startX)));
          const nextTop = Math.max(6, Math.min(window.innerHeight - h - 6, origTop + (mv.clientY - startY)));
          this.shell.style.left = `${Math.round(nextLeft)}px`;
          this.shell.style.top = `${Math.round(nextTop)}px`;
        };
        const onUp = () => {
          this.shell.classList.remove("is-dragging");
          document.removeEventListener("mousemove", onMove);
          document.removeEventListener("mouseup", onUp);
          this.persistModalRect();
        };
        document.addEventListener("mousemove", onMove);
        document.addEventListener("mouseup", onUp);
      });

      // 2. 悬浮窗 8 向边缘与角柄缩放
      this.shell.querySelectorAll("[data-resize]").forEach((handle) => {
        handle.addEventListener("dblclick", () => {
          if (this.mode !== "modal") return;
          this.modalRect = null;
          localStorage.removeItem(RECT_KEY);
          this.applyModalRect();
          this.showToast(tr("窗口尺寸已复位"));
        });
        handle.addEventListener("mousedown", (e) => {
          if (this.mode !== "modal") return;
          e.preventDefault();
          e.stopPropagation();
          const dir = handle.getAttribute("data-resize");
          const rect = this.shell.getBoundingClientRect();
          const startX = e.clientX;
          const startY = e.clientY;
          const minW = 500;
          const minH = 400;
          const maxW = window.innerWidth - 12;
          const maxH = window.innerHeight - 12;
          this.shell.classList.add("is-resizing");

          const onMove = (mv) => {
            const dx = mv.clientX - startX;
            const dy = mv.clientY - startY;
            let left = rect.left;
            let top = rect.top;
            let width = rect.width;
            let height = rect.height;

            if (dir.includes("e")) {
              width = Math.max(minW, Math.min(maxW - left, rect.width + dx));
            }
            if (dir.includes("s")) {
              height = Math.max(minH, Math.min(maxH - top, rect.height + dy));
            }
            if (dir.includes("w")) {
              const newW = Math.max(minW, Math.min(rect.right - 6, rect.width - dx));
              left = rect.right - newW;
              width = newW;
            }
            if (dir.includes("n")) {
              const newH = Math.max(minH, Math.min(rect.bottom - 6, rect.height - dy));
              top = rect.bottom - newH;
              height = newH;
            }

            this.shell.style.left = `${Math.round(left)}px`;
            this.shell.style.top = `${Math.round(top)}px`;
            this.shell.style.width = `${Math.round(width)}px`;
            this.shell.style.height = `${Math.round(height)}px`;
            this.updateResponsiveState();
          };
          const onUp = () => {
            this.shell.classList.remove("is-resizing");
            document.removeEventListener("mousemove", onMove);
            document.removeEventListener("mouseup", onUp);
            this.persistModalRect();
            this.updateResponsiveState();
          };
          document.addEventListener("mousemove", onMove);
          document.addEventListener("mouseup", onUp);
        });
      });

      // 3. 右侧停靠态左缘调宽
      this.el.dockResizer.addEventListener("mousedown", (e) => {
        if (this.mode !== "dock") return;
        e.preventDefault();
        this.el.dockResizer.classList.add("is-dragging");
        this.shell.classList.add("is-resizing");
        const onMove = (mv) => {
          const w = Math.max(440, Math.min(Math.round(window.innerWidth * 0.82), window.innerWidth - mv.clientX));
          this.dockWidth = w;
          document.documentElement.style.setProperty("--ai-dock-width", `${w}px`);
          this.updateResponsiveState();
        };
        const onUp = () => {
          this.el.dockResizer.classList.remove("is-dragging");
          this.shell.classList.remove("is-resizing");
          localStorage.setItem(DOCK_WIDTH_KEY, String(this.dockWidth));
          document.removeEventListener("mousemove", onMove);
          document.removeEventListener("mouseup", onUp);
        };
        document.addEventListener("mousemove", onMove);
        document.addEventListener("mouseup", onUp);
      });

      // 4. 左侧历史栏右缘调宽
      this.el.sidebarResizer.addEventListener("mousedown", (e) => {
        e.preventDefault();
        this.el.sidebarResizer.classList.add("is-dragging");
        const startX = e.clientX;
        const origW = this.el.historySidebar.getBoundingClientRect().width;
        const onMove = (mv) => {
          const next = Math.max(186, Math.min(360, origW + (mv.clientX - startX)));
          this.sidebarWidth = Math.round(next);
          this.shell.style.setProperty("--ai-sidebar-width", `${this.sidebarWidth}px`);
        };
        const onUp = () => {
          this.el.sidebarResizer.classList.remove("is-dragging");
          localStorage.setItem(SIDEBAR_WIDTH_KEY, String(this.sidebarWidth));
          document.removeEventListener("mousemove", onMove);
          document.removeEventListener("mouseup", onUp);
        };
        document.addEventListener("mousemove", onMove);
        document.addEventListener("mouseup", onUp);
      });

      // 5. 分屏中间竖向分隔条调比例
      this.el.splitResizer.addEventListener("mousedown", (e) => {
        e.preventDefault();
        this.el.splitResizer.classList.add("is-dragging");
        const stageRect = this.el.viewsStage.getBoundingClientRect();
        const onMove = (mv) => {
          if (stageRect.width <= 0) return;
          const pct = Math.max(28, Math.min(72, ((mv.clientX - stageRect.left) / stageRect.width) * 100));
          this.splitRatio = Math.round(pct);
          this.el.viewsStage.style.setProperty("--ai-split-ratio", `${this.splitRatio}%`);
        };
        const onUp = () => {
          this.el.splitResizer.classList.remove("is-dragging");
          localStorage.setItem(SPLIT_RATIO_KEY, String(this.splitRatio));
          document.removeEventListener("mousemove", onMove);
          document.removeEventListener("mouseup", onUp);
        };
        document.addEventListener("mousemove", onMove);
        document.addEventListener("mouseup", onUp);
      });
    }

    async bootstrapData() {
      await Promise.allSettled([this.loadConfig(), this.loadSchemes()]);
      // 按当前登录用户加载隔离的队列与历史指令
      this.queue = readJsonStorage(this.userKey("queue"), []);
      if (!Array.isArray(this.queue)) this.queue = [];
      this.sessionId = localStorage.getItem(this.userKey("sessionId")) || "";
      this.saveAndRenderQueue();
      await this.loadCommands();
    }

    async loadConfig() {
      try {
        const res = await apiJson("/api/ai/config");
        const cfg = res.config || {};
        this.config = cfg;
        this.username = String(cfg.username || "local");
        this.selectedModel = cfg.model || "deepseek-chat";
        this.populateModels(cfg.supported_models || []);
        this.populateSettingsForm(cfg);
        this.updateStatusBadge();
        this.updateConcurrencyText(cfg.concurrency);
      } catch {
        this.populateModels([]);
      }
    }

    async loadSchemes() {
      try {
        const res = await apiJson("/api/planning/schemes");
        const list = Array.isArray(res.schemes) ? res.schemes : Array.isArray(res) ? res : [];
        this.schemes = list.map((s) => (typeof s === "string" ? s : s.name || s.scheme || "")).filter(Boolean);
      } catch {
        this.schemes = [];
      }
      const detected = detectPageContext();
      this.selectedScheme = detected.scheme || this.schemes[0] || "";
      const sel = this.el.schemeSelect;
      sel.innerHTML = `<option value="">${escapeHtml(tr("全局上下文"))}</option>` +
        this.schemes.map((nm) => `<option value="${escapeHtml(nm)}">${escapeHtml(nm)}</option>`).join("");
      sel.value = this.selectedScheme;
    }

    populateModels(supported) {
      const models = supported.length
        ? supported
        : [
            { id: "deepseek-chat", label: "deepseek-chat" },
            { id: "deepseek-reasoner", label: "deepseek-reasoner" },
          ];
      this.el.modelSelect.innerHTML = models
        .map((m) => `<option value="${escapeHtml(m.id)}">${escapeHtml(m.id)}</option>`)
        .join("");
      this.el.modelSelect.value = this.selectedModel;
    }

    populateSettingsForm(cfg) {
      this.el.cfgApiKey.value = "";
      this.el.cfgApiKey.placeholder = cfg.has_api_key ? `${cfg.api_key_masked} (${tr("已配置")})` : "sk-...";
      this.el.cfgBaseUrl.value = cfg.base_url || "https://api.deepseek.com";
      this.el.cfgModel.value = cfg.model || "deepseek-chat";
      this.el.cfgPolicy.value = cfg.approval_policy || "write_and_control";
      this.el.cfgTemp.value = cfg.temperature ?? 0.2;
      const editable = cfg.can_edit_config !== false;
      this.shell.querySelector("[data-action='saveConfig']").disabled = !editable;
    }

    async loadCommands() {
      try {
        const res = await apiJson("/api/ai/commands");
        this.commands = Array.isArray(res.commands) ? res.commands : [];
        if (res.concurrency) this.updateConcurrencyText(res.concurrency);
        if (!this.selectedCommandId && this.commands.length) {
          this.selectedCommandId = this.commands[0].id;
        } else if (this.selectedCommandId && !this.commands.some((c) => c.id === this.selectedCommandId)) {
          this.selectedCommandId = this.commands.length ? this.commands[0].id : "";
        }
        this.renderHistoryList();
        this.renderResultPane();
      } catch {
        /* ignore if unauth */
      }
    }

    updateConcurrencyText(info) {
      if (!info || !this.el.concurrencyInfo) return;
      const g = Number(info.active_global || 0);
      const mg = Number(info.max_global || 200);
      this.el.concurrencyInfo.textContent = `${this.username} · ${g}/${mg}`;
    }

    updateStatusBadge() {
      const pill = this.el.statusPill;
      const text = this.el.statusText;
      pill.classList.remove("is-ready", "is-busy", "is-warn");
      if (this.isStreaming) {
        pill.classList.add("is-busy");
        text.textContent = tr("执行中");
      } else if (this.config && this.config.has_api_key) {
        pill.classList.add("is-ready");
        text.textContent = "DeepSeek";
      } else {
        pill.classList.add("is-warn");
        text.textContent = tr("离线诊断");
      }
      if (this.topbarBtn) {
        this.topbarBtn.classList.toggle("is-busy", this.isStreaming);
      }
      this.el.stopBtn.style.display = this.isStreaming ? "inline-flex" : "none";
      this.el.steerBtn.style.display = this.isStreaming ? "inline-flex" : "none";
      this.el.sendBtn.textContent = this.isStreaming ? tr("排队发") : tr("发送");
    }

    /* =====================================================================
     * 窗口显隐、模式切换（悬浮 / 停靠 / 最大化）与响应式布局
     * ===================================================================== */
    toggle() {
      if (this.isOpen) this.close();
      else this.open();
    }

    open() {
      this.isOpen = true;
      this.shell.classList.add("is-open");
      this.applyLayoutMode();
      this.loadSchemes();
      this.loadCommands();
      setTimeout(() => {
        this.updateResponsiveState();
        this.el.input.focus();
      }, 40);
    }

    close() {
      this.isOpen = false;
      this.shell.classList.remove("is-open");
      this.backdrop.classList.remove("is-open");
      document.body.classList.remove("ai-dock-active");
      this.closeContextMenu();
    }

    applyLayoutMode() {
      this.shell.classList.remove("mode-modal", "mode-dock", "mode-max");
      this.shell.classList.add(`mode-${this.mode}`);
      this.shell.style.setProperty("--ai-sidebar-width", `${this.sidebarWidth}px`);
      document.documentElement.style.setProperty("--ai-dock-width", `${this.dockWidth}px`);
      this.el.viewsStage.style.setProperty("--ai-split-ratio", `${this.splitRatio}%`);

      if (this.mode === "modal") {
        this.applyModalRect();
      } else {
        this.shell.style.left = "";
        this.shell.style.top = "";
        this.shell.style.width = "";
        this.shell.style.height = "";
      }

      this.backdrop.classList.toggle("is-open", this.isOpen && this.mode === "modal");
      document.body.classList.toggle("ai-dock-active", this.isOpen && this.mode === "dock");
      localStorage.setItem(MODE_KEY, this.mode);
      this.updateResponsiveState();
    }

    applyModalRect() {
      const vw = window.innerWidth;
      const vh = window.innerHeight;
      let w = Math.min(1040, vw - 28);
      let h = Math.min(760, vh - 36);
      let left = Math.round((vw - w) / 2);
      let top = Math.round((vh - h) / 2);

      if (this.modalRect && Number.isFinite(this.modalRect.width) && Number.isFinite(this.modalRect.height)) {
        w = Math.max(500, Math.min(vw - 12, this.modalRect.width));
        h = Math.max(400, Math.min(vh - 12, this.modalRect.height));
        left = Math.max(6, Math.min(vw - w - 6, Number(this.modalRect.left ?? left)));
        top = Math.max(6, Math.min(vh - h - 6, Number(this.modalRect.top ?? top)));
      }
      this.shell.style.width = `${Math.round(w)}px`;
      this.shell.style.height = `${Math.round(h)}px`;
      this.shell.style.left = `${Math.round(left)}px`;
      this.shell.style.top = `${Math.round(top)}px`;
    }

    persistModalRect() {
      if (this.mode !== "modal") return;
      const rect = this.shell.getBoundingClientRect();
      this.modalRect = {
        left: Math.round(rect.left),
        top: Math.round(rect.top),
        width: Math.round(rect.width),
        height: Math.round(rect.height),
      };
      writeJsonStorage(RECT_KEY, this.modalRect);
    }

    handleViewportResize() {
      if (this.isOpen && this.mode === "modal") {
        this.applyModalRect();
      }
      this.updateResponsiveState();
    }

    updateResponsiveState() {
      const width = this.shell.getBoundingClientRect().width || window.innerWidth;
      const isNarrow = width < 760;
      this.el.workspace.classList.toggle("is-narrow", isNarrow);
      if (isNarrow && this.view === "split") {
        this.setView("result", false);
      }
      this.el.historySidebar.classList.toggle("is-collapsed", !this.sidebarOpen);
      this.el.sidebarBackdrop.classList.toggle("is-open", isNarrow && this.sidebarOpen);
      requestAnimationFrame(() => this.syncSidebarIndicator());
    }

    toggleSidebar(force) {
      this.sidebarOpen = typeof force === "boolean" ? force : !this.sidebarOpen;
      localStorage.setItem(SIDEBAR_OPEN_KEY, this.sidebarOpen ? "1" : "0");
      this.updateResponsiveState();
    }

    setView(nextView, save = true) {
      if (!["log", "result", "split"].includes(nextView)) return;
      this.view = nextView;
      if (save) localStorage.setItem(VIEW_KEY, nextView);
      this.applyViewMode();
    }

    applyViewMode() {
      this.el.viewsStage.classList.remove("view-log", "view-result", "view-split");
      this.el.viewsStage.classList.add(`view-${this.view}`);
      this.shell.querySelectorAll("[data-view]").forEach((btn) => {
        btn.classList.toggle("is-active", btn.getAttribute("data-view") === this.view);
      });
      const showResultTools = this.view === "result" || this.view === "split" || this.resultFullscreen;
      this.el.resultToolbar.style.display = showResultTools ? "flex" : "none";
      if (this.view === "result" || this.view === "split") {
        this.el.resultDot.style.display = "none";
      }
    }

    toggleResultFullscreen(force) {
      this.resultFullscreen = typeof force === "boolean" ? force : !this.resultFullscreen;
      this.shell.classList.toggle("is-result-fullscreen", this.resultFullscreen);
      this.el.resultFsBtn.classList.toggle("is-active", this.resultFullscreen);
      this.el.resultFsBtn.textContent = this.resultFullscreen ? "⤡" : "⤢";
      if (this.resultFullscreen) {
        this.el.resultToolbar.style.display = "flex";
      } else {
        this.applyViewMode();
      }
    }

    /* =====================================================================
     * 动作分发
     * ===================================================================== */
    dispatchAction(action) {
      switch (action) {
        case "toggleSidebar":
          this.toggleSidebar();
          break;
        case "newSession":
          this.startNewSession();
          break;
        case "toggleSettings":
          this.el.settingsDrawer.classList.toggle("is-open");
          break;
        case "toggleDock":
          this.mode = this.mode === "dock" ? "modal" : "dock";
          this.applyLayoutMode();
          break;
        case "toggleMax":
          if (this.mode === "max") {
            this.mode = this.prevModeBeforeMax || "modal";
          } else {
            this.prevModeBeforeMax = this.mode;
            this.mode = "max";
          }
          this.applyLayoutMode();
          break;
        case "close":
          this.close();
          break;
        case "saveConfig":
          this.saveConfig();
          break;
        case "testConfig":
          this.testConfig();
          break;
        case "refreshHistory":
          this.loadCommands();
          break;
        case "clearHistory":
          this.confirmClearAllHistory();
          break;
        case "resetFilters":
          this.resetFilters();
          break;
        case "deleteFiltered":
          this.confirmDeleteFiltered();
          break;
        case "sendInput":
          this.handleSendOrQueue();
          break;
        case "enqueueInput":
          this.handleEnqueueFromInput();
          break;
        case "steerInput":
          this.handleSteerFromInput();
          break;
        case "stopStream":
          this.stopStreaming();
          break;
        case "toggleQueueCollapse":
          this.queueCollapsed = !this.queueCollapsed;
          this.el.queueTray.classList.toggle("is-collapsed", this.queueCollapsed);
          this.el.queueArrow.textContent = this.queueCollapsed ? "▸" : "▾";
          break;
        case "clearQueue":
          if (this.queue.length) {
            this.confirmDialog(tr("清空等候队列"), `${tr("确认清空当前")} ${this.queue.length} ${tr("条待发指令？")}`, tr("确认清空")).then((ok) => {
              if (ok) {
                this.queue = [];
                this.saveAndRenderQueue();
              }
            });
          }
          break;
        case "prevResult":
          this.navigateResult(-1);
          break;
        case "nextResult":
          this.navigateResult(1);
          break;
        case "copyResult": {
          const cmd = this.getSelectedCommand();
          if (cmd) this.copyText(cmd.reply || cmd.error_message || "", tr("结果已复制"));
          break;
        }
        case "downloadResult":
          this.downloadSelectedResult();
          break;
        case "printResult":
          this.printSelectedResult();
          break;
        case "toggleResultFs":
          this.toggleResultFullscreen();
          break;
        case "refillSelected": {
          const cmd = this.getSelectedCommand();
          if (cmd) {
            this.el.input.value = cmd.prompt || "";
            this.autoResizeTextarea();
            this.el.input.focus();
          }
          break;
        }
        case "deleteSelected":
          if (this.selectedCommandId) this.confirmDeleteCommand(this.selectedCommandId);
          break;
        default:
          break;
      }
    }

    startNewSession() {
      if (this.isStreaming) {
        this.showToast(tr("当前有指令正在执行，请先中止或等待完成"));
        return;
      }
      this.sessionId = "";
      localStorage.removeItem(this.userKey("sessionId"));
      this.renderEmptyMessages();
      this.setView("log");
      this.el.input.focus();
      this.showToast(tr("已新建独立对话"));
    }

    /* =====================================================================
     * 历史指令筛选、渲染、右键菜单与删除（含运行中保护）
     * ===================================================================== */
    getFilteredCommands() {
      const kw = this.filterKeyword.toLowerCase();
      const now = Date.now();
      const todayStart = new Date();
      todayStart.setHours(0, 0, 0, 0);
      const todayMs = todayStart.getTime();

      return this.commands.filter((cmd) => {
        if (this.filterStatus !== "all" && cmd.status !== this.filterStatus) return false;
        if (this.filterTime !== "all") {
          const ts = parseTimestampMs(cmd.created_at || cmd.updated_at);
          if (this.filterTime === "today" && ts < todayMs) return false;
          if (this.filterTime === "24h" && now - ts > 86400000) return false;
          if (this.filterTime === "7d" && now - ts > 7 * 86400000) return false;
          if (this.filterTime === "30d" && now - ts > 30 * 86400000) return false;
        }
        if (kw) {
          const steerText = (cmd.steers || []).map((s) => s.text || "").join(" ");
          const hay = `${cmd.prompt || ""} ${steerText} ${cmd.scheme || ""} ${cmd.model || ""} ${cmd.reply || ""}`.toLowerCase();
          if (!hay.includes(kw)) return false;
        }
        return true;
      });
    }

    resetFilters() {
      this.filterKeyword = "";
      this.filterTime = "all";
      this.filterStatus = "all";
      this.el.historySearch.value = "";
      this.el.historySearchClear.classList.remove("is-visible");
      this.el.filterTime.value = "all";
      this.el.filterStatus.value = "all";
      this.renderHistoryList();
    }

    renderHistoryList() {
      const list = this.el.historyList;
      const filtered = this.getFilteredCommands();
      const isFiltered = Boolean(this.filterKeyword || this.filterTime !== "all" || this.filterStatus !== "all");
      this.el.historyCount.textContent = String(this.commands.length);
      this.el.filterMeta.classList.toggle("is-visible", isFiltered);
      if (isFiltered) {
        this.el.filterSummary.textContent = `${filtered.length} / ${this.commands.length}`;
      }

      // 保留滑动指示器
      const indicator = this.el.sidebarIndicator;
      list.innerHTML = "";
      list.appendChild(indicator);

      if (!filtered.length) {
        const empty = document.createElement("div");
        empty.className = "ai-history-empty";
        empty.textContent = isFiltered ? tr("无匹配历史指令") : tr("暂无历史指令");
        list.appendChild(empty);
        indicator.style.opacity = "0";
        return;
      }

      const frag = document.createDocumentFragment();
      for (const cmd of filtered) {
        const card = document.createElement("div");
        card.className = `ai-history-card${cmd.id === this.selectedCommandId ? " is-active" : ""}`;
        card.setAttribute("data-cmd-id", cmd.id);

        const steersHtml =
          Array.isArray(cmd.steers) && cmd.steers.length
            ? `<div class="ai-history-steers">${cmd.steers
                .map((s) => `<div class="ai-history-steer-item" title="${escapeHtml(s.text)}">↳ ${escapeHtml(s.text)}</div>`)
                .join("")}</div>`
            : "";

        const schemeTag = cmd.scheme ? `<span class="ai-mini-tag" title="${escapeHtml(cmd.scheme)}">${escapeHtml(cmd.scheme)}</span>` : "";
        const durTag = cmd.duration_ms ? `<span>${escapeHtml(formatDuration(cmd.duration_ms))}</span>` : "";
        const delBtnHtml =
          cmd.status === "working"
            ? ""
            : `<button type="button" class="ai-history-del-btn" data-cmd-del="${escapeHtml(cmd.id)}" title="${escapeHtml(tr("删除"))}">×</button>`;

        card.innerHTML = `
          <div class="ai-history-card-top">
            <span class="ai-cmd-dot st-${escapeHtml(cmd.status || "done")}" title="${escapeHtml(tr(STATUS_LABELS[cmd.status] || cmd.status))}"></span>
            <div class="ai-history-prompt">${escapeHtml(cmd.prompt || "—")}</div>
          </div>
          ${steersHtml}
          <div class="ai-history-meta">
            <span>${escapeHtml(formatShortTime(cmd.created_at))}</span>
            ${schemeTag}
            ${durTag}
          </div>
          ${delBtnHtml}
        `;
        frag.appendChild(card);
      }
      list.appendChild(frag);
      requestAnimationFrame(() => this.syncSidebarIndicator());
    }

    syncSidebarIndicator() {
      const indicator = this.el.sidebarIndicator;
      const active = this.el.historyList.querySelector(".ai-history-card.is-active");
      if (!active) {
        indicator.style.opacity = "0";
        return;
      }
      indicator.style.opacity = "1";
      indicator.style.height = `${Math.max(18, active.offsetHeight - 10)}px`;
      indicator.style.transform = `translate3d(0, ${active.offsetTop + 5}px, 0)`;
    }

    selectCommand(cmdId, { openResultIfLog = false } = {}) {
      this.selectedCommandId = cmdId;
      this.htmlPreviewMode = "render";
      this.renderHistoryList();
      this.renderResultPane();
      if (openResultIfLog && this.view === "log") {
        this.setView("result");
      }
    }

    getSelectedCommand() {
      return this.commands.find((c) => c.id === this.selectedCommandId) || null;
    }

    navigateResult(delta) {
      const filtered = this.getFilteredCommands();
      if (!filtered.length) return;
      const idx = filtered.findIndex((c) => c.id === this.selectedCommandId);
      const nextIdx = idx === -1 ? 0 : Math.max(0, Math.min(filtered.length - 1, idx + delta));
      this.selectCommand(filtered[nextIdx].id);
    }

    openContextMenu(x, y, cmdId) {
      this.ctxTargetId = cmdId;
      const menu = this.ctxMenu;
      menu.classList.add("is-open");
      const mw = menu.offsetWidth || 180;
      const mh = menu.offsetHeight || 200;
      menu.style.left = `${Math.min(window.innerWidth - mw - 8, Math.max(8, x))}px`;
      menu.style.top = `${Math.min(window.innerHeight - mh - 8, Math.max(8, y))}px`;
    }

    closeContextMenu() {
      this.ctxMenu.classList.remove("is-open");
      this.ctxTargetId = "";
    }

    handleContextAction(act, cmdId) {
      const cmd = this.commands.find((c) => c.id === cmdId);
      if (act === "openResult" && cmd) {
        this.selectCommand(cmd.id);
        if (this.view === "log") this.setView("result");
      } else if (act === "refill" && cmd) {
        this.el.input.value = cmd.prompt || "";
        this.autoResizeTextarea();
        this.el.input.focus();
      } else if (act === "enqueue" && cmd) {
        this.enqueueCommand(cmd.prompt || "");
      } else if (act === "deleteOne" && cmd) {
        this.confirmDeleteCommand(cmd.id);
      } else if (act === "deleteFiltered") {
        this.confirmDeleteFiltered();
      } else if (act === "clearAll") {
        this.confirmClearAllHistory();
      }
    }

    async confirmDeleteCommand(cmdId) {
      const cmd = this.commands.find((c) => c.id === cmdId);
      if (!cmd) return;
      if (cmd.status === "working" || cmd.id === this.activeCommandId) {
        this.showToast(tr("该指令正在执行中，请先中止后再删除"));
        return;
      }
      const preview = (cmd.prompt || "").slice(0, 48);
      const ok = await this.confirmDialog(
        tr("删除历史指令"),
        `${tr("确认永久删除该条历史指令及结果？")}\n「${preview}」`,
        tr("确认删除"),
      );
      if (!ok) return;
      try {
        await apiJson(`/api/ai/commands/${encodeURIComponent(cmdId)}`, { method: "DELETE" });
        this.commands = this.commands.filter((c) => c.id !== cmdId);
        if (this.selectedCommandId === cmdId) {
          this.selectedCommandId = this.commands[0]?.id || "";
        }
        this.renderHistoryList();
        this.renderResultPane();
        this.showToast(tr("已删除历史指令"));
      } catch (err) {
        this.showToast(err.message || tr("删除失败"));
      }
    }

    async confirmDeleteFiltered() {
      const filtered = this.getFilteredCommands();
      const deletable = filtered.filter((c) => c.status !== "working" && c.id !== this.activeCommandId);
      if (!deletable.length) {
        this.showToast(tr("当前筛选结果中没有可删除的指令"));
        return;
      }
      const ok = await this.confirmDialog(
        tr("批量删除筛选指令"),
        `${tr("确认删除当前筛选出的")} ${deletable.length} ${tr("条历史指令？（执行中的任务将被自动保留）")}`,
        tr("批量删除"),
      );
      if (!ok) return;
      try {
        const res = await apiJson("/api/ai/commands/delete-batch", {
          method: "POST",
          body: JSON.stringify({ ids: deletable.map((c) => c.id) }),
        });
        await this.loadCommands();
        this.showToast(`${tr("已删除")} ${res.deleted || 0} ${tr("条历史指令")}`);
      } catch (err) {
        this.showToast(err.message || tr("批量删除失败"));
      }
    }

    async confirmClearAllHistory() {
      if (!this.commands.length) return;
      const ok = await this.confirmDialog(
        tr("清空全部历史指令"),
        `${tr("确认清空当前账号下的全部")} ${this.commands.length} ${tr("条历史指令？此操作不可恢复（运行中任务自动保留）。")}`,
        tr("确认清空"),
      );
      if (!ok) return;
      try {
        const res = await apiJson("/api/ai/commands/delete-batch", {
          method: "POST",
          body: JSON.stringify({ clear_all: true }),
        });
        await this.loadCommands();
        this.showToast(`${tr("已清空")} ${res.deleted || 0} ${tr("条历史指令")}`);
      } catch (err) {
        this.showToast(err.message || tr("清空失败"));
      }
    }

    /* =====================================================================
     * 独立「结果」页渲染（Markdown / HTML 主题同步预览 / 工具明细 / 跳转）
     * ===================================================================== */
    renderResultPane() {
      const cmd = this.getSelectedCommand();
      const metaBar = this.el.resultMetaBar;
      const body = this.el.resultBody;
      if (!cmd) {
        metaBar.style.display = "none";
        body.innerHTML = `<div class="ai-result-empty"><span>${escapeHtml(tr("在左侧选择历史指令或发送新指令后，在此单独查看完整结果"))}</span></div>`;
        return;
      }

      metaBar.style.display = "flex";
      this.el.resultPrompt.textContent = cmd.prompt || "—";
      const subParts = [
        tr(STATUS_LABELS[cmd.status] || cmd.status || "done"),
        cmd.model || "",
        cmd.scheme || "",
        formatShortTime(cmd.created_at),
        formatDuration(cmd.duration_ms),
      ].filter(Boolean);
      this.el.resultSub.innerHTML = subParts.map((p) => `<span class="ai-mini-tag">${escapeHtml(p)}</span>`).join("");

      const sections = [];

      // 插入子指令汇总
      if (Array.isArray(cmd.steers) && cmd.steers.length) {
        sections.push(
          `<div class="ai-result-steers-box">${cmd.steers
            .map((s) => `<div class="ai-result-steer-line">↳ ${escapeHtml(s.text)}</div>`)
            .join("")}</div>`,
        );
      }

      // 深度思考折叠
      if (cmd.reasoning) {
        sections.push(
          `<details class="ai-reasoning"><summary>${escapeHtml(tr("推理过程"))}</summary><div class="ai-reasoning-body">${escapeHtml(cmd.reasoning)}</div></details>`,
        );
      }

      // 工具调用轨迹汇总
      if (Array.isArray(cmd.tools) && cmd.tools.length) {
        const cards = cmd.tools.map((t) => this.buildToolCardHtml(t)).join("");
        sections.push(`<div class="ai-tools-stack">${cards}</div>`);
      }

      // 内嵌 HTML 报告检测（支持沙盒实时主题同步预览）
      const htmlBlock = extractHtmlReportBlock(cmd.reply || "");
      if (htmlBlock) {
        if (this.htmlPreviewMode === "render") {
          const themedDoc = injectThemeIntoHtmlPreview(htmlBlock);
          sections.push(
            `<div class="ai-html-preview-wrap"><div class="ai-html-preview-bar"><span>${escapeHtml(tr("HTML 视图预览（主题同步）"))}</span><button type="button" class="ai-code-copy-btn" data-html-preview-toggle="1">${escapeHtml(tr("查看源码"))}</button></div><iframe class="ai-html-preview-frame" data-role="htmlPreviewFrame" sandbox="allow-scripts" srcdoc="${escapeHtml(themedDoc)}"></iframe></div>`,
          );
        } else {
          sections.push(
            `<div class="ai-html-preview-bar" style="border:1px solid var(--border-color);border-radius:6px;margin-bottom:8px;"><span>${escapeHtml(tr("HTML 源码模式"))}</span><button type="button" class="ai-code-copy-btn" data-html-preview-toggle="1">${escapeHtml(tr("切回预览"))}</button></div>`,
          );
        }
      }

      // 正文 Markdown 或错误提示
      if (cmd.error_message && !cmd.reply) {
        sections.push(`<div class="ai-error-banner">${escapeHtml(cmd.error_message)}</div>`);
      } else if (cmd.reply) {
        sections.push(`<div class="ai-md">${renderSafeMarkdown(cmd.reply)}</div>`);
      } else if (cmd.status === "working") {
        sections.push(`<div class="ai-result-empty"><span>${escapeHtml(tr("正在生成结果..."))}</span></div>`);
      } else {
        sections.push(`<div class="ai-result-empty"><span>—</span></div>`);
      }

      // 页面直达链接
      if (Array.isArray(cmd.links) && cmd.links.length) {
        sections.push(
          `<div class="ai-links-row">${cmd.links
            .map((lk) => `<a class="ai-action-link" href="${escapeHtml(lk.href)}">${escapeHtml(lk.label)} ↗</a>`)
            .join("")}</div>`,
        );
      }

      body.innerHTML = sections.join("");
    }

    syncIframeTheme() {
      const frame = this.shell.querySelector("[data-role='htmlPreviewFrame']");
      if (!frame || !frame.contentWindow) return;
      const { decls, colorScheme } = collectHostThemeCss();
      try {
        frame.contentWindow.postMessage({ type: "pp-theme-sync", decls, colorScheme }, "*");
      } catch {
        /* ignore */
      }
    }

    downloadSelectedResult() {
      const cmd = this.getSelectedCommand();
      if (!cmd) return;
      const content = `# ${cmd.prompt || "AI Report"}\n\n- Time: ${cmd.created_at || ""}\n- Model: ${cmd.model || ""}\n- Scheme: ${cmd.scheme || ""}\n\n${cmd.reply || cmd.error_message || ""}`;
      const blob = new Blob([content], { type: "text/markdown;charset=utf-8" });
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = `ai-result-${(cmd.id || "report").slice(-8)}.md`;
      document.body.appendChild(a);
      a.click();
      a.remove();
      URL.revokeObjectURL(url);
    }

    printSelectedResult() {
      const cmd = this.getSelectedCommand();
      if (!cmd) return;
      const win = window.open("", "_blank", "width=960,height=720");
      if (!win) {
        this.showToast(tr("请允许浏览器弹出打印窗口"));
        return;
      }
      const mdHtml = renderSafeMarkdown(cmd.reply || cmd.error_message || "");
      win.document.write(`<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><title>${escapeHtml(cmd.prompt || "AI 结果")}</title><style>body{font-family:system-ui,-apple-system,sans-serif;color:#111827;padding:24px;max-width:860px;margin:0 auto;line-height:1.6;}h1,h2,h3{color:#0f172a;}table{border-collapse:collapse;width:100%;margin:10px 0;}th,td{border:1px solid #cbd5e1;padding:6px 8px;text-align:left;vertical-align:middle;}th{background:#f1f5f9;}pre{background:#f8fafc;border:1px solid #e2e8f0;padding:10px;border-radius:6px;overflow-x:auto;}.meta{font-size:12px;color:#475569;margin-bottom:14px;border-bottom:1px solid #e2e8f0;padding-bottom:8px;}</style></head><body><h1>${escapeHtml(cmd.prompt || "AI 报告")}</h1><div class="meta">${escapeHtml(cmd.created_at || "")} · ${escapeHtml(cmd.model || "")} · ${escapeHtml(cmd.scheme || "")}</div>${mdHtml}</body></html>`);
      win.document.close();
      win.focus();
      setTimeout(() => win.print(), 180);
    }

    /* =====================================================================
     * 快捷只读诊断与日志流消息区
     * ===================================================================== */
    renderQuickStrip() {
      this.el.quickStrip.innerHTML = QUICK_DIAG_ITEMS.map(
        (item) => `<button type="button" class="ai-quick-chip" data-quick="${escapeHtml(item.id)}">${escapeHtml(tr(item.label))}</button>`,
      ).join("");
      this.el.quickStrip.querySelectorAll("[data-quick]").forEach((btn) => {
        btn.addEventListener("click", () => {
          const item = QUICK_DIAG_ITEMS.find((q) => q.id === btn.getAttribute("data-quick"));
          if (item) this.runQuickDiagnostic(item);
        });
      });
    }

    renderEmptyMessages() {
      const box = this.el.messages;
      box.innerHTML = `
        <div class="ai-empty-hero">
          <div class="ai-empty-title" data-ai-t="输入指令开始规划与诊断">${escapeHtml(tr("输入指令开始规划与诊断"))}</div>
          <div class="ai-prompt-grid">
            ${SAMPLE_PROMPTS.map((p) => `<button type="button" class="ai-prompt-pill" data-sample="${escapeHtml(p)}">${escapeHtml(tr(p))}</button>`).join("")}
          </div>
        </div>
      `;
      box.querySelectorAll("[data-sample]").forEach((btn) => {
        btn.addEventListener("click", () => {
          this.el.input.value = btn.getAttribute("data-sample") || "";
          this.autoResizeTextarea();
          this.el.input.focus();
        });
      });
    }

    clearEmptyHero() {
      const hero = this.el.messages.querySelector(".ai-empty-hero");
      if (hero) hero.remove();
    }

    scrollMessagesBottom() {
      this.el.messages.scrollTop = this.el.messages.scrollHeight;
    }

    appendUserBubble(text, isSteer = false) {
      this.clearEmptyHero();
      const wrap = document.createElement("div");
      wrap.className = `ai-msg ${isSteer ? "ai-msg-steer" : "ai-msg-user"}`;
      wrap.innerHTML = `<div class="ai-bubble">${escapeHtml(isSteer ? `↳ ${tr("已插入")}：${text}` : text)}</div>`;
      this.el.messages.appendChild(wrap);
      this.scrollMessagesBottom();
    }

    createAssistantTurn(commandId) {
      this.clearEmptyHero();
      const wrap = document.createElement("div");
      wrap.className = "ai-msg ai-msg-assistant";
      wrap.innerHTML = `
        <div class="ai-msg-meta-row">
          <span class="ai-step-chip" data-part="step">${escapeHtml(tr("已达服务器"))}</span>
          <button type="button" class="ai-link-btn" data-open-cmd="${escapeHtml(commandId || "")}">${escapeHtml(tr("在结果页查看"))} →</button>
        </div>
        <div class="ai-bubble">
          <details class="ai-reasoning" data-part="reasoningWrap" style="display:none;"><summary>${escapeHtml(tr("推理过程"))}</summary><div class="ai-reasoning-body" data-part="reasoningBody"></div></details>
          <div class="ai-tools-stack" data-part="tools"></div>
          <div class="ai-md" data-part="content"></div>
          <div data-part="approval"></div>
          <div class="ai-links-row" data-part="links" style="display:none;"></div>
        </div>
      `;
      const openBtn = wrap.querySelector("[data-open-cmd]");
      openBtn.addEventListener("click", () => {
        const cid = openBtn.getAttribute("data-open-cmd");
        if (cid) this.selectCommand(cid, { openResultIfLog: true });
      });
      this.el.messages.appendChild(wrap);
      this.scrollMessagesBottom();
      return {
        wrap,
        openBtn,
        stepEl: wrap.querySelector("[data-part='step']"),
        reasoningWrap: wrap.querySelector("[data-part='reasoningWrap']"),
        reasoningBody: wrap.querySelector("[data-part='reasoningBody']"),
        toolsEl: wrap.querySelector("[data-part='tools']"),
        contentEl: wrap.querySelector("[data-part='content']"),
        approvalEl: wrap.querySelector("[data-part='approval']"),
        linksEl: wrap.querySelector("[data-part='links']"),
        rawText: "",
        rawReasoning: "",
        toolEls: new Map(),
      };
    }

    buildToolCardHtml(tool) {
      const stateCls = tool.ok ? "is-ok" : "is-err";
      const icon = tool.ok ? "✓" : "✕";
      const risk = tool.risk_level || "read_only";
      const detail = JSON.stringify({ arguments: tool.arguments || {}, data: tool.data || {} }, null, 2);
      return `
        <details class="ai-tool-card">
          <summary>
            <span class="ai-tool-state ${stateCls}">${icon}</span>
            <span class="ai-risk-badge ai-risk-${escapeHtml(risk)}">${escapeHtml(tr(RISK_LABELS[risk] || risk))}</span>
            <strong>${escapeHtml(tool.title || tool.name)}</strong>
            <span class="ai-tool-summary">${escapeHtml(tool.summary || "")}</span>
            <span class="ai-tool-ms">${escapeHtml(formatDuration(tool.duration_ms))}</span>
          </summary>
          <div class="ai-tool-detail">${escapeHtml(detail)}</div>
        </details>
      `;
    }

    async runQuickDiagnostic(item) {
      const ctx = detectPageContext(this.selectedScheme);
      const args = {};
      if (item.needScheme) {
        if (!ctx.scheme) {
          this.showToast(tr("请先在顶栏选择一个方案"));
          return;
        }
        args.scheme = ctx.scheme;
      }
      const promptLabel = `[${tr("快捷诊断")}] ${tr(item.label)}${ctx.scheme && item.needScheme ? ` (${ctx.scheme})` : ""}`;
      this.appendUserBubble(promptLabel);
      const turn = this.createAssistantTurn("");
      turn.stepEl.textContent = tr("执行本地只读诊断...");
      try {
        const res = await apiJson("/api/ai/quick-tool", {
          method: "POST",
          body: JSON.stringify({ name: item.tool, arguments: args, page_context: ctx, prompt: promptLabel }),
        });
        const cmd = res.command;
        if (cmd) {
          this.upsertLocalCommand(cmd);
          this.selectedCommandId = cmd.id;
          turn.openBtn.setAttribute("data-open-cmd", cmd.id);
          turn.stepEl.textContent = `✓ ${formatDuration(cmd.duration_ms)}`;
          turn.toolsEl.innerHTML = (cmd.tools || []).map((t) => this.buildToolCardHtml(t)).join("");
          turn.contentEl.innerHTML = renderSafeMarkdown(cmd.reply || "");
          if (cmd.links && cmd.links.length) {
            turn.linksEl.style.display = "flex";
            turn.linksEl.innerHTML = cmd.links
              .map((lk) => `<a class="ai-action-link" href="${escapeHtml(lk.href)}">${escapeHtml(lk.label)} ↗</a>`)
              .join("");
          }
          this.renderHistoryList();
          this.renderResultPane();
          if (this.view === "log") {
            this.el.resultDot.style.display = "inline-block";
          }
          this.scrollMessagesBottom();
        }
      } catch (err) {
        turn.stepEl.textContent = tr("失败");
        turn.contentEl.innerHTML = `<div class="ai-error-banner">${escapeHtml(err.message || tr("诊断失败"))}</div>`;
      }
    }

    /* =====================================================================
     * 发送、排队、实时插入（Steer）与自动顺次派发
     * ===================================================================== */
    handleSendOrQueue() {
      const text = this.el.input.value.trim();
      if (!text) return;
      this.el.input.value = "";
      this.autoResizeTextarea();
      this.historyCursor = -1;
      if (this.isStreaming) {
        this.enqueueCommand(text);
        this.showToast(tr("已加入等候队列"));
      } else {
        this.executePrompt(text);
      }
    }

    handleEnqueueFromInput() {
      const text = this.el.input.value.trim();
      if (!text) {
        this.el.input.focus();
        return;
      }
      this.el.input.value = "";
      this.autoResizeTextarea();
      this.enqueueCommand(text);
      if (!this.isStreaming) {
        this.showToast(tr("已加入等候队列，点击「插入当前」或等待自动派发"));
      } else {
        this.showToast(tr("已加入等候队列"));
      }
    }

    enqueueCommand(text) {
      const clean = String(text || "").trim();
      if (!clean) return;
      this.queue.push({
        id: `q_${Date.now()}_${Math.random().toString(16).slice(2, 6)}`,
        text: clean,
        model: this.selectedModel,
        scheme: this.selectedScheme,
      });
      this.saveAndRenderQueue();
    }

    saveAndRenderQueue() {
      writeJsonStorage(this.userKey("queue"), this.queue);
      const tray = this.el.queueTray;
      tray.classList.toggle("has-items", this.queue.length > 0);
      this.el.queueCount.textContent = String(this.queue.length);
      this.el.queueList.innerHTML = this.queue
        .map(
          (item, idx) => `
          <div class="ai-queue-item" draggable="true" data-q-idx="${idx}">
            <span class="ai-queue-idx">${idx + 1}</span>
            <span class="ai-queue-text" title="${escapeHtml(item.text)}">${escapeHtml(item.text)}</span>
            <div class="ai-queue-actions">
              <button type="button" class="ai-q-btn is-steer" data-q-act="steer" data-q-idx="${idx}" title="${escapeHtml(this.isStreaming ? tr("实时插入当前执行中的指令") : tr("立即发送执行"))}">${escapeHtml(this.isStreaming ? tr("插入当前") : tr("立即发"))}</button>
              <button type="button" class="ai-q-btn" data-q-act="up" data-q-idx="${idx}" ${idx === 0 ? "disabled" : ""} title="${escapeHtml(tr("上移"))}">↑</button>
              <button type="button" class="ai-q-btn" data-q-act="down" data-q-idx="${idx}" ${idx === this.queue.length - 1 ? "disabled" : ""} title="${escapeHtml(tr("下移"))}">↓</button>
              <button type="button" class="ai-q-btn" data-q-act="recall" data-q-idx="${idx}" title="${escapeHtml(tr("撤回到输入框编辑"))}">✎</button>
              <button type="button" class="ai-q-btn is-danger" data-q-act="delete" data-q-idx="${idx}" title="${escapeHtml(tr("删除"))}">×</button>
            </div>
          </div>
        `,
        )
        .join("");
    }

    async handleSteerFromInput() {
      const text = this.el.input.value.trim();
      if (!text) return;
      this.el.input.value = "";
      this.autoResizeTextarea();
      await this.steerTextIntoActive(text);
    }

    async steerQueueItem(idx) {
      if (idx < 0 || idx >= this.queue.length) return;
      const [item] = this.queue.splice(idx, 1);
      this.saveAndRenderQueue();
      if (!this.isStreaming || !this.activeCommandId) {
        this.executePrompt(item.text, { model: item.model, scheme: item.scheme });
        return;
      }
      await this.steerTextIntoActive(item.text, { model: item.model, scheme: item.scheme });
    }

    async steerTextIntoActive(text, fallbackOpts = {}) {
      if (!this.isStreaming || !this.activeCommandId) {
        this.executePrompt(text, fallbackOpts);
        return;
      }
      try {
        const res = await apiJson("/api/ai/steer", {
          method: "POST",
          body: JSON.stringify({ command_id: this.activeCommandId, text }),
        });
        if (res.injected) {
          this.appendUserBubble(text, true);
          // 同步更新本地历史卡片显示 ↳ 子指令
          const cmd = this.commands.find((c) => c.id === this.activeCommandId);
          if (cmd && res.steer) {
            cmd.steers = Array.isArray(cmd.steers) ? [...cmd.steers, res.steer] : [res.steer];
            this.renderHistoryList();
            if (this.selectedCommandId === cmd.id) this.renderResultPane();
          }
          this.showToast(tr("已插入当前任务，将在下一检查点生效"));
        } else {
          // 原任务恰巧刚结束 → 自动作为新指令立即派发
          this.executePrompt(text, fallbackOpts);
        }
      } catch (err) {
        this.showToast(err.message || tr("插入指令失败"));
      }
    }

    drainQueueIfIdle() {
      if (this.isStreaming || !this.queue.length) return;
      const next = this.queue.shift();
      this.saveAndRenderQueue();
      if (next && next.text) {
        this.executePrompt(next.text, { model: next.model, scheme: next.scheme });
      }
    }

    stopStreaming() {
      if (this.abortController) {
        this.abortController.abort();
        this.abortController = null;
      }
    }

    upsertLocalCommand(cmd) {
      if (!cmd || !cmd.id) return;
      const idx = this.commands.findIndex((c) => c.id === cmd.id);
      if (idx === -1) this.commands.unshift(cmd);
      else this.commands[idx] = { ...this.commands[idx], ...cmd };
    }

    async executePrompt(text, opts = {}) {
      const ctx = detectPageContext(opts.scheme || this.selectedScheme);
      const model = opts.model || this.selectedModel;
      this.isStreaming = true;
      this.activeCommandId = "";
      this.abortController = new AbortController();
      this.updateStatusBadge();
      this.saveAndRenderQueue();

      this.appendUserBubble(text);
      const turn = this.createAssistantTurn("");
      this.liveAssistantTurn = turn;

      let aborted = false;
      try {
        await streamSsePost(
          "/api/ai/chat/stream",
          {
            message: text,
            session_id: this.sessionId,
            page_context: ctx,
            model,
          },
          {
            signal: this.abortController.signal,
            onEvent: (type, data) => this.handleStreamEvent(type, data, turn),
          },
        );
      } catch (err) {
        if (err && err.name === "AbortError") {
          aborted = true;
          turn.stepEl.textContent = tr("已中止");
          if (this.activeCommandId) {
            const c = this.commands.find((x) => x.id === this.activeCommandId);
            if (c) c.status = "cancelled";
          }
        } else {
          turn.stepEl.textContent = tr("错误");
          turn.contentEl.innerHTML += `<div class="ai-error-banner">${escapeHtml(err.message || tr("请求失败"))}</div>`;
        }
      } finally {
        this.isStreaming = false;
        this.activeCommandId = "";
        this.abortController = null;
        this.updateStatusBadge();
        this.saveAndRenderQueue();
        await this.loadCommands();
        if (!aborted) {
          this.drainQueueIfIdle();
        }
      }
    }

    handleStreamEvent(type, data, turn) {
      if (type === "session") {
        if (data.session_id) {
          this.sessionId = data.session_id;
          localStorage.setItem(this.userKey("sessionId"), this.sessionId);
        }
        if (data.command_id) {
          this.activeCommandId = data.command_id;
          turn.openBtn.setAttribute("data-open-cmd", data.command_id);
        }
        return;
      }
      if (type === "command_created" && data.command) {
        this.activeCommandId = data.command.id;
        this.upsertLocalCommand(data.command);
        this.selectedCommandId = data.command.id;
        turn.openBtn.setAttribute("data-open-cmd", data.command.id);
        this.renderHistoryList();
        this.renderResultPane();
        return;
      }
      if (type === "step") {
        turn.stepEl.textContent = `${tr("步骤")} ${data.step}/${data.max_steps}`;
        return;
      }
      if (type === "steer_applied" && data.steer) {
        turn.stepEl.textContent = `↳ ${tr("已吸收插入指令")}`;
        const cmd = this.commands.find((c) => c.id === (data.command_id || this.activeCommandId));
        if (cmd) {
          const list = Array.isArray(cmd.steers) ? [...cmd.steers] : [];
          const idx = list.findIndex((s) => s.id === data.steer.id);
          if (idx >= 0) list[idx] = data.steer;
          else list.push(data.steer);
          cmd.steers = list;
          this.renderHistoryList();
        }
        return;
      }
      if (type === "reasoning_delta") {
        turn.rawReasoning += String(data.delta || "");
        turn.reasoningWrap.style.display = "block";
        turn.reasoningBody.textContent = turn.rawReasoning;
        this.scrollMessagesBottom();
        return;
      }
      if (type === "text_delta") {
        turn.rawText += String(data.delta || "");
        turn.contentEl.innerHTML = renderSafeMarkdown(turn.rawText);
        if (this.activeCommandId) {
          const c = this.commands.find((x) => x.id === this.activeCommandId);
          if (c) {
            c.reply = turn.rawText;
            if (this.selectedCommandId === c.id && (this.view === "result" || this.view === "split")) {
              this.renderResultPane();
            }
          }
        }
        this.scrollMessagesBottom();
        return;
      }
      if (type === "tool_start") {
        const card = document.createElement("details");
        card.className = "ai-tool-card";
        const risk = data.risk_level || "read_only";
        card.innerHTML = `
          <summary>
            <span class="ai-tool-state is-run">…</span>
            <span class="ai-risk-badge ai-risk-${escapeHtml(risk)}">${escapeHtml(tr(RISK_LABELS[risk] || risk))}</span>
            <strong>${escapeHtml(data.title || data.name)}</strong>
            <span class="ai-tool-summary">${escapeHtml(tr("执行中..."))}</span>
            <span class="ai-tool-ms"></span>
          </summary>
          <div class="ai-tool-detail">${escapeHtml(JSON.stringify(data.arguments || {}, null, 2))}</div>
        `;
        turn.toolsEl.appendChild(card);
        turn.toolEls.set(data.call_id, card);
        this.scrollMessagesBottom();
        return;
      }
      if (type === "tool_result") {
        let card = turn.toolEls.get(data.call_id);
        if (!card) {
          card = document.createElement("details");
          card.className = "ai-tool-card";
          turn.toolsEl.appendChild(card);
        }
        const risk = data.risk_level || "read_only";
        card.innerHTML = `
          <summary>
            <span class="ai-tool-state ${data.ok ? "is-ok" : "is-err"}">${data.ok ? "✓" : "✕"}</span>
            <span class="ai-risk-badge ai-risk-${escapeHtml(risk)}">${escapeHtml(tr(RISK_LABELS[risk] || risk))}</span>
            <strong>${escapeHtml(data.title || data.name)}</strong>
            <span class="ai-tool-summary">${escapeHtml(data.summary || "")}</span>
            <span class="ai-tool-ms">${escapeHtml(formatDuration(data.duration_ms))}</span>
          </summary>
          <div class="ai-tool-detail">${escapeHtml(JSON.stringify(data.data || {}, null, 2))}</div>
        `;
        if (Array.isArray(data.links) && data.links.length) {
          turn.linksEl.style.display = "flex";
          for (const lk of data.links) {
            if (!turn.linksEl.querySelector(`a[href="${CSS.escape(lk.href)}"]`)) {
              const a = document.createElement("a");
              a.className = "ai-action-link";
              a.href = lk.href;
              a.textContent = `${lk.label} ↗`;
              turn.linksEl.appendChild(a);
            }
          }
        }
        this.scrollMessagesBottom();
        return;
      }
      if (type === "approval_required") {
        if (data.command) {
          this.upsertLocalCommand(data.command);
          this.renderHistoryList();
        }
        turn.stepEl.textContent = tr("等待人工审批");
        this.renderApprovalCard(turn.approvalEl, data);
        this.scrollMessagesBottom();
        return;
      }
      if (type === "error") {
        turn.stepEl.textContent = tr("失败");
        turn.contentEl.innerHTML += `<div class="ai-error-banner">${escapeHtml(data.message || tr("执行失败"))}</div>`;
        if (data.command) {
          this.upsertLocalCommand(data.command);
          this.renderHistoryList();
          this.renderResultPane();
        }
        this.scrollMessagesBottom();
        return;
      }
      if (type === "done") {
        turn.stepEl.textContent = `✓ ${tr("完成")}`;
        if (data.command) {
          this.upsertLocalCommand(data.command);
          this.selectedCommandId = data.command.id;
          this.renderHistoryList();
          this.renderResultPane();
          if (this.view === "log") {
            this.el.resultDot.style.display = "inline-block";
          }
        }
      }
    }

    renderApprovalCard(container, payload) {
      const calls = Array.isArray(payload.calls) ? payload.calls : [];
      const hasDestructive = calls.some((c) => c.risk_level === "destructive");
      const card = document.createElement("div");
      card.className = `ai-approval-card${hasDestructive ? " is-destructive" : ""}`;
      card.innerHTML = `
        <div class="ai-approval-title">${escapeHtml(tr("待人工确认操作"))}（${calls.length}）</div>
        ${calls
          .map(
            (c) => `
          <div class="ai-approval-call">
            <div><span class="ai-risk-badge ai-risk-${escapeHtml(c.risk_level || "write")}">${escapeHtml(tr(RISK_LABELS[c.risk_level] || c.risk_level))}</span> <strong>${escapeHtml(c.title || c.name)}</strong></div>
            <pre>${escapeHtml(JSON.stringify(c.arguments || {}, null, 2))}</pre>
          </div>`,
          )
          .join("")}
        <div class="ai-approval-actions">
          <button type="button" class="ai-btn ai-btn-ghost" data-apr="reject">${escapeHtml(tr("拒绝"))}</button>
          <button type="button" class="ai-btn ${hasDestructive ? "ai-btn-danger" : "ai-btn-primary"}" data-apr="approve">${escapeHtml(tr("批准并执行"))}</button>
        </div>
      `;
      container.innerHTML = "";
      container.appendChild(card);

      card.querySelectorAll("[data-apr]").forEach((btn) => {
        btn.addEventListener("click", () => {
          const approve = btn.getAttribute("data-apr") === "approve";
          card.querySelectorAll("button").forEach((b) => (b.disabled = true));
          this.resolveApproval(payload.session_id, payload.approval_id, approve);
        });
      });
    }

    async resolveApproval(sessionId, approvalId, approve) {
      this.isStreaming = true;
      this.abortController = new AbortController();
      this.updateStatusBadge();
      const turn = this.createAssistantTurn("");
      turn.stepEl.textContent = approve ? tr("已批准，继续执行...") : tr("已拒绝");
      try {
        await streamSsePost(
          "/api/ai/approve",
          {
            session_id: sessionId,
            approval_id: approvalId,
            approve,
            page_context: detectPageContext(this.selectedScheme),
          },
          {
            signal: this.abortController.signal,
            onEvent: (type, data) => this.handleStreamEvent(type, data, turn),
          },
        );
      } catch (err) {
        if (err && err.name !== "AbortError") {
          turn.contentEl.innerHTML += `<div class="ai-error-banner">${escapeHtml(err.message || tr("审批处理失败"))}</div>`;
        }
      } finally {
        this.isStreaming = false;
        this.activeCommandId = "";
        this.abortController = null;
        this.updateStatusBadge();
        await this.loadCommands();
        this.drainQueueIfIdle();
      }
    }

    /* =====================================================================
     * 设置保存与连通性测试
     * ===================================================================== */
    async saveConfig() {
      const msg = this.el.cfgMsg;
      msg.className = "ai-settings-msg";
      msg.textContent = tr("保存中...");
      const patch = {
        base_url: this.el.cfgBaseUrl.value.trim(),
        model: this.el.cfgModel.value,
        approval_policy: this.el.cfgPolicy.value,
        temperature: Number(this.el.cfgTemp.value || 0.2),
      };
      const rawKey = this.el.cfgApiKey.value.trim();
      if (rawKey) patch.api_key = rawKey;
      try {
        const res = await apiJson("/api/ai/config", { method: "PUT", body: JSON.stringify(patch) });
        this.config = res.config || this.config;
        this.populateSettingsForm(this.config);
        this.updateStatusBadge();
        msg.classList.add("is-ok");
        msg.textContent = tr("配置已保存");
      } catch (err) {
        msg.classList.add("is-err");
        msg.textContent = err.message || tr("保存失败");
      }
    }

    async testConfig() {
      const msg = this.el.cfgMsg;
      msg.className = "ai-settings-msg";
      msg.textContent = tr("正在测试 DeepSeek 连通性...");
      try {
        const res = await apiJson("/api/ai/test", {
          method: "POST",
          body: JSON.stringify({
            api_key: this.el.cfgApiKey.value.trim(),
            base_url: this.el.cfgBaseUrl.value.trim(),
            model: this.el.cfgModel.value,
          }),
        });
        msg.classList.add("is-ok");
        msg.textContent = `✓ ${tr("连通成功")} (${res.latency_ms || 0}ms)`;
      } catch (err) {
        msg.classList.add("is-err");
        msg.textContent = err.message || tr("连通性测试失败");
      }
    }

    /* =====================================================================
     * 二次确认弹窗、Toast、复制、文本域自适应、语言实时刷新
     * ===================================================================== */
    confirmDialog(title, body, okLabel = tr("确认删除")) {
      return new Promise((resolve) => {
        this.confirmResolver = resolve;
        this.el.confirmTitle.textContent = title;
        this.el.confirmBody.textContent = body;
        this.el.confirmOk.textContent = okLabel;
        this.el.confirmCancel.textContent = tr("取消");
        this.confirmMask.classList.add("is-open");
        // 安全准则：默认聚焦取消按钮
        setTimeout(() => this.el.confirmCancel.focus(), 20);
      });
    }

    resolveConfirm(val) {
      this.confirmMask.classList.remove("is-open");
      if (this.confirmResolver) {
        const fn = this.confirmResolver;
        this.confirmResolver = null;
        fn(Boolean(val));
      }
    }

    showToast(text) {
      const el = this.toastEl;
      el.textContent = text;
      el.classList.add("is-show");
      clearTimeout(this.toastTimer);
      this.toastTimer = setTimeout(() => el.classList.remove("is-show"), 2200);
    }

    async copyText(text, okMsg) {
      const value = String(text ?? "");
      const copyWithFallback = async () => {
        if (typeof navigator !== "undefined" && navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
          try {
            await navigator.clipboard.writeText(value);
            return true;
          } catch {
            // 非 HTTPS 局域网环境或权限受限时回退至同步选区复制
          }
        }
        const openDialogs = document.querySelectorAll("dialog[open]");
        const host = openDialogs.length ? openDialogs[openDialogs.length - 1] : document.body;
        const ta = document.createElement("textarea");
        ta.value = value;
        ta.setAttribute("readonly", "");
        ta.style.position = "fixed";
        ta.style.top = "0";
        ta.style.left = "-9999px";
        ta.style.opacity = "0";
        ta.style.pointerEvents = "none";
        host.append(ta);
        ta.focus({ preventScroll: true });
        ta.select();
        let copied = false;
        const onCopy = (event) => {
          if (event.clipboardData) {
            event.clipboardData.setData("text/plain", value);
            event.preventDefault();
            copied = true;
          }
        };
        document.addEventListener("copy", onCopy);
        try {
          copied = document.execCommand("copy") || copied;
        } catch {
          // 忽略同步复制异常
        }
        document.removeEventListener("copy", onCopy);
        ta.remove();
        return copied;
      };
      const ok = await copyWithFallback();
      this.showToast(ok ? (okMsg || tr("已复制")) : tr("复制失败，请手动 Ctrl+C"));
    }

    autoResizeTextarea() {
      const ta = this.el.input;
      ta.style.height = "auto";
      ta.style.height = `${Math.min(120, Math.max(36, ta.scrollHeight))}px`;
    }

    refreshTranslations() {
      document.querySelectorAll("[data-ai-t]").forEach((node) => {
        const zh = node.getAttribute("data-ai-t");
        if (zh) node.textContent = tr(zh);
      });
      this.renderQuickStrip();
      this.renderHistoryList();
      this.renderResultPane();
      this.saveAndRenderQueue();
      this.updateStatusBadge();
    }
  }

  function boot() {
    if (window.__powerPlanAiConsole) return;
    // 登录/注册页不注入
    const page = (window.location.pathname.split("/").pop() || "").toLowerCase();
    if (page === "login.html" || page === "register.html") return;
    window.__powerPlanAiConsole = new PowerPlanAiConsole();
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", boot);
  } else {
    boot();
  }
})();
