/**
 * Power Plan Web — DeepSeek + Agent Harness 全站 AI 助手弹窗组件
 * 支持：全站顶栏入口与 Ctrl+J 快捷键、悬浮弹窗/右侧停靠抽屉切换、页面与方案上下文自动感知、
 * SSE 流式输出、深度思考折叠、31 工具执行轨迹、分级审批确认卡、无 Key 本地快捷诊断与会话持久化。
 */
(() => {
  "use strict";

  const MODE_STORAGE_KEY = "powerPlanAiAssistantMode_v1";
  const DOCK_WIDTH_KEY = "powerPlanAiAssistantDockWidth_v1";
  const SESSION_STORAGE_KEY = "powerPlanAiAssistantSessionId_v1";

  const RISK_LABELS = {
    read_only: "只读",
    write: "写操作",
    control: "控机任务",
    destructive: "高危删除",
  };

  const tr = (text) => {
    if (window.PowerPlanI18n && typeof window.PowerPlanI18n.translateText === "function") {
      return window.PowerPlanI18n.translateText(text, window.PowerPlanI18n.currentLanguage());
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

  /** 安全轻量 Markdown 渲染（先全量转义防 XSS，支持标题、表格、列表、代码与加粗） */
  function renderSafeMarkdown(rawText) {
    const text = String(rawText || "").replace(/\r\n/g, "\n");
    if (!text.trim()) return "";

    const codeBlocks = [];
    const withPlaceholders = text.replace(/```([\w-]*)\n([\s\S]*?)```/g, (_, lang, code) => {
      const idx = codeBlocks.length;
      codeBlocks.push(`<pre><code class="lang-${escapeHtml(lang)}">${escapeHtml(code.trimEnd())}</code></pre>`);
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
      // Markdown 表格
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
      // 标题
      const heading = trimmed.match(/^(#{1,4})\s+(.+)$/);
      if (heading) {
        const level = heading[1].length;
        htmlParts.push(`<h${level}>${inlineFmt(heading[2])}</h${level}>`);
        i += 1;
        continue;
      }
      // 无序列表
      if (/^[-*•]\s+/.test(trimmed)) {
        const items = [];
        while (i < lines.length && /^[-*•]\s+/.test(lines[i].trim())) {
          items.push(`<li>${inlineFmt(lines[i].trim().replace(/^[-*•]\s+/, ""))}</li>`);
          i += 1;
        }
        htmlParts.push(`<ul>${items.join("")}</ul>`);
        continue;
      }
      // 有序列表
      if (/^\d+\.\s+/.test(trimmed)) {
        const items = [];
        while (i < lines.length && /^\d+\.\s+/.test(lines[i].trim())) {
          items.push(`<li>${inlineFmt(lines[i].trim().replace(/^\d+\.\s+/, ""))}</li>`);
          i += 1;
        }
        htmlParts.push(`<ol>${items.join("")}</ol>`);
        continue;
      }
      // 普通段落
      const para = [inlineFmt(line)];
      i += 1;
      while (
        i < lines.length &&
        lines[i].trim() &&
        !/^(#{1,4}\s+|[-*•]\s+|\d+\.\s+|\u0000CODEBLOCK_)/.test(lines[i].trim()) &&
        !(lines[i].includes("|") && i + 1 < lines.length && /^\s*\|?[\s:-]+\|/.test(lines[i + 1]))
      ) {
        para.push(inlineFmt(lines[i]));
        i += 1;
      }
      htmlParts.push(`<p>${para.join("<br>")}</p>`);
    }
    return htmlParts.join("");
  }

  /** 自动侦测当前所在页面、方案名与结果文件，形成上下文 */
  function detectPageContext() {
    const page = (window.location.pathname.split("/").pop() || "index.html").toLowerCase();
    const params = new URLSearchParams(window.location.search);
    let scheme = params.get("scheme") || "";
    let resultFile = params.get("file") || params.get("filename") || "";

    if (!scheme) {
      const sel =
        document.querySelector("#scadaSchemeSelect, #reportSchemeSelect, #sensBaseScheme, #reliabilitySchemeSelect") ||
        document.querySelector(".scheme-item.active, .scheme-item[aria-selected='true']");
      if (sel) {
        scheme = sel.value || sel.dataset?.name || sel.dataset?.scheme || sel.textContent?.trim() || "";
      }
    }
    if (!scheme) {
      const storedKeys = [
        "powerPlanLastPlanningScheme",
        "powerPlanLastOptimizationScheme",
      ];
      for (const k of storedKeys) {
        try {
          const val = localStorage.getItem(k);
          if (val && val.trim()) {
            scheme = val.trim();
            break;
          }
        } catch (_) {}
      }
    }
    if (!resultFile) {
      const fsel = document.querySelector("#scadaFileSelect, #reportFileSelect, #reliabilityResultSelect");
      if (fsel && fsel.value) resultFile = fsel.value;
    }
    return {
      page,
      scheme: String(scheme || "").trim(),
      result_file: String(resultFile || "").trim(),
      language: window.PowerPlanI18n?.currentLanguage?.() || "zh-CN",
    };
  }

  /** 按当前页面返回最高频实用的快捷动作（含本地无 Key 直通诊断 + DeepSeek 编排指令） */
  function quickPromptsForPage(page, scheme) {
    const target = scheme ? `「${scheme}」` : "当前方案";
    const direct = [
      {
        kind: "direct",
        label: "预检当前方案",
        tool: "powerplan_opt_precheck",
        buildArgs: (ctx) => (ctx.scheme ? { scheme: ctx.scheme } : null),
      },
      {
        kind: "direct",
        label: "求解器与任务",
        tool: "powerplan_system_status",
        buildArgs: () => ({}),
      },
    ];
    const aiByPage = {
      "planning.html": [
        { kind: "prompt", label: "诊断参数与瓶颈", text: `请读取${target}的完整参数与8760时序摘要，并执行求解前预检，指出潜在不可行风险和参数优化建议。` },
        { kind: "prompt", label: "调整绿电目标至85%", text: `请检查${target}当前的绿电占比下限与储能配置，如合理请帮我把绿电占比下限调整为 0.85 并保存。` },
      ],
      "optimize.html": [
        { kind: "prompt", label: "解读求解结果", text: `请获取${target}的最新规划求解状态、综合简报与工程洞察，总结装机台数、度电成本、绿电占比与主要降本方向。` },
        { kind: "prompt", label: "预检并启动求解", text: `请先对${target}执行求解前预检，若无阻断错误则帮我启动规划求解任务。` },
      ],
      "evaluation.html": [
        { kind: "prompt", label: "复核评估指标", text: `请列出${target}的全部评估结果文件，并解读最新一份结果的经济性与安全性关键指标。` },
        { kind: "prompt", label: "对比各版本结果", text: `请将${target}下已有的多份结果文件做横向对比，指出性价比最优的一版。` },
      ],
      "frequency.html": [
        { kind: "prompt", label: "频率安全诊断", text: `请检查${target}的全年 8760h 频率计算极值（Nadir/Peak），若存在低于 49.5 Hz 的风险，分析是否需要增配构网型储能。` },
      ],
      "reliability.html": [
        { kind: "prompt", label: "可靠性薄弱点排查", text: `请读取${target}的供电可靠性参数与结果（LOLE/EENS/N-1最差场景），给出提升供电可靠率的设备配置建议。` },
      ],
      "sensitivity.html": [
        { kind: "prompt", label: "设计绿电扫参矩阵", text: `请先查看${target}当前绿电比例与成本基准，帮我设计 70%/80%/90%/95% 四档绿电占比的批量扫参方案并排队。` },
      ],
      "scada.html": [
        { kind: "prompt", label: "南极暴风雪极端推演", text: `请基于${target}分析当前抗极端天气能力，并帮我派生一个降温 15°C、暴风雪积雪衰减 60% 的极端工况方案（暂不自动入队）。` },
      ],
    };
    const fallbackAi = [
      { kind: "prompt", label: "全站方案总览", text: "请列出当前系统全部规划方案、后台任务运行情况以及可用求解器，并给出下一步推荐操作。" },
      { kind: "prompt", label: "解读当前方案", text: `请汇总${target}的规划参数、最新求解简报与工程洞察，输出简洁的工程评估结论。` },
    ];
    return [...direct, ...(aiByPage[page] || fallbackAi)];
  }

  function mountAiAssistant() {
    const curFile = (window.location.pathname.split("/").pop() || "index.html").toLowerCase();
    if (["login.html", "register.html"].includes(curFile)) return;
    const topbar = document.querySelector(".topbar");
    const utilities = topbar?.querySelector(".topbar-utilities");
    if (!topbar || !utilities || document.getElementById("aiAssistantTrigger")) return;

    // 1. 顶栏触发胶囊
    const trigger = document.createElement("button");
    trigger.type = "button";
    trigger.id = "aiAssistantTrigger";
    trigger.className = "ai-assistant-trigger";
    trigger.title = tr("AI 规划助手 (DeepSeek + Harness · Ctrl+J)");
    trigger.innerHTML =
      `<span class="ai-status-dot" aria-hidden="true"></span>` +
      `<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 3l2.2 5.3L19.5 10.5l-5.3 2.2L12 18l-2.2-5.3L4.5 10.5l5.3-2.2L12 3z"/><path d="M19 16l.9 2.1L22 19l-2.1.9L19 22l-.9-2.1L16 19l2.1-.9L19 16z"/></svg>` +
      `<span>${escapeHtml(tr("AI 助手"))}</span><kbd>Ctrl J</kbd>`;
    const taskPill = document.getElementById("globalTaskPill");
    if (taskPill && taskPill.parentElement === utilities) {
      utilities.insertBefore(trigger, taskPill);
    } else {
      utilities.insertBefore(trigger, utilities.firstChild);
    }

    // 2. 弹窗与遮罩 DOM
    const backdrop = document.createElement("div");
    backdrop.id = "aiAssistantBackdrop";
    backdrop.className = "ai-modal-backdrop";
    backdrop.hidden = true;

    const savedMode = localStorage.getItem(MODE_STORAGE_KEY) === "dock" ? "dock" : "modal";
    const savedDockW = Math.min(760, Math.max(360, Number(localStorage.getItem(DOCK_WIDTH_KEY)) || 468));

    const shell = document.createElement("aside");
    shell.id = "aiAssistantModal";
    shell.className = `ai-modal-shell mode-${savedMode}`;
    shell.style.setProperty("--ai-dock-width", `${savedDockW}px`);
    shell.setAttribute("role", "dialog");
    shell.setAttribute("aria-label", tr("AI 规划助手"));
    shell.hidden = true;
    shell.innerHTML = `
      <div id="aiDockResizer" class="ai-dock-resizer" title="拖拽调整宽度"></div>
      <header class="ai-modal-head">
        <div class="ai-head-left">
          <span class="ai-head-title">
            <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 3l2.2 5.3L19.5 10.5l-5.3 2.2L12 18l-2.2-5.3L4.5 10.5l5.3-2.2L12 3z"/></svg>
            <span>${escapeHtml(tr("AI 规划助手"))}</span>
          </span>
          <span id="aiHarnessBadge" class="ai-head-badge" title="DeepSeek + MCP 31 Tools Harness">DeepSeek · 31 Tools</span>
          <select id="aiSchemeSelect" class="ai-head-select" aria-label="${escapeHtml(tr("目标方案"))}" title="${escapeHtml(tr("当前对话关联的规划方案"))}">
            <option value="">${escapeHtml(tr("全部方案"))}</option>
          </select>
          <select id="aiModelSelect" class="ai-head-select" aria-label="${escapeHtml(tr("DeepSeek 模型"))}" title="${escapeHtml(tr("切换 DeepSeek 模型"))}">
            <option value="deepseek-chat">deepseek-chat</option>
            <option value="deepseek-reasoner">deepseek-reasoner</option>
          </select>
        </div>
        <div class="ai-head-actions">
          <button type="button" id="aiNewChatBtn" class="ai-icon-btn" title="${escapeHtml(tr("新建对话"))}">+ ${escapeHtml(tr("新对话"))}</button>
          <button type="button" id="aiHistoryBtn" class="ai-icon-btn" title="${escapeHtml(tr("历史会话"))}">${escapeHtml(tr("历史"))}</button>
          <button type="button" id="aiSettingsBtn" class="ai-icon-btn" title="${escapeHtml(tr("DeepSeek 与审批护栏设置"))}">${escapeHtml(tr("设置"))}</button>
          <button type="button" id="aiDockToggleBtn" class="ai-icon-btn" title="${escapeHtml(tr("切换悬浮弹窗 / 右侧停靠"))}">${savedMode === "dock" ? escapeHtml(tr("悬浮")) : escapeHtml(tr("停靠"))}</button>
          <button type="button" id="aiCloseBtn" class="ai-icon-btn" aria-label="${escapeHtml(tr("关闭"))}">×</button>
        </div>
      </header>

      <section id="aiSettingsPanel" class="ai-subpanel" hidden>
        <div class="ai-settings-grid">
          <div class="ai-field is-full">
            <label for="aiApiKeyInput">
              <span>DeepSeek API Key</span>
              <span id="aiKeySourceTag"></span>
            </label>
            <input id="aiApiKeyInput" type="password" autocomplete="off" placeholder="输入 sk-...（留空保持当前配置）">
          </div>
          <div class="ai-field">
            <label for="aiBaseUrlPreset">${escapeHtml(tr("API 端点"))}</label>
            <select id="aiBaseUrlPreset">
              <option value="https://api.deepseek.com">DeepSeek 官方 (api.deepseek.com)</option>
              <option value="custom">${escapeHtml(tr("自定义兼容端点"))}</option>
            </select>
          </div>
          <div class="ai-field">
            <label for="aiApprovalPolicy">${escapeHtml(tr("Harness 安全审批策略"))}</label>
            <select id="aiApprovalPolicy">
              <option value="write_and_control">${escapeHtml(tr("写操作与控机任务均需审批"))}</option>
              <option value="destructive_only">${escapeHtml(tr("仅高危删除需审批"))}</option>
            </select>
          </div>
          <div id="aiCustomUrlField" class="ai-field is-full" hidden>
            <label for="aiBaseUrlInput">${escapeHtml(tr("自定义 Base URL"))}</label>
            <input id="aiBaseUrlInput" type="url" placeholder="https://api.deepseek.com">
          </div>
        </div>
        <div class="ai-settings-footer">
          <span id="aiSettingsStatus" class="ai-settings-status"></span>
          <div class="ai-settings-btns">
            <button type="button" id="aiTestConnBtn" class="ai-btn">${escapeHtml(tr("测试连接"))}</button>
            <button type="button" id="aiSaveCfgBtn" class="ai-btn is-primary">${escapeHtml(tr("保存配置"))}</button>
          </div>
        </div>
      </section>

      <section id="aiHistoryPanel" class="ai-subpanel" hidden>
        <div id="aiSessionList" class="ai-session-list"></div>
      </section>

      <div id="aiQuickBar" class="ai-quick-bar"></div>

      <div id="aiMessages" class="ai-messages" aria-live="polite"></div>

      <footer class="ai-composer">
        <div class="ai-composer-row">
          <textarea id="aiPromptInput" class="ai-input" rows="1" placeholder="${escapeHtml(tr("输入问题或指令，如：预检当前方案 / 解读最新求解结果 / 把柴油单价改为10元..."))}"></textarea>
          <button type="button" id="aiStopBtn" class="ai-btn is-danger" hidden>${escapeHtml(tr("停止"))}</button>
          <button type="button" id="aiSendBtn" class="ai-btn is-primary">${escapeHtml(tr("发送"))}</button>
        </div>
        <div class="ai-composer-foot">
          <span id="aiContextFoot"></span>
          <span id="aiStepIndicator" class="ai-step-indicator"></span>
        </div>
      </footer>
    `;
    document.body.append(backdrop, shell);

    // 3. 状态管理
    const state = {
      open: false,
      mode: savedMode,
      streaming: false,
      abortCtrl: null,
      config: null,
      schemes: [],
      sessionId: localStorage.getItem(SESSION_STORAGE_KEY) || "",
      pendingApproval: null,
      renderedMessages: [],
      selectedScheme: "",
    };

    const els = {
      schemeSelect: shell.querySelector("#aiSchemeSelect"),
      modelSelect: shell.querySelector("#aiModelSelect"),
      badge: shell.querySelector("#aiHarnessBadge"),
      newChatBtn: shell.querySelector("#aiNewChatBtn"),
      historyBtn: shell.querySelector("#aiHistoryBtn"),
      settingsBtn: shell.querySelector("#aiSettingsBtn"),
      dockToggleBtn: shell.querySelector("#aiDockToggleBtn"),
      closeBtn: shell.querySelector("#aiCloseBtn"),
      settingsPanel: shell.querySelector("#aiSettingsPanel"),
      historyPanel: shell.querySelector("#aiHistoryPanel"),
      sessionList: shell.querySelector("#aiSessionList"),
      apiKeyInput: shell.querySelector("#aiApiKeyInput"),
      keySourceTag: shell.querySelector("#aiKeySourceTag"),
      baseUrlPreset: shell.querySelector("#aiBaseUrlPreset"),
      customUrlField: shell.querySelector("#aiCustomUrlField"),
      baseUrlInput: shell.querySelector("#aiBaseUrlInput"),
      approvalPolicy: shell.querySelector("#aiApprovalPolicy"),
      settingsStatus: shell.querySelector("#aiSettingsStatus"),
      testConnBtn: shell.querySelector("#aiTestConnBtn"),
      saveCfgBtn: shell.querySelector("#aiSaveCfgBtn"),
      quickBar: shell.querySelector("#aiQuickBar"),
      messages: shell.querySelector("#aiMessages"),
      input: shell.querySelector("#aiPromptInput"),
      sendBtn: shell.querySelector("#aiSendBtn"),
      stopBtn: shell.querySelector("#aiStopBtn"),
      contextFoot: shell.querySelector("#aiContextFoot"),
      stepIndicator: shell.querySelector("#aiStepIndicator"),
      resizer: shell.querySelector("#aiDockResizer"),
    };

    const currentContext = () => {
      const ctx = detectPageContext();
      if (els.schemeSelect.value) ctx.scheme = els.schemeSelect.value;
      return ctx;
    };

    const updateContextFoot = () => {
      const ctx = currentContext();
      const parts = [ctx.page];
      if (ctx.scheme) parts.push(`${tr("方案")}: ${ctx.scheme}`);
      if (ctx.result_file) parts.push(ctx.result_file);
      els.contextFoot.textContent = parts.join(" · ");
    };

    const scrollToBottom = () => {
      els.messages.scrollTop = els.messages.scrollHeight;
    };

    const setStreaming = (flag, stepText = "") => {
      state.streaming = flag;
      els.sendBtn.hidden = flag;
      els.stopBtn.hidden = !flag;
      els.input.disabled = flag;
      els.stepIndicator.textContent = stepText;
    };

    async function loadConfig() {
      try {
        const resp = await fetch("/api/ai/config", { credentials: "same-origin" });
        if (!resp.ok) return;
        const data = await resp.json();
        const cfg = data?.config;
        if (!cfg) return;
        state.config = cfg;
        trigger.classList.toggle("is-ready", Boolean(cfg.has_api_key));
        els.badge.textContent = `DeepSeek · ${cfg.tool_count || 31} Tools`;
        els.modelSelect.value = cfg.model || "deepseek-chat";
        els.approvalPolicy.value = cfg.approval_policy || "write_and_control";
        els.keySourceTag.textContent = cfg.has_api_key
          ? `${cfg.api_key_masked} (${cfg.key_source === "env" ? tr("环境变量") : tr("本地已保存")})`
          : tr("未配置");
        els.apiKeyInput.placeholder = cfg.has_api_key
          ? `${cfg.api_key_masked}（${tr("留空保持不变")}）`
          : "输入 sk-...";
        if (cfg.base_url === "https://api.deepseek.com") {
          els.baseUrlPreset.value = "https://api.deepseek.com";
          els.customUrlField.hidden = true;
        } else {
          els.baseUrlPreset.value = "custom";
          els.customUrlField.hidden = false;
        }
        els.baseUrlInput.value = cfg.base_url || "https://api.deepseek.com";
        els.saveCfgBtn.disabled = cfg.can_edit_config === false;
      } catch (_) {}
    }

    async function loadSchemes() {
      try {
        const data = await (window.PowerPlanUI?.fetchJson
          ? window.PowerPlanUI.fetchJson("/api/planning/schemes", { slot: "ai-schemes", ttlMs: 10000 })
          : fetch("/api/planning/schemes", { credentials: "same-origin" }).then((r) => r.json()));
        state.schemes = Array.isArray(data?.schemes) ? data.schemes : [];
        const detected = detectPageContext().scheme;
        const preferred = state.selectedScheme || detected || "";
        els.schemeSelect.innerHTML =
          `<option value="">${escapeHtml(tr("全部方案"))}</option>` +
          state.schemes
            .map(
              (s) =>
                `<option value="${escapeHtml(s.name)}"${s.name === preferred ? " selected" : ""}>${escapeHtml(s.name)}</option>`,
            )
            .join("");
        updateContextFoot();
        renderQuickBar();
      } catch (_) {}
    }

    function renderQuickBar() {
      const ctx = currentContext();
      const prompts = quickPromptsForPage(ctx.page, ctx.scheme);
      els.quickBar.innerHTML = prompts
        .map(
          (item, idx) =>
            `<button type="button" class="ai-quick-chip${item.kind === "direct" ? " is-direct" : ""}" data-quick-idx="${idx}">${
              item.kind === "direct" ? "⚡ " : ""
            }${escapeHtml(tr(item.label))}</button>`,
        )
        .join("");
      els.quickBar.querySelectorAll("[data-quick-idx]").forEach((btn) => {
        btn.addEventListener("click", () => {
          if (state.streaming) return;
          const item = prompts[Number(btn.dataset.quickIdx)];
          if (!item) return;
          if (item.kind === "direct") {
            runQuickDirectTool(item);
          } else {
            sendChatMessage(item.text);
          }
        });
      });
    }

    function renderEmptyState() {
      const ctx = currentContext();
      const hasKey = Boolean(state.config?.has_api_key);
      const examples = [
        ctx.scheme ? `请预检方案「${ctx.scheme}」并分析参数瓶颈` : "列出所有规划方案并汇报后台任务状态",
        ctx.scheme ? `解读「${ctx.scheme}」最新度电成本、绿电占比与装机建议` : "对比现有已完成求解的方案性价比",
        ctx.scheme ? `检查「${ctx.scheme}」的频率最低点 Nadir 与供电可靠性风险` : "检查本机求解器可用性与环境状态",
      ];
      els.messages.innerHTML = `
        <div class="ai-empty-state">
          <div class="ai-empty-head">
            <strong>${escapeHtml(tr("DeepSeek + Agent Harness 工程助手"))}</strong>
            <span class="ai-risk-tag ${hasKey ? "risk-read_only" : "risk-control"}">${
              hasKey ? escapeHtml(tr("已就绪")) : escapeHtml(tr("待配置 Key · 快捷诊断可用"))
            }</span>
          </div>
          <div class="ai-empty-pills">
            ${examples
              .map((q) => `<button type="button" class="ai-empty-pill" data-example-q="${escapeHtml(q)}">${escapeHtml(q)}</button>`)
              .join("")}
          </div>
        </div>
      `;
      els.messages.querySelectorAll("[data-example-q]").forEach((btn) => {
        btn.addEventListener("click", () => sendChatMessage(btn.dataset.exampleQ || ""));
      });
    }

    function ensureMessagesContainerReady() {
      const empty = els.messages.querySelector(".ai-empty-state");
      if (empty) empty.remove();
    }

    function appendUserBubble(text) {
      ensureMessagesContainerReady();
      const wrap = document.createElement("div");
      wrap.className = "ai-msg role-user";
      wrap.innerHTML = `<div class="ai-bubble">${escapeHtml(text)}</div>`;
      els.messages.appendChild(wrap);
      scrollToBottom();
    }

    function createAssistantTurnView() {
      ensureMessagesContainerReady();
      const wrap = document.createElement("div");
      wrap.className = "ai-msg role-assistant";

      const reasoningEl = document.createElement("details");
      reasoningEl.className = "ai-reasoning";
      reasoningEl.hidden = true;
      reasoningEl.innerHTML = `<summary>${escapeHtml(tr("深度思考过程"))}</summary><div class="ai-reasoning-body"></div>`;

      const toolStack = document.createElement("div");
      toolStack.className = "ai-tool-stack";
      toolStack.hidden = true;

      const bubble = document.createElement("div");
      bubble.className = "ai-bubble ai-md";
      bubble.hidden = true;

      const linksRow = document.createElement("div");
      linksRow.className = "ai-links-row";
      linksRow.hidden = true;

      wrap.append(reasoningEl, toolStack, bubble, linksRow);
      els.messages.appendChild(wrap);

      let reasoningText = "";
      let contentText = "";
      const toolCards = new Map();
      const linkSeen = new Set();

      return {
        wrap,
        appendReasoning(delta) {
          reasoningText += delta;
          reasoningEl.hidden = false;
          reasoningEl.querySelector(".ai-reasoning-body").textContent = reasoningText;
          scrollToBottom();
        },
        appendText(delta) {
          contentText += delta;
          bubble.hidden = false;
          bubble.innerHTML = renderSafeMarkdown(contentText);
          scrollToBottom();
        },
        showError(msg) {
          wrap.classList.add("is-error");
          bubble.hidden = false;
          bubble.textContent = msg;
          scrollToBottom();
        },
        upsertToolStart(evt) {
          toolStack.hidden = false;
          const card = document.createElement("details");
          card.className = "ai-tool-card is-running";
          const risk = evt.risk_level || "read_only";
          card.innerHTML = `
            <summary class="ai-tool-head">
              <span class="ai-tool-head-left">
                <span class="ai-risk-tag risk-${escapeHtml(risk)}">${escapeHtml(tr(RISK_LABELS[risk] || risk))}</span>
                <span class="ai-tool-name">${escapeHtml(evt.title || evt.name)}</span>
                <span class="ai-tool-summary">${escapeHtml(tr("执行中..."))}</span>
              </span>
              <span class="ai-tool-meta">…</span>
            </summary>
            <div class="ai-tool-body">
              <pre>${escapeHtml(JSON.stringify(evt.arguments || {}, null, 2))}</pre>
            </div>
          `;
          toolStack.appendChild(card);
          toolCards.set(evt.call_id || evt.name, card);
          scrollToBottom();
        },
        updateToolResult(evt) {
          toolStack.hidden = false;
          const key = evt.call_id || evt.name;
          let card = toolCards.get(key);
          if (!card) {
            this.upsertToolStart(evt);
            card = toolCards.get(key);
          }
          card.classList.remove("is-running", "is-ok", "is-err");
          card.classList.add(evt.ok ? "is-ok" : "is-err");
          const sumEl = card.querySelector(".ai-tool-summary");
          const metaEl = card.querySelector(".ai-tool-meta");
          if (sumEl) sumEl.textContent = evt.summary || (evt.ok ? tr("完成") : tr("失败"));
          if (metaEl) metaEl.textContent = `${evt.duration_ms ?? 0}ms`;
          const bodyEl = card.querySelector(".ai-tool-body");
          if (bodyEl) {
            const preview = JSON.stringify(evt.data ?? {}, null, 2);
            bodyEl.innerHTML = `<pre>${escapeHtml(preview.length > 3500 ? `${preview.slice(0, 3500)}\n...` : preview)}</pre>`;
          }
          if (Array.isArray(evt.links) && evt.links.length) {
            for (const lk of evt.links) {
              if (!lk?.href || linkSeen.has(lk.href)) continue;
              linkSeen.add(lk.href);
              linksRow.hidden = false;
              const a = document.createElement("a");
              a.className = "ai-link-chip";
              a.href = lk.href;
              a.textContent = `${lk.label} →`;
              linksRow.appendChild(a);
            }
          }
          scrollToBottom();
        },
        renderApprovalCard(evt) {
          const calls = Array.isArray(evt.calls) ? evt.calls : [];
          const hasDestructive = calls.some((c) => c.risk_level === "destructive");
          const card = document.createElement("div");
          card.className = `ai-approval-card${hasDestructive ? " is-destructive" : ""}`;
          card.innerHTML = `
            <div class="ai-approval-head">
              <strong>${escapeHtml(hasDestructive ? tr("高危不可逆操作审批") : tr("写操作 / 计算任务审批"))}</strong>
              <span class="ai-risk-tag ${hasDestructive ? "risk-destructive" : "risk-control"}">${calls.length} ${escapeHtml(tr("项待确认"))}</span>
            </div>
            ${calls
              .map(
                (c) => `
              <div class="ai-approval-item">
                <div class="ai-approval-item-title">
                  <span>${escapeHtml(c.title || c.name)} (<code>${escapeHtml(c.name)}</code>)</span>
                  <span class="ai-risk-tag risk-${escapeHtml(c.risk_level || "write")}">${escapeHtml(tr(RISK_LABELS[c.risk_level] || c.risk_level))}</span>
                </div>
                <code>${escapeHtml(JSON.stringify(c.arguments || {}, null, 2))}</code>
              </div>`,
              )
              .join("")}
            <div class="ai-approval-actions">
              <button type="button" class="ai-btn" data-apr-decision="reject">${escapeHtml(tr("拒绝"))}</button>
              <button type="button" class="ai-btn ${hasDestructive ? "is-danger" : "is-primary"}" data-apr-decision="approve">${escapeHtml(tr("批准执行"))}</button>
            </div>
          `;
          wrap.appendChild(card);
          const rejectBtn = card.querySelector('[data-apr-decision="reject"]');
          const approveBtn = card.querySelector('[data-apr-decision="approve"]');
          // 高危审批默认聚焦安全的「拒绝」按钮
          rejectBtn?.focus();
          const handleDecision = (approve) => {
            rejectBtn.disabled = true;
            approveBtn.disabled = true;
            card.style.opacity = "0.72";
            resolveApproval(evt.session_id || state.sessionId, evt.approval_id, approve);
          };
          rejectBtn?.addEventListener("click", () => handleDecision(false));
          approveBtn?.addEventListener("click", () => handleDecision(true));
          scrollToBottom();
        },
      };
    }

    /** 消费后端 SSE 流（POST /api/ai/chat/stream 或 /api/ai/approve） */
    async function consumeSseStream(url, payload, turnView) {
      const ctrl = new AbortController();
      state.abortCtrl = ctrl;
      setStreaming(true, tr("思考中..."));
      let mutated = false;
      try {
        const resp = await fetch(url, {
          method: "POST",
          credentials: "same-origin",
          headers: { "Content-Type": "application/json", Accept: "text/event-stream" },
          body: JSON.stringify(payload),
          signal: ctrl.signal,
        });
        if (!resp.ok || !resp.body) {
          const errData = await resp.json().catch(() => ({}));
          throw new Error(errData.message || errData.error || `HTTP ${resp.status}`);
        }
        const reader = resp.body.getReader();
        const decoder = new TextDecoder("utf-8");
        let buffer = "";
        while (true) {
          const { value, done } = await reader.read();
          if (done) break;
          buffer += decoder.decode(value, { stream: true });
          let sepIdx;
          while ((sepIdx = buffer.indexOf("\n\n")) >= 0) {
            const rawBlock = buffer.slice(0, sepIdx);
            buffer = buffer.slice(sepIdx + 2);
            const dataLines = rawBlock
              .split("\n")
              .filter((l) => l.startsWith("data:"))
              .map((l) => l.slice(5).trim());
            if (!dataLines.length) continue;
            let evt;
            try {
              evt = JSON.parse(dataLines.join("\n"));
            } catch (_) {
              continue;
            }
            if (evt.type === "session" && evt.session_id) {
              state.sessionId = evt.session_id;
              try {
                localStorage.setItem(SESSION_STORAGE_KEY, state.sessionId);
              } catch (_) {}
            } else if (evt.type === "step") {
              els.stepIndicator.textContent = `Step ${evt.step}/${evt.max_steps}`;
            } else if (evt.type === "reasoning_delta") {
              turnView.appendReasoning(evt.delta || "");
            } else if (evt.type === "text_delta") {
              turnView.appendText(evt.delta || "");
            } else if (evt.type === "tool_start") {
              els.stepIndicator.textContent = `${tr("调用")} ${evt.title || evt.name}...`;
              turnView.upsertToolStart(evt);
            } else if (evt.type === "tool_result") {
              if (evt.mutated) mutated = true;
              turnView.updateToolResult(evt);
            } else if (evt.type === "approval_required") {
              state.pendingApproval = evt;
              els.stepIndicator.textContent = tr("等待审批确认");
              turnView.renderApprovalCard(evt);
            } else if (evt.type === "error") {
              turnView.showError(evt.message || tr("请求失败"));
            } else if (evt.type === "done") {
              if (evt.mutated) mutated = true;
            }
          }
        }
      } catch (err) {
        if (err && err.name === "AbortError") {
          turnView.appendText(`\n\n_${tr("已中止本次生成")}_`);
        } else {
          turnView.showError(err?.message || tr("连接 AI 助手失败"));
        }
      } finally {
        state.abortCtrl = null;
        setStreaming(false, "");
        if (mutated) {
          loadSchemes();
          window.dispatchEvent(new CustomEvent("powerplan:ai-mutated"));
          window.PowerPlanUI?.toast?.(tr("AI 已完成方案或任务变更"), { level: "success" });
        }
      }
    }

    async function sendChatMessage(rawText) {
      const text = String(rawText ?? els.input.value).trim();
      if (!text || state.streaming) return;
      els.input.value = "";
      els.input.style.height = "auto";
      appendUserBubble(text);
      const turnView = createAssistantTurnView();
      await consumeSseStream(
        "/api/ai/chat/stream",
        {
          message: text,
          session_id: state.sessionId,
          model: els.modelSelect.value,
          page_context: currentContext(),
        },
        turnView,
      );
    }

    async function resolveApproval(sessionId, approvalId, approve) {
      if (state.streaming) return;
      const turnView = createAssistantTurnView();
      await consumeSseStream(
        "/api/ai/approve",
        {
          session_id: sessionId,
          approval_id: approvalId,
          approve: Boolean(approve),
          page_context: currentContext(),
        },
        turnView,
      );
    }

    /** 无 API Key 本地直通只读快捷工具 */
    async function runQuickDirectTool(item) {
      const ctx = currentContext();
      const args = item.buildArgs(ctx);
      if (args === null) {
        window.PowerPlanUI?.toast?.(tr("请先在弹窗顶部下拉框中选择目标方案"), { level: "warn" });
        return;
      }
      appendUserBubble(`⚡ ${tr(item.label)}${ctx.scheme && item.tool === "powerplan_opt_precheck" ? `（${ctx.scheme}）` : ""}`);
      const turnView = createAssistantTurnView();
      turnView.upsertToolStart({ call_id: "quick", name: item.tool, title: item.label, risk_level: "read_only", arguments: args });
      setStreaming(true, tr("执行本地诊断..."));
      try {
        const resp = await fetch("/api/ai/quick-tool", {
          method: "POST",
          credentials: "same-origin",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ name: item.tool, arguments: args }),
        });
        const data = await resp.json().catch(() => ({}));
        if (!resp.ok || !data.ok) {
          throw new Error(data.message || data.error || `HTTP ${resp.status}`);
        }
        const res = data.result;
        turnView.updateToolResult({ call_id: "quick", ...res });
        // 格式化一段紧凑结论
        if (item.tool === "powerplan_opt_precheck") {
          const d = res.data || {};
          const errs = d.errors || [];
          const warns = d.warnings || [];
          const lines = [
            `### 方案「${d.scheme || ctx.scheme}」预检结果：${d.ok ? "**通过**" : "**存在阻断项**"}`,
            errs.length ? `**阻断错误 (${errs.length})：**\n${errs.map((e) => `- ${e}`).join("\n")}` : "",
            warns.length ? `**告警提示 (${warns.length})：**\n${warns.map((w) => `- ${w}`).join("\n")}` : "",
          ].filter(Boolean);
          turnView.appendText(lines.join("\n\n"));
        } else if (item.tool === "powerplan_system_status") {
          const d = res.data || {};
          const solvers = Object.entries(d.solvers || {})
            .map(([k, v]) => `| ${k} | ${v?.native ? "可用" : "—"} | ${v?.cvxpy ? "可用" : "—"} |`)
            .join("\n");
          const ts = d.tasks_summary || {};
          turnView.appendText(
            `### 系统与求解器状态\n- 任务：运行中 **${ts.running ?? 0}** / 排队 **${ts.queued ?? 0}** / 总计 ${ts.total ?? 0}\n- Python：\`${d.environment?.python_version || "-"}\` · MCP 工具：**${d.mcp_server?.tool_count || 31}**\n\n| 求解器 | 原生接口 | CVXPY |\n| --- | --- | --- |\n${solvers}`,
          );
        } else {
          turnView.appendText(`**${res.title}**：${res.summary}`);
        }
      } catch (err) {
        turnView.showError(err?.message || tr("快捷诊断失败"));
      } finally {
        setStreaming(false, "");
      }
    }

    async function loadSessionList() {
      try {
        const resp = await fetch("/api/ai/sessions", { credentials: "same-origin" });
        const data = await resp.json();
        const list = Array.isArray(data?.sessions) ? data.sessions : [];
        if (!list.length) {
          els.sessionList.innerHTML = `<div class="ai-settings-status">${escapeHtml(tr("暂无历史会话"))}</div>`;
          return;
        }
        els.sessionList.innerHTML = list
          .map(
            (s) => `
          <div class="ai-session-row${s.id === state.sessionId ? " is-current" : ""}" data-sid="${escapeHtml(s.id)}">
            <div class="ai-session-row-main">
              <div class="ai-session-row-title">${escapeHtml(s.title)}</div>
              <div class="ai-session-row-meta">${escapeHtml(s.updated_at)} · ${s.message_count} ${escapeHtml(tr("条消息"))}</div>
            </div>
            <button type="button" class="ai-session-del" data-del-sid="${escapeHtml(s.id)}">${escapeHtml(tr("删除"))}</button>
          </div>`,
          )
          .join("");
        els.sessionList.querySelectorAll("[data-sid]").forEach((row) => {
          row.addEventListener("click", (e) => {
            if (e.target.closest("[data-del-sid]")) return;
            openSessionById(row.dataset.sid);
          });
        });
        els.sessionList.querySelectorAll("[data-del-sid]").forEach((btn) => {
          btn.addEventListener("click", async (e) => {
            e.stopPropagation();
            const sid = btn.dataset.delSid;
            await fetch(`/api/ai/sessions/${encodeURIComponent(sid)}`, { method: "DELETE", credentials: "same-origin" });
            if (sid === state.sessionId) startNewChat();
            loadSessionList();
          });
        });
      } catch (_) {}
    }

    async function openSessionById(sid) {
      if (!sid) return;
      try {
        const resp = await fetch(`/api/ai/sessions/${encodeURIComponent(sid)}`, { credentials: "same-origin" });
        if (!resp.ok) return;
        const data = await resp.json();
        const sess = data?.session;
        if (!sess) return;
        state.sessionId = sess.id;
        try {
          localStorage.setItem(SESSION_STORAGE_KEY, sess.id);
        } catch (_) {}
        els.messages.innerHTML = "";
        const msgs = Array.isArray(sess.messages) ? sess.messages : [];
        if (!msgs.length) {
          renderEmptyState();
        } else {
          let activeTurn = null;
          for (const m of msgs) {
            if (m.role === "user") {
              appendUserBubble(m.content || "");
              activeTurn = null;
            } else if (m.role === "assistant") {
              activeTurn = createAssistantTurnView();
              if (m.reasoning_content) activeTurn.appendReasoning(m.reasoning_content);
              if (Array.isArray(m.tool_calls)) {
                for (const tc of m.tool_calls) {
                  let args = {};
                  try {
                    args = JSON.parse(tc.function?.arguments || "{}");
                  } catch (_) {}
                  activeTurn.upsertToolStart({ call_id: tc.id, name: tc.function?.name, arguments: args });
                }
              }
              if (m.content) activeTurn.appendText(m.content);
            } else if (m.role === "tool" && activeTurn) {
              let parsed = {};
              try {
                parsed = JSON.parse(m.content || "{}");
              } catch (_) {}
              activeTurn.updateToolResult({
                call_id: m.tool_call_id,
                name: m.name || "tool",
                ok: parsed.ok !== false,
                summary: parsed.rejected_by_user ? tr("已拒绝") : parsed.error ? `错误：${parsed.error}` : tr("已完成"),
                duration_ms: 0,
                data: parsed,
              });
            }
          }
          if (sess.pending_approval && activeTurn) {
            activeTurn.renderApprovalCard({ session_id: sess.id, ...sess.pending_approval });
          }
        }
        els.historyPanel.hidden = true;
        els.historyBtn.classList.remove("is-active");
      } catch (_) {}
    }

    function startNewChat() {
      state.sessionId = "";
      state.pendingApproval = null;
      try {
        localStorage.removeItem(SESSION_STORAGE_KEY);
      } catch (_) {}
      renderEmptyState();
      els.input.focus();
    }

    function setMode(nextMode) {
      state.mode = nextMode === "dock" ? "dock" : "modal";
      shell.classList.toggle("mode-dock", state.mode === "dock");
      shell.classList.toggle("mode-modal", state.mode === "modal");
      backdrop.hidden = !state.open || state.mode === "dock";
      els.dockToggleBtn.textContent = state.mode === "dock" ? tr("悬浮") : tr("停靠");
      try {
        localStorage.setItem(MODE_STORAGE_KEY, state.mode);
      } catch (_) {}
    }

    function openModal() {
      state.open = true;
      shell.hidden = false;
      backdrop.hidden = state.mode === "dock";
      loadConfig();
      loadSchemes();
      if (!els.messages.children.length) {
        if (state.sessionId) {
          openSessionById(state.sessionId).then(() => {
            if (!els.messages.children.length) renderEmptyState();
          });
        } else {
          renderEmptyState();
        }
      }
      window.setTimeout(() => els.input.focus(), 40);
    }

    function closeModal() {
      state.open = false;
      shell.hidden = true;
      backdrop.hidden = true;
    }

    // 4. 事件绑定
    trigger.addEventListener("click", () => (state.open ? closeModal() : openModal()));
    backdrop.addEventListener("click", closeModal);
    els.closeBtn.addEventListener("click", closeModal);
    els.dockToggleBtn.addEventListener("click", () => setMode(state.mode === "dock" ? "modal" : "dock"));
    els.newChatBtn.addEventListener("click", startNewChat);

    els.settingsBtn.addEventListener("click", () => {
      const opening = els.settingsPanel.hidden;
      els.historyPanel.hidden = true;
      els.historyBtn.classList.remove("is-active");
      els.settingsPanel.hidden = !opening;
      els.settingsBtn.classList.toggle("is-active", opening);
      if (opening) loadConfig();
    });

    els.historyBtn.addEventListener("click", () => {
      const opening = els.historyPanel.hidden;
      els.settingsPanel.hidden = true;
      els.settingsBtn.classList.remove("is-active");
      els.historyPanel.hidden = !opening;
      els.historyBtn.classList.toggle("is-active", opening);
      if (opening) loadSessionList();
    });

    els.schemeSelect.addEventListener("change", () => {
      state.selectedScheme = els.schemeSelect.value;
      updateContextFoot();
      renderQuickBar();
    });

    els.baseUrlPreset.addEventListener("change", () => {
      const custom = els.baseUrlPreset.value === "custom";
      els.customUrlField.hidden = !custom;
      if (!custom) els.baseUrlInput.value = els.baseUrlPreset.value;
    });

    els.testConnBtn.addEventListener("click", async () => {
      els.testConnBtn.disabled = true;
      els.settingsStatus.className = "ai-settings-status";
      els.settingsStatus.textContent = tr("正在测试 DeepSeek 连通性...");
      try {
        const baseUrl = els.baseUrlPreset.value === "custom" ? els.baseUrlInput.value.trim() : els.baseUrlPreset.value;
        const resp = await fetch("/api/ai/test", {
          method: "POST",
          credentials: "same-origin",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            api_key: els.apiKeyInput.value.trim(),
            base_url: baseUrl,
            model: els.modelSelect.value,
          }),
        });
        const data = await resp.json().catch(() => ({}));
        if (!resp.ok || !data.ok) throw new Error(data.message || data.error || `HTTP ${resp.status}`);
        els.settingsStatus.className = "ai-settings-status is-ok";
        els.settingsStatus.textContent = `${tr("连接成功")} (${data.model} · ${data.latency_ms}ms)`;
      } catch (err) {
        els.settingsStatus.className = "ai-settings-status is-err";
        els.settingsStatus.textContent = err?.message || tr("连接测试失败");
      } finally {
        els.testConnBtn.disabled = false;
      }
    });

    els.saveCfgBtn.addEventListener("click", async () => {
      els.saveCfgBtn.disabled = true;
      try {
        const baseUrl = els.baseUrlPreset.value === "custom" ? els.baseUrlInput.value.trim() : els.baseUrlPreset.value;
        const body = {
          base_url: baseUrl,
          model: els.modelSelect.value,
          approval_policy: els.approvalPolicy.value,
        };
        const keyVal = els.apiKeyInput.value.trim();
        if (keyVal) body.api_key = keyVal;
        const resp = await fetch("/api/ai/config", {
          method: "PUT",
          credentials: "same-origin",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(body),
        });
        const data = await resp.json().catch(() => ({}));
        if (!resp.ok || !data.ok) throw new Error(data.message || data.error || `HTTP ${resp.status}`);
        els.apiKeyInput.value = "";
        await loadConfig();
        els.settingsStatus.className = "ai-settings-status is-ok";
        els.settingsStatus.textContent = tr("配置已保存");
        if (!els.messages.querySelector(".ai-msg")) renderEmptyState();
      } catch (err) {
        els.settingsStatus.className = "ai-settings-status is-err";
        els.settingsStatus.textContent = err?.message || tr("保存失败");
      } finally {
        els.saveCfgBtn.disabled = false;
      }
    });

    els.sendBtn.addEventListener("click", () => sendChatMessage());
    els.stopBtn.addEventListener("click", () => state.abortCtrl?.abort());

    els.input.addEventListener("input", () => {
      els.input.style.height = "auto";
      els.input.style.height = `${Math.min(120, Math.max(36, els.input.scrollHeight))}px`;
    });

    els.input.addEventListener("keydown", (e) => {
      if (e.key === "Enter" && !e.shiftKey && !e.isComposing) {
        e.preventDefault();
        sendChatMessage();
      }
    });

    // 右侧停靠拖拽调宽
    els.resizer.addEventListener("pointerdown", (e) => {
      if (state.mode !== "dock" || e.button !== 0) return;
      e.preventDefault();
      shell.classList.add("is-resizing");
      const startX = e.clientX;
      const startW = shell.getBoundingClientRect().width;
      const onMove = (me) => {
        const nextW = Math.min(760, Math.max(360, Math.round(startW + (startX - me.clientX))));
        shell.style.setProperty("--ai-dock-width", `${nextW}px`);
      };
      const onUp = () => {
        shell.classList.remove("is-resizing");
        const finalW = Math.round(shell.getBoundingClientRect().width);
        try {
          localStorage.setItem(DOCK_WIDTH_KEY, String(finalW));
        } catch (_) {}
        window.removeEventListener("pointermove", onMove);
        window.removeEventListener("pointerup", onUp);
      };
      window.addEventListener("pointermove", onMove);
      window.addEventListener("pointerup", onUp);
    });

    // 全局快捷键 Ctrl+J 唤起/收起，Esc 关闭
    document.addEventListener("keydown", (e) => {
      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "j") {
        e.preventDefault();
        if (state.open) closeModal();
        else openModal();
      } else if (e.key === "Escape" && state.open) {
        closeModal();
      }
    });

    // 首次后台轻量探测 Key 状态（点亮顶栏绿点/琥珀点）
    loadConfig();

    window.PowerPlanAI = {
      open: openModal,
      close: closeModal,
      ask: (text) => {
        if (!state.open) openModal();
        sendChatMessage(text);
      },
    };
  }

  // 等待 ui-kit 挂好 .topbar-utilities 后自动挂载
  const bootAi = () => window.setTimeout(mountAiAssistant, 0);
  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", bootAi);
  } else {
    bootAi();
  }
})();
