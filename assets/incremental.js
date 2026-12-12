/**
 * 增量规划与规划↔运行双向模型转化工作台前端引擎
 * 涵盖：
 * 1) 规划 → 运行：生成运行模型 JSON、一次接线拓扑图 SVG 与标准 SCADA 四遥点表（支持图-表点击联动与多格式导出）
 * 2) 运行 → 规划：由运行模型包或外部 JSON/CSV 导入生成规划基础方案，并自动初始化增量规划项目
 * 3) 增量规划配置与 MILP 求解：编辑存量台数、扩建上下限及工况参数，运行现状基准评估与增量规划联合优化
 * 4) 多增量方案（人工可修改）三维对比分析：表内无缝编辑 Δq、单/批量评估、安全性/低碳性/经济性 Δ/% 对比与 Canvas 图表
 */
(() => {
  "use strict";

  const state = {
    schemes: [],
    currentScheme: "",
    resultFiles: [],
    selectedResult: "",
    activeTab: "bridge", // "bridge" | "planning" | "compare"
    // 运行模型互转状态
    bundles: [],
    currentBundleName: "",
    currentBundle: null,
    bridgeRightView: "points", // "points" | "devices"
    bridgeSelectedDeviceIds: [],
    // 增量规划项目状态
    projects: [],
    currentProjectId: "",
    projectView: null, // { project, baseline_eval, variant_evals, analysis, presets, job }
    draftDevices: [],
    draftVariants: {}, // variantId -> { name, add_quantities, dirty }
    configDirty: false,
    // 三维对比视图状态
    compareView: "table", // "table" | "charts" | "capacity"
    compareDimFilter: "all", // "all" | "safety" | "low_carbon" | "economy"
    showDelta: true,
    paretoMode: "co2", // "co2" | "green" | "safety"
    pollTimer: 0,
  };

  const $ = (id) => document.getElementById(id);

  function tr(text) {
    if (window.PowerPlanI18n && typeof window.PowerPlanI18n.translate === "function") {
      return window.PowerPlanI18n.translate(text, window.PowerPlanI18n.currentLanguage());
    }
    return String(text ?? "");
  }

  function esc(val) {
    return String(val ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function num(val, fallback = 0) {
    const n = Number(val);
    return Number.isFinite(n) ? n : fallback;
  }

  function fmt(val, digits = 2) {
    if (val === null || val === undefined || val === "" || !Number.isFinite(Number(val))) return "—";
    const n = Number(val);
    if (Math.abs(n) >= 10000) return n.toLocaleString("en-US", { maximumFractionDigits: Math.min(digits, 1) });
    return Number(n.toFixed(digits)).toString();
  }

  function toast(msg, type = "info") {
    if (window.PowerPlanUI && typeof window.PowerPlanUI.toast === "function") {
      window.PowerPlanUI.toast(msg, type);
      return;
    }
    const el = $("kpiJobState");
    if (el) el.textContent = msg;
  }

  async function confirmDanger(title, message) {
    if (window.PowerPlanUI && typeof window.PowerPlanUI.confirm === "function") {
      return window.PowerPlanUI.confirm({ title, message, danger: true, confirmText: tr("确认删除") });
    }
    return window.confirm(`${title}\n${message}`);
  }

  async function promptText(title, defaultValue = "") {
    if (window.PowerPlanUI && typeof window.PowerPlanUI.prompt === "function") {
      return window.PowerPlanUI.prompt({ title, defaultValue });
    }
    return window.prompt(title, defaultValue);
  }

  async function apiJson(url, options = {}) {
    const resp = await fetch(url, {
      credentials: "same-origin",
      ...options,
      headers: {
        "Content-Type": "application/json",
        ...(options.headers || {}),
      },
    });
    const text = await resp.text();
    let data = {};
    try {
      data = text ? JSON.parse(text) : {};
    } catch (_) {
      data = { message: text };
    }
    if (!resp.ok) {
      throw new Error(data.message || data.error || `HTTP ${resp.status}`);
    }
    return data;
  }

  function chartColors() {
    const dark = window.PowerPlanUI?.isDarkTheme?.() ?? true;
    const cs = getComputedStyle(document.documentElement);
    const css = (k, fb) => cs.getPropertyValue(k).trim() || fb;
    const palette = dark
      ? ["#38BDF8", "#34D399", "#FBBF24", "#A78BFA", "#FB7185", "#2DD4BF", "#FB923C", "#94A3B8"]
      : ["#2563EB", "#0D9488", "#D97706", "#7C3AED", "#DC2626", "#0284C7", "#EA580C", "#64748B"];
    return {
      dark,
      series: palette,
      text: css("--text-primary", dark ? "#F1F7FF" : "#0F172A"),
      muted: css("--text-secondary", dark ? "#A5BCD8" : "#475569"),
      grid: css("--chart-grid", dark ? "rgba(165,216,255,0.12)" : "rgba(15,23,42,0.10)"),
      axis: css("--chart-axis", dark ? "rgba(165,216,255,0.32)" : "rgba(15,23,42,0.28)"),
      bg: css("--bg-surface-solid", dark ? "#101A36" : "#FFFFFF"),
      pillBg: css("--chart-tooltip-bg", dark ? "rgba(12,21,44,0.92)" : "rgba(255,255,255,0.95)"),
      pillBorder: css("--chart-tooltip-border", dark ? "rgba(103,232,249,0.35)" : "rgba(37,99,235,0.35)"),
      ok: css("--ok", dark ? "#5EEAD4" : "#0D9488"),
      danger: css("--danger", dark ? "#FDA4AF" : "#DC2626"),
      accent: css("--accent", dark ? "#67E8F9" : "#2563EB"),
    };
  }

  // ==================== 顶栏与基础数据加载 ====================

  async function initPage() {
    bindEvents();
    await loadSchemes();
    const urlParams = new URLSearchParams(window.location.search);
    const qScheme = urlParams.get("scheme");
    const qTab = urlParams.get("tab");
    if (qTab && ["bridge", "planning", "compare"].includes(qTab)) {
      switchTab(qTab);
    }
    if (qScheme && state.schemes.some((s) => s.name === qScheme)) {
      state.currentScheme = qScheme;
    } else if (state.schemes.length) {
      state.currentScheme = state.schemes[0].name;
    }
    if (state.currentScheme) {
      $("incSchemeSelect").value = state.currentScheme;
      await onSchemeChange();
    }
  }

  async function loadSchemes() {
    const data = await apiJson("/api/planning/schemes");
    state.schemes = Array.isArray(data.schemes) ? data.schemes : [];
    const sel = $("incSchemeSelect");
    const tplSel = $("bridgeTemplateScheme");
    const curVal = state.currentScheme || data.scene || "";
    sel.innerHTML = state.schemes
      .map((s) => `<option value="${esc(s.name)}">${esc(s.name)}</option>`)
      .join("");
    tplSel.innerHTML =
      `<option value="">${esc(tr("默认8760模板"))}</option>` +
      state.schemes.map((s) => `<option value="${esc(s.name)}">${esc(s.name)}</option>`).join("");
    if (curVal && state.schemes.some((s) => s.name === curVal)) {
      state.currentScheme = curVal;
      sel.value = curVal;
    }
  }

  async function onSchemeChange() {
    state.currentScheme = $("incSchemeSelect").value || "";
    $("kpiBaseScheme").textContent = state.currentScheme || "—";
    if (!state.currentScheme) return;
    $("bridgeStationName").value = state.currentScheme;
    $("bridgeBundleName").value = `${state.currentScheme}_op`;
    $("bridgeTargetScheme").value = `${state.currentScheme}_from_op`;
    if (state.schemes.some((s) => s.name === state.currentScheme)) {
      $("bridgeTemplateScheme").value = state.currentScheme;
    }

    await Promise.all([loadResultFiles(), loadBundles(), loadProjects()]);
  }

  async function loadResultFiles() {
    const sel = $("incResultSelect");
    sel.innerHTML = `<option value="">${esc(tr("自动识别存量"))}</option>`;
    try {
      const data = await apiJson(`/api/evaluation/results?scheme=${encodeURIComponent(state.currentScheme)}`);
      const files = Array.isArray(data.files) ? data.files : [];
      state.resultFiles = files;
      files.forEach((f) => {
        const fname = typeof f === "string" ? f : f.filename || f.name || "";
        if (!fname) return;
        const opt = document.createElement("option");
        opt.value = fname;
        opt.textContent = fname;
        sel.appendChild(opt);
      });
    } catch (_) {
      state.resultFiles = [];
    }
    await refreshBaselineSourceMeta();
  }

  async function refreshBaselineSourceMeta() {
    try {
      const q = new URLSearchParams({ scheme: state.currentScheme, result: state.selectedResult || "" });
      const info = await apiJson(`/api/incremental/baseline-devices?${q.toString()}`);
      $("incExistingSourceMeta").textContent = `${info.existing_source || "—"} · ${fmt(info.peak_load_kw, 1)} kW`;
    } catch (_) {
      $("incExistingSourceMeta").textContent = "—";
    }
  }

  // ==================== 规划 ↔ 运行模型互转 ====================

  async function loadBundles() {
    try {
      const data = await apiJson(`/api/bridge/bundles?scheme=${encodeURIComponent(state.currentScheme)}`);
      state.bundles = Array.isArray(data.bundles) ? data.bundles : [];
    } catch (_) {
      state.bundles = [];
    }
    $("incBundleCount").textContent = String(state.bundles.length);
    renderBundleList();
    if (state.bundles.length) {
      const keep = state.bundles.find((b) => b.bundle_name === state.currentBundleName);
      await selectBundle((keep || state.bundles[0]).bundle_name);
    } else {
      state.currentBundleName = "";
      state.currentBundle = null;
      renderBridgeWorkspace();
    }
  }

  function renderBundleList() {
    const host = $("incBundleList");
    if (!state.bundles.length) {
      host.innerHTML = `<div class="inc-empty">—</div>`;
      return;
    }
    host.innerHTML = state.bundles
      .map((b) => {
        const active = b.bundle_name === state.currentBundleName ? " active" : "";
        return `
          <div class="inc-list-item${active}" data-bundle-name="${esc(b.bundle_name)}" role="option" aria-selected="${Boolean(active)}">
            <div class="inc-list-item-main">
              <span class="inc-list-item-title">${esc(b.bundle_name)}</span>
              <span class="inc-list-item-sub">${b.device_instance_count || 0}台 · ${b.point_count || 0}点</span>
            </div>
            <button type="button" class="inc-item-del" data-del-bundle="${esc(b.bundle_name)}" title="${esc(tr("删除"))}">×</button>
          </div>
        `;
      })
      .join("");
  }

  async function selectBundle(bundleName) {
    state.currentBundleName = bundleName;
    state.bridgeSelectedDeviceIds = [];
    renderBundleList();
    try {
      const q = new URLSearchParams({ scheme: state.currentScheme, bundle: bundleName });
      state.currentBundle = await apiJson(`/api/bridge/bundle?${q.toString()}`);
    } catch (err) {
      state.currentBundle = null;
      toast(err.message, "error");
    }
    renderBridgeWorkspace();
  }

  async function generateOperationModel() {
    if (!state.currentScheme) return;
    try {
      const stationName = $("bridgeStationName").value.trim() || state.currentScheme;
      const bundleName = $("bridgeBundleName").value.trim() || `${state.currentScheme}_op`;
      const data = await apiJson("/api/bridge/planning-to-operation", {
        method: "POST",
        body: JSON.stringify({
          scheme: state.currentScheme,
          result_filename: state.selectedResult || "",
          station_name: stationName,
          bundle_name: bundleName,
        }),
      });
      state.currentBundle = data;
      state.currentBundleName = data.bundle_name;
      state.bridgeSelectedDeviceIds = [];
      toast(tr("已生成运行模型、拓扑图形与四遥点表"), "ok");
      await loadBundles();
    } catch (err) {
      toast(err.message, "error");
    }
  }

  function exportOperation(format) {
    if (!state.currentScheme || !state.currentBundleName) {
      toast(tr("请先生成或选择运行模型包"), "warn");
      return;
    }
    const q = new URLSearchParams({
      scheme: state.currentScheme,
      bundle: state.currentBundleName,
      format,
    });
    window.location.href = `/api/bridge/export?${q.toString()}`;
  }

  async function convertOperationToPlanning(extraBody = null) {
    const targetScheme = $("bridgeTargetScheme").value.trim();
    if (!targetScheme) {
      toast(tr("请输入目标规划方案名称"), "warn");
      return;
    }
    const body = {
      target_scheme: targetScheme,
      template_scheme: $("bridgeTemplateScheme").value || "",
      overwrite: $("bridgeOverwrite").checked,
      create_incremental_project: $("bridgeAutoInc").checked,
      ...(extraBody || {
        source_scheme: state.currentScheme,
        bundle_name: state.currentBundleName,
      }),
    };
    if (!extraBody && !state.currentBundleName) {
      toast(tr("请先选择或导入运行模型"), "warn");
      return;
    }
    try {
      const res = await apiJson("/api/bridge/operation-to-planning", {
        method: "POST",
        body: JSON.stringify(body),
      });
      toast(`${tr("已生成规划基础方案")}: ${res.scheme}`, "ok");
      await loadSchemes();
      state.currentScheme = res.scheme;
      $("incSchemeSelect").value = res.scheme;
      await onSchemeChange();
      if (res.incremental_project && res.incremental_project.id) {
        await selectProject(res.incremental_project.id);
        switchTab("planning");
      }
    } catch (err) {
      toast(err.message, "error");
    }
  }

  async function handleUploadExternalOperation(file) {
    if (!file) return;
    try {
      const text = await file.text();
      const stem = file.name.replace(/\.[^.]+$/, "");
      if (!$("bridgeTargetScheme").value.trim()) {
        $("bridgeTargetScheme").value = `${stem}_plan`;
      }
      const isCsv = file.name.toLowerCase().endsWith(".csv");
      const reqBody = isCsv
        ? { point_table_csv: text, station_name: stem }
        : { runtime_model: JSON.parse(text), station_name: stem };

      // 先调用预览接口展示解析出的设备台数与自动补齐项，确认后再生成规划基础方案
      const preview = await apiJson("/api/bridge/preview-import", {
        method: "POST",
        body: JSON.stringify(reqBody),
      });
      const rep = preview.conversion_report || {};
      const devLines = (rep.device_rows || [])
        .map((r) => `${r.device_type} ${r.name}: ${r.existing_count}台 (${fmt(r.total_existing_capacity, 1)} ${r.unit})`)
        .join("\n");
      const defaultsText = (rep.filled_defaults || []).length
        ? `\n自动补齐: ${(rep.filled_defaults || []).slice(0, 6).join(", ")}`
        : "";
      const summaryMsg = `${tr("已识别存量设备总计")} ${rep.total_existing_units || 0} 台：\n${devLines || "—"}${defaultsText}\n\n${tr("确认生成规划基础方案")}「${$("bridgeTargetScheme").value.trim()}」？`;
      const ok = window.PowerPlanUI?.confirm
        ? await window.PowerPlanUI.confirm({ title: tr("运行模型导入预览"), message: summaryMsg, confirmText: tr("确认导入") })
        : window.confirm(summaryMsg);
      if (!ok) return;
      await convertOperationToPlanning(reqBody);
    } catch (err) {
      toast(err.message, "error");
    }
  }

  function renderBridgeWorkspace() {
    const topoHost = $("bridgeTopologyHost");
    const sumMeta = $("bridgeSummaryMeta");
    const bundle = state.currentBundle;
    if (!bundle) {
      topoHost.innerHTML = `<div class="inc-empty">—</div>`;
      sumMeta.textContent = "—";
      $("bridgePointsHost").innerHTML = `<div class="inc-empty">—</div>`;
      return;
    }
    const s = bundle.summary || {};
    const sc = s.signal_counts || {};
    sumMeta.textContent = `${s.device_instance_count || 0}台 | YC:${sc.YC || 0} YX:${sc.YX || 0} YK:${sc.YK || 0} YT:${sc.YT || 0}`;
    topoHost.innerHTML = bundle.topology_svg || `<div class="inc-empty">—</div>`;

    // 绑定拓扑图节点点击联动点表
    topoHost.querySelectorAll(".topo-node").forEach((el) => {
      const ids = String(el.getAttribute("data-device-ids") || "")
        .split(",")
        .map((x) => x.trim())
        .filter(Boolean);
      const isSel = ids.length && ids.every((id) => state.bridgeSelectedDeviceIds.includes(id));
      el.classList.toggle("selected", isSel);
      el.addEventListener("click", () => {
        if (isSel) {
          state.bridgeSelectedDeviceIds = [];
        } else {
          state.bridgeSelectedDeviceIds = ids;
        }
        renderBridgeWorkspace();
      });
    });

    $("bridgeClearDevFilter").hidden = !state.bridgeSelectedDeviceIds.length;
    renderBridgeRightTable();
  }

  function renderBridgeRightTable() {
    const host = $("bridgePointsHost");
    const bundle = state.currentBundle;
    if (!bundle) {
      host.innerHTML = `<div class="inc-empty">—</div>`;
      return;
    }
    const q = ($("bridgePointSearch").value || "").trim().toLowerCase();
    const sigFilter = $("bridgeSignalFilter").value || "";
    const devFilter = state.bridgeSelectedDeviceIds;

    if (state.bridgeRightView === "devices") {
      const devs = (bundle.runtime_model?.devices || []).filter((d) => {
        if (devFilter.length && !devFilter.includes(d.device_id)) return false;
        if (!q) return true;
        return `${d.device_id} ${d.name} ${d.device_type} ${d.bus_id}`.toLowerCase().includes(q);
      });
      if (!devs.length) {
        host.innerHTML = `<div class="inc-empty">—</div>`;
        return;
      }
      host.innerHTML = `
        <table class="inc-table">
          <thead>
            <tr>
              <th>设备编号</th>
              <th>设备名称</th>
              <th>类型</th>
              <th>母线</th>
              <th class="num">额定容量</th>
              <th>单位</th>
              <th class="num">造价(万)</th>
              <th class="num">寿命(年)</th>
            </tr>
          </thead>
          <tbody>
            ${devs
              .map((d) => {
                const p = d.params || {};
                return `
                  <tr>
                    <td><code>${esc(d.device_id)}</code></td>
                    <td>${esc(d.name)}</td>
                    <td>${esc(d.device_type)}</td>
                    <td><code>${esc(d.bus_id)}</code></td>
                    <td class="num">${fmt(p.rated_capacity, 2)}</td>
                    <td>${esc(p.unit || "")}</td>
                    <td class="num">${fmt(p.cost, 2)}</td>
                    <td class="num">${fmt(p.design_life_years, 0)}</td>
                  </tr>
                `;
              })
              .join("")}
          </tbody>
        </table>
      `;
      return;
    }

    // 四遥点表
    const pts = (bundle.point_table || []).filter((p) => {
      if (sigFilter && p.signal_type !== sigFilter) return false;
      if (devFilter.length && !devFilter.includes(p.device_id)) return false;
      if (!q) return true;
      return `${p.point_id} ${p.device_id} ${p.device_name} ${p.signal_name} ${p.signal_code}`.toLowerCase().includes(q);
    });
    if (!pts.length) {
      host.innerHTML = `<div class="inc-empty">—</div>`;
      return;
    }
    host.innerHTML = `
      <table class="inc-table">
        <thead>
          <tr>
            <th>四遥</th>
            <th class="num">IOA</th>
            <th class="num">Modbus</th>
            <th>点号 (Point ID)</th>
            <th>设备</th>
            <th>测点名称</th>
            <th>单位</th>
            <th class="num">量程下限</th>
            <th class="num">量程上限</th>
            <th>读写</th>
          </tr>
        </thead>
        <tbody>
          ${pts
            .map(
              (p) => `
              <tr>
                <td><span class="inc-sig-badge inc-sig-${esc(p.signal_type)}">${esc(p.signal_type)}</span></td>
                <td class="num">${esc(p.ioa)}</td>
                <td class="num">${esc(p.modbus_addr)}</td>
                <td><code>${esc(p.point_id)}</code></td>
                <td>${esc(p.device_name)}</td>
                <td>${esc(p.signal_name)}</td>
                <td>${esc(p.unit || "—")}</td>
                <td class="num">${p.min_val === "" ? "—" : esc(p.min_val)}</td>
                <td class="num">${p.max_val === "" ? "—" : esc(p.max_val)}</td>
                <td>${esc(p.rw)}</td>
              </tr>
            `
            )
            .join("")}
        </tbody>
      </table>
    `;
  }

  // ==================== 增量规划项目管理与求解 ====================

  async function loadProjects() {
    try {
      const data = await apiJson(`/api/incremental/projects?scheme=${encodeURIComponent(state.currentScheme)}`);
      state.projects = Array.isArray(data.projects) ? data.projects : [];
    } catch (_) {
      state.projects = [];
    }
    if (!state.projects.length && state.currentScheme) {
      // 首次进入自动创建一个默认增量规划项目，避免空屏
      try {
        const created = await apiJson("/api/incremental/projects", {
          method: "POST",
          body: JSON.stringify({
            base_scheme: state.currentScheme,
            base_result: state.selectedResult || "",
            name: `${state.currentScheme} 增量规划`,
          }),
        });
        state.projectView = created;
        state.currentProjectId = created.project?.id || "";
        const listRes = await apiJson(`/api/incremental/projects?scheme=${encodeURIComponent(state.currentScheme)}`);
        state.projects = Array.isArray(listRes.projects) ? listRes.projects : [];
      } catch (err) {
        toast(err.message, "error");
      }
    }
    renderProjectList();
    if (state.projects.length) {
      const keep = state.projects.find((p) => p.id === state.currentProjectId);
      await selectProject((keep || state.projects[0]).id);
    } else {
      state.currentProjectId = "";
      state.projectView = null;
      renderAllProjectViews();
    }
  }

  function renderProjectList() {
    const host = $("incProjectList");
    if (!state.projects.length) {
      host.innerHTML = `<div class="inc-empty">—</div>`;
      return;
    }
    host.innerHTML = state.projects
      .map((p) => {
        const active = p.id === state.currentProjectId ? " active" : "";
        const tag = p.has_baseline ? `${p.variant_count}方案` : "待算基准";
        return `
          <div class="inc-list-item${active}" data-project-id="${esc(p.id)}" role="option" aria-selected="${Boolean(active)}">
            <div class="inc-list-item-main">
              <span class="inc-list-item-title">${esc(p.name)}</span>
              <span class="inc-list-item-sub">${esc(tag)}</span>
            </div>
            <button type="button" class="inc-item-del" data-del-project="${esc(p.id)}" title="${esc(tr("删除"))}">×</button>
          </div>
        `;
      })
      .join("");
  }

  async function selectProject(projectId) {
    state.currentProjectId = projectId;
    renderProjectList();
    try {
      const q = new URLSearchParams({ scheme: state.currentScheme, project_id: projectId });
      state.projectView = await apiJson(`/api/incremental/project?${q.toString()}`);
      syncDraftFromProjectView();
      renderAllProjectViews();
      if (state.projectView?.job?.running) {
        startJobPolling();
      }
    } catch (err) {
      toast(err.message, "error");
    }
  }

  function setConfigDirty(flag) {
    state.configDirty = Boolean(flag);
    const tag = $("incConfigDirtyTag");
    if (tag) tag.hidden = !state.configDirty;
  }

  function syncDraftFromProjectView() {
    const proj = state.projectView?.project;
    setConfigDirty(false);
    if (!proj) {
      state.draftDevices = [];
      state.draftVariants = {};
      return;
    }
    state.draftDevices = (proj.devices || []).map((d) => ({ ...d }));
    state.draftVariants = {};
    (proj.variants || []).forEach((v) => {
      state.draftVariants[v.id] = {
        id: v.id,
        name: v.name,
        kind: v.kind || "manual",
        status: v.status || "pending",
        add_quantities: { ...(v.add_quantities || {}) },
        dirty: false,
      };
    });
    // 填充快捷预设方案下拉
    const presetSel = $("incPresetSelect");
    if (presetSel) {
      const presets = state.projectView?.presets || [];
      presetSel.innerHTML =
        `<option value="">${esc(tr("+ 快捷预设方案..."))}</option>` +
        presets.map((p) => `<option value="${esc(p.preset_id)}">${esc(p.name)}</option>`).join("");
    }
  }

  async function createNewProject() {
    if (!state.currentScheme) return;
    const name = await promptText(tr("新建增量规划项目"), `${state.currentScheme}_增量_${state.projects.length + 1}`);
    if (!name || !name.trim()) return;
    try {
      const res = await apiJson("/api/incremental/projects", {
        method: "POST",
        body: JSON.stringify({
          base_scheme: state.currentScheme,
          base_result: state.selectedResult || "",
          name: name.trim(),
        }),
      });
      state.currentProjectId = res.project.id;
      await loadProjects();
      toast(tr("已创建增量规划项目"), "ok");
    } catch (err) {
      toast(err.message, "error");
    }
  }

  function collectScenarioFromForm() {
    return {
      load_scale: num($("scLoadScale").value, 1.0),
      green_power_ratio_lower_pct: num($("scGreenPct").value, 0.0),
      diesel_price: num($("scDieselPrice").value, 0.0),
      carbon_factor_t_per_ton: num($("scCarbonFactor").value, 3.15),
      reliability_years: Math.max(5, Math.round(num($("scRelYears").value, 20))),
      frequency_security_constraint_enabled: $("scFreqEnabled").checked,
      run_reliability: $("scRunRel").checked,
    };
  }

  async function saveCurrentProjectConfig(silent = false) {
    const proj = state.projectView?.project;
    if (!proj) return false;
    const payload = {
      id: proj.id,
      name: $("incProjectName").value.trim() || proj.name,
      base_scheme: state.currentScheme,
      base_result: state.selectedResult || proj.base_result || "",
      devices: state.draftDevices,
      scenario: collectScenarioFromForm(),
    };
    const res = await apiJson("/api/incremental/projects", {
      method: "POST",
      body: JSON.stringify(payload),
    });
    state.projectView = res;
    syncDraftFromProjectView();
    renderAllProjectViews();
    if (!silent) toast(tr("增量配置已保存"), "ok");
    return true;
  }

  async function triggerJob(endpoint, body, label) {
    if (!state.currentProjectId) return;
    try {
      await saveCurrentProjectConfig(true);
      const res = await apiJson(endpoint, {
        method: "POST",
        body: JSON.stringify({ scheme: state.currentScheme, project_id: state.currentProjectId, ...body }),
      });
      if (res.job) {
        updateJobUi(res.job);
        startJobPolling();
      }
      toast(`${label}...`, "info");
    } catch (err) {
      toast(err.message, "error");
    }
  }

  function startJobPolling() {
    if (state.pollTimer) clearInterval(state.pollTimer);
    state.pollTimer = window.setInterval(async () => {
      if (!state.currentScheme || !state.currentProjectId) return;
      try {
        const q = new URLSearchParams({ scheme: state.currentScheme, project_id: state.currentProjectId });
        const data = await apiJson(`/api/incremental/job-status?${q.toString()}`);
        const job = data.job || {};
        updateJobUi(job);
        if (!job.running) {
          clearInterval(state.pollTimer);
          state.pollTimer = 0;
          await selectProject(state.currentProjectId);
          if (job.status === "failed") {
            toast(job.error || tr("任务执行失败"), "error");
          } else if (job.status === "completed") {
            toast(job.message || tr("计算完成"), "ok");
          }
        }
      } catch (_) {
        clearInterval(state.pollTimer);
        state.pollTimer = 0;
      }
    }, 1000);
  }

  function updateJobUi(job) {
    const bar = $("incJobBar");
    const kpi = $("kpiJobState");
    if (!job || job.status === "idle") {
      bar.hidden = true;
      kpi.textContent = tr("就绪");
      return;
    }
    if (job.running) {
      bar.hidden = false;
      $("incJobMessage").textContent = job.message || job.action || tr("计算中");
      $("incJobFill").style.width = `${Math.max(4, Math.min(100, job.progress || 0))}%`;
      $("incJobPct").textContent = `${job.progress || 0}%`;
      kpi.textContent = `${job.progress || 0}%`;
    } else if (job.status === "completed") {
      bar.hidden = true;
      kpi.textContent = tr("已完成");
    } else if (job.status === "failed") {
      bar.hidden = true;
      kpi.textContent = tr("失败");
    }
  }

  // ==================== 人工增量方案增删改与评估 ====================

  async function createManualVariant(fromOptimal = false) {
    if (!state.currentProjectId) return;
    const defaultAdds = {};
    const optVar = (state.projectView?.project?.variants || []).find((v) => v.id === "optimal");
    state.draftDevices.forEach((d) => {
      defaultAdds[d.id] = fromOptimal && optVar ? num(optVar.add_quantities?.[d.id], 0) : 0;
    });
    const idx = (state.projectView?.project?.variants || []).length + 1;
    const name = await promptText(
      tr(fromOptimal ? "复制最优解并新建人工方案" : "新建人工增量方案"),
      fromOptimal ? `人工微调方案${idx}` : `人工方案${idx}`
    );
    if (!name || !name.trim()) return;
    try {
      const res = await apiJson("/api/incremental/variants", {
        method: "POST",
        body: JSON.stringify({
          scheme: state.currentScheme,
          project_id: state.currentProjectId,
          name: name.trim(),
          kind: "manual",
          add_quantities: defaultAdds,
        }),
      });
      state.projectView = res;
      syncDraftFromProjectView();
      renderAllProjectViews();
      toast(tr("已新建人工增量方案，可直接在表中修改新增台数"), "ok");
    } catch (err) {
      toast(err.message, "error");
    }
  }

  async function saveVariantDraft(variantId, silent = false) {
    const draft = state.draftVariants[variantId];
    if (!draft) return;
    const res = await apiJson("/api/incremental/variants", {
      method: "POST",
      body: JSON.stringify({
        scheme: state.currentScheme,
        project_id: state.currentProjectId,
        variant_id: variantId,
        name: draft.name,
        kind: draft.kind,
        add_quantities: draft.add_quantities,
      }),
    });
    state.projectView = res;
    syncDraftFromProjectView();
    renderAllProjectViews();
    if (!silent) toast(`${draft.name} ${tr("已保存")}`, "ok");
  }

  async function saveAllDirtyVariants() {
    for (const vid of Object.keys(state.draftVariants)) {
      if (state.draftVariants[vid].dirty) {
        await saveVariantDraft(vid, true);
      }
    }
  }

  async function evaluateVariant(variantId) {
    try {
      if (state.draftVariants[variantId]?.dirty) {
        await saveVariantDraft(variantId, true);
      }
      await triggerJob("/api/incremental/run-evaluate", { variant_id: variantId }, tr("正在评估增量方案"));
    } catch (err) {
      toast(err.message, "error");
    }
  }

  async function evaluateAllVariants(onlyStale = true) {
    try {
      await saveAllDirtyVariants();
      await triggerJob(
        "/api/incremental/run-evaluate",
        { all: true, only_stale: onlyStale },
        tr(onlyStale ? "正在智能评估待算/已改方案" : "正在全量重算全部增量方案")
      );
    } catch (err) {
      toast(err.message, "error");
    }
  }

  async function addPresetVariant(presetId) {
    const preset = (state.projectView?.presets || []).find((p) => p.preset_id === presetId);
    if (!preset || !state.currentProjectId) return;
    try {
      const res = await apiJson("/api/incremental/variants", {
        method: "POST",
        body: JSON.stringify({
          scheme: state.currentScheme,
          project_id: state.currentProjectId,
          name: preset.name,
          kind: "manual",
          note: preset.note || "",
          add_quantities: preset.add_quantities || {},
        }),
      });
      state.projectView = res;
      syncDraftFromProjectView();
      renderAllProjectViews();
      toast(`${tr("已添加预设方案")}: ${preset.name}`, "ok");
    } catch (err) {
      toast(err.message, "error");
    }
  }

  async function renameVariant(variantId) {
    const draft = state.draftVariants[variantId];
    if (!draft) return;
    const newName = await promptText(tr("重命名增量方案"), draft.name);
    if (!newName || !newName.trim() || newName.trim() === draft.name) return;
    draft.name = newName.trim();
    try {
      await saveVariantDraft(variantId, false);
    } catch (err) {
      toast(err.message, "error");
    }
  }

  async function exportVariantToOperation(variantId) {
    try {
      if (state.draftVariants[variantId]?.dirty) {
        await saveVariantDraft(variantId, true);
      }
      const data = await apiJson("/api/incremental/variant-to-operation", {
        method: "POST",
        body: JSON.stringify({
          scheme: state.currentScheme,
          project_id: state.currentProjectId,
          variant_id: variantId,
        }),
      });
      state.currentBundle = data;
      state.currentBundleName = data.bundle_name;
      state.bridgeSelectedDeviceIds = [];
      await loadBundles();
      switchTab("bridge");
      toast(`${tr("已生成扩建后运行模型、拓扑图与点表")}: ${data.bundle_name}`, "ok");
    } catch (err) {
      toast(err.message, "error");
    }
  }

  async function materializeVariantAsScheme(variantId) {
    const draft = state.draftVariants[variantId];
    const defaultTarget = `${state.currentScheme}_${variantId}`;
    const targetName = await promptText(tr("固化为正式规划方案"), defaultTarget);
    if (!targetName || !targetName.trim()) return;
    try {
      if (draft?.dirty) {
        await saveVariantDraft(variantId, true);
      }
      const res = await apiJson("/api/incremental/variant-to-scheme", {
        method: "POST",
        body: JSON.stringify({
          scheme: state.currentScheme,
          project_id: state.currentProjectId,
          variant_id: variantId,
          target_scheme: targetName.trim(),
          overwrite: false,
        }),
      });
      await loadSchemes();
      toast(`${tr("已固化为正式规划方案")}: ${res.scheme}`, "ok");
    } catch (err) {
      toast(err.message, "error");
    }
  }

  // ==================== 渲染：KPI 条、增量规划页、三维对比页 ====================

  function renderAllProjectViews() {
    renderKpiStrip();
    renderPlanningTab();
    renderCompareTab();
    updateJobUi(state.projectView?.job);
  }

  function renderKpiStrip() {
    const analysis = state.projectView?.analysis;
    const strip = analysis?.kpi_strip || {};
    $("kpiBaseScheme").textContent = state.currentScheme || "—";
    $("kpiBaseLcoe").textContent = fmt(strip.base_lcoe, 3);
    $("kpiBestLcoe").textContent = fmt(strip.best_lcoe, 3);
    $("kpiBestCo2").textContent = fmt(strip.best_co2_reduction_tons, 1);
    $("kpiBestPayback").textContent = fmt(strip.best_payback_years, 2);
    $("kpiVariantCount").textContent = String(analysis?.variant_count ?? 0);
  }

  function renderPlanningTab() {
    const proj = state.projectView?.project;
    if (!proj) {
      $("incDeviceTableHost").innerHTML = `<div class="inc-empty">—</div>`;
      $("incOptCompareHost").innerHTML = `<div class="inc-empty">—</div>`;
      return;
    }
    const sc = proj.scenario || {};
    $("incProjectName").value = proj.name || "";
    $("scLoadScale").value = sc.load_scale ?? 1.0;
    $("scGreenPct").value = sc.green_power_ratio_lower_pct ?? 0;
    $("scDieselPrice").value = sc.diesel_price ?? 0;
    $("scCarbonFactor").value = sc.carbon_factor_t_per_ton ?? 3.15;
    $("scRelYears").value = sc.reliability_years ?? 20;
    $("scFreqEnabled").checked = Boolean(sc.frequency_security_constraint_enabled);
    $("scRunRel").checked = sc.run_reliability !== false;

    const optEval = state.projectView?.variant_evals?.optimal;
    const optDeltaById = {};
    (optEval?.equipment_deltas || []).forEach((d) => {
      optDeltaById[d.id] = d;
    });

    const totalExistUnits = state.draftDevices.reduce((s, d) => s + num(d.existing_qty, 0), 0);
    const totalOptAdd = Object.values(optDeltaById).reduce((s, d) => s + num(d.add_qty, 0), 0);
    $("incDeviceSummaryMeta").textContent = `存量 ${totalExistUnits} 台 · 最优新增 +${totalOptAdd} 台`;

    $("incDeviceTableHost").innerHTML = `
      <table class="inc-table">
        <thead>
          <tr>
            <th>设备类型</th>
            <th>型号名称</th>
            <th class="num">单台容量</th>
            <th>单位</th>
            <th class="num">单价(万)</th>
            <th class="num">存量台数</th>
            <th class="num">扩建下限</th>
            <th class="num">扩建上限</th>
            <th class="num">最优新增</th>
            <th class="num">扩建后总容量</th>
            <th class="num">新增投资(万)</th>
          </tr>
        </thead>
        <tbody>
          ${state.draftDevices
            .map((d, idx) => {
              const od = optDeltaById[d.id];
              const addQty = od ? od.add_qty : null;
              const finalCap = od ? od.final_capacity : num(d.existing_qty) * num(d.unit_capacity);
              const incCapex = od ? od.incremental_capex : null;
              return `
                <tr>
                  <td>${esc(d.device_type)}</td>
                  <td>${esc(d.name)}</td>
                  <td class="num">${fmt(d.unit_capacity, 1)}</td>
                  <td>${esc(d.unit)}</td>
                  <td class="num">${fmt(d.cost, 2)}</td>
                  <td class="inc-cell-input"><input type="number" min="0" step="1" data-dev-idx="${idx}" data-dev-field="existing_qty" value="${num(d.existing_qty, 0)}"></td>
                  <td class="inc-cell-input"><input type="number" min="0" step="1" data-dev-idx="${idx}" data-dev-field="add_lower" value="${num(d.add_lower, 0)}"></td>
                  <td class="inc-cell-input"><input type="number" min="0" step="1" data-dev-idx="${idx}" data-dev-field="add_upper" value="${num(d.add_upper, 10)}"></td>
                  <td class="num">${addQty === null ? "—" : addQty > 0 ? `<span class="inc-delta-tag inc-delta-good">+${addQty}</span>` : "0"}</td>
                  <td class="num">${fmt(finalCap, 1)}</td>
                  <td class="num">${incCapex === null ? "—" : fmt(incCapex, 2)}</td>
                </tr>
              `;
            })
            .join("")}
        </tbody>
      </table>
    `;

    // 右侧：增量规划最优解 vs 现状系统快捷对比表
    const analysis = state.projectView?.analysis;
    const cols = analysis?.columns || [];
    const baseCol = cols.find((c) => c.id === "baseline");
    const optCol = cols.find((c) => c.id === "optimal" && c.metrics);
    if (!baseCol && !optCol) {
      $("incOptMeta").textContent = "—";
      $("incOptCompareHost").innerHTML = `<div class="inc-empty">—</div>`;
      return;
    }
    $("incOptMeta").textContent = optCol ? `新增投资 ${fmt(optCol.metrics.incremental_capex, 2)} 万元` : "仅现状基准";

    const keyRows = [];
    const dimTables = analysis?.dimension_tables || {};
    [
      ["economy", "incremental_capex"],
      ["economy", "annual_diesel_cost"],
      ["economy", "annual_fuel_saving"],
      ["economy", "incremental_annual_total_cost"],
      ["economy", "lcoe"],
      ["economy", "static_payback_years"],
      ["low_carbon", "green_ratio_pct"],
      ["low_carbon", "annual_co2_tons"],
      ["low_carbon", "co2_reduction_tons"],
      ["low_carbon", "curtail_rate_pct"],
      ["safety", "freq_min_hz"],
      ["safety", "freq_risk_hours"],
      ["safety", "reliability_pct"],
      ["safety", "n1_pass_rate_pct"],
    ].forEach(([dim, key]) => {
      const hit = (dimTables[dim] || []).find((r) => r.key === key);
      if (hit) keyRows.push(hit);
    });

    $("incOptCompareHost").innerHTML = `
      <table class="inc-table">
        <thead>
          <tr>
            <th>核心指标</th>
            <th class="num">现状系统</th>
            <th class="num">增量最优</th>
            <th class="num">变化 Δ / %</th>
          </tr>
        </thead>
        <tbody>
          ${keyRows
            .map((r) => {
              const bc = r.cells?.baseline;
              const oc = r.cells?.optimal;
              return `
                <tr>
                  <td>${esc(r.label)} <span style="color:var(--text-muted)">(${esc(r.unit)})</span></td>
                  <td class="num">${fmt(bc?.value, 3)}</td>
                  <td class="num">${fmt(oc?.value, 3)}</td>
                  <td class="num">${renderDeltaBadge(oc)}</td>
                </tr>
              `;
            })
            .join("")}
        </tbody>
      </table>
    `;
  }

  function renderDeltaBadge(cell) {
    if (!cell || cell.delta === null || cell.delta === undefined) return "—";
    const d = Number(cell.delta);
    const sign = d > 0 ? "+" : "";
    const pctStr = cell.pct !== null && cell.pct !== undefined ? ` (${sign}${fmt(cell.pct, 1)}%)` : "";
    const cls = cell.better === true ? "inc-delta-good" : cell.better === false ? "inc-delta-bad" : "inc-delta-flat";
    return `<span class="inc-delta-tag ${cls}">${sign}${fmt(d, 2)}${pctStr}</span>`;
  }

  function renderCompareTab() {
    renderVariantMatrix();
    render3dComparisonTable();
    renderCompareCharts();
  }

  function renderVariantMatrix() {
    const host = $("incVariantMatrixHost");
    const variants = Object.values(state.draftVariants);
    if (!state.draftDevices.length || !variants.length) {
      $("incVariantMatrixMeta").textContent = `${variants.length} 方案`;
      host.innerHTML = `<div class="inc-empty">—</div>`;
      return;
    }
    $("incVariantMatrixMeta").textContent = `${variants.length} 个候选增量方案 · 表内直接修改 Δq`;

    // 计算每个方案的实时新增投资
    const capexByVar = {};
    variants.forEach((v) => {
      let sumCapex = 0;
      state.draftDevices.forEach((d) => {
        sumCapex += num(v.add_quantities?.[d.id], 0) * num(d.cost, 0);
      });
      capexByVar[v.id] = sumCapex;
    });

    host.innerHTML = `
      <table class="inc-table">
        <thead>
          <tr>
            <th>设备类型 / 型号</th>
            <th class="num">存量</th>
            <th class="num">单台</th>
            ${variants
              .map((v) => {
                const stCls = v.status === "completed" && !v.dirty ? "inc-status-ok" : "inc-status-pending";
                const stTxt = v.dirty ? "已改" : v.status === "completed" ? "已评" : "待算";
                return `
                  <th>
                    <div class="inc-col-head-wrap">
                      <span data-rename-var="${esc(v.id)}" style="cursor:pointer;" title="${esc(tr("点击重命名"))}">${esc(v.name)} <span class="inc-status-pill ${stCls}">${stTxt}</span></span>
                      <span class="inc-col-actions">
                        <button type="button" class="inc-col-btn" data-eval-var="${esc(v.id)}" title="${esc(tr("评估该增量方案"))}">评估</button>
                        <button type="button" class="inc-col-btn" data-op-var="${esc(v.id)}" title="${esc(tr("生成扩建后运行模型、图形与点表"))}">→运行</button>
                        <button type="button" class="inc-col-btn" data-scheme-var="${esc(v.id)}" title="${esc(tr("固化为正式规划方案"))}">存方案</button>
                        <button type="button" class="inc-col-btn danger" data-del-var="${esc(v.id)}" title="${esc(tr("删除"))}">×</button>
                      </span>
                    </div>
                  </th>
                `;
              })
              .join("")}
          </tr>
        </thead>
        <tbody>
          ${state.draftDevices
            .map(
              (d) => `
              <tr>
                <td>${esc(d.device_type)} · ${esc(d.name)}</td>
                <td class="num">${num(d.existing_qty, 0)}</td>
                <td class="num">${fmt(d.unit_capacity, 0)} ${esc(d.unit)}</td>
                ${variants
                  .map(
                    (v) => `
                    <td class="inc-cell-input">
                      <input type="number" min="0" step="1" data-var-id="${esc(v.id)}" data-var-dev="${esc(d.id)}" value="${num(v.add_quantities?.[d.id], 0)}">
                    </td>
                  `
                  )
                  .join("")}
              </tr>
            `
            )
            .join("")}
          <tr class="inc-dim-row">
            <td colspan="3">预计新增一次性总投资 ΔCAPEX (万元)</td>
            ${variants.map((v) => `<td class="num" data-var-capex="${esc(v.id)}">${fmt(capexByVar[v.id], 2)}</td>`).join("")}
          </tr>
        </tbody>
      </table>
    `;
  }

  function render3dComparisonTable() {
    const host = $("inc3dTableView");
    const analysis = state.projectView?.analysis;
    const cols = analysis?.columns || [];
    if (!cols.length) {
      $("incAnalysisMeta").textContent = "—";
      host.innerHTML = `<div class="inc-empty">—</div>`;
      return;
    }
    $("incAnalysisMeta").textContent = `已评估 ${analysis.evaluated_count}/${analysis.variant_count} 增量方案`;

    const dims =
      state.compareDimFilter === "all"
        ? [
            { key: "safety", label: "一、安全性维度（频率安全 & 供电可靠性）" },
            { key: "low_carbon", label: "二、低碳性维度（绿电消纳 & 碳排放削减）" },
            { key: "economy", label: "三、经济性维度（新增投资、年成本与回收期）" },
          ]
        : [
            {
              key: state.compareDimFilter,
              label:
                state.compareDimFilter === "safety"
                  ? "安全性维度"
                  : state.compareDimFilter === "low_carbon"
                  ? "低碳性维度"
                  : "经济性维度",
            },
          ];

    const dimTables = analysis.dimension_tables || {};
    const bodyHtml = dims
      .map((dim) => {
        const rows = dimTables[dim.key] || [];
        return (
          `<tr class="inc-dim-row"><td colspan="${cols.length + 2}">${esc(tr(dim.label))}</td></tr>` +
          rows
            .map(
              (r) => `
              <tr>
                <td>${esc(r.label)}</td>
                <td>${esc(r.unit || "—")}</td>
                ${cols
                  .map((c) => {
                    const cell = r.cells?.[c.id];
                    const valStr = fmt(cell?.value, 3);
                    const deltaHtml = state.showDelta && c.id !== "baseline" ? renderDeltaBadge(cell) : "";
                    return `<td class="num">${valStr}${deltaHtml !== "—" ? deltaHtml : ""}</td>`;
                  })
                  .join("")}
              </tr>
            `
            )
            .join("")
        );
      })
      .join("");

    // 追加综合三维评分行
    const scoreRow = `
      <tr class="inc-dim-row"><td colspan="${cols.length + 2}">${esc(tr("四、综合三维归一化评分（0-100）"))}</td></tr>
      <tr>
        <td>综合评分 (安全 / 低碳 / 经济)</td>
        <td>分</td>
        ${cols
          .map((c) => {
            const sc = c.scores;
            if (!sc) return `<td class="num">—</td>`;
            return `<td class="num"><strong>${fmt(sc.overall, 1)}</strong> <span style="color:var(--text-muted)">(${fmt(sc.safety, 0)}/${fmt(sc.low_carbon, 0)}/${fmt(sc.economy, 0)})</span></td>`;
          })
          .join("")}
      </tr>
    `;

    host.innerHTML = `
      <table class="inc-table">
        <thead>
          <tr>
            <th>指标名称</th>
            <th>单位</th>
            ${cols.map((c) => `<th class="num">${esc(c.name)}</th>`).join("")}
          </tr>
        </thead>
        <tbody>${bodyHtml}${scoreRow}</tbody>
      </table>
    `;
  }

  // ==================== Canvas 2D 主题自适应图表 ====================

  function prepareCanvas(canvas) {
    if (!canvas) return null;
    const rect = canvas.getBoundingClientRect();
    if (rect.width < 20 || rect.height < 20) return null;
    const dpr = Math.min(window.devicePixelRatio || 1, 2);
    canvas.width = Math.round(rect.width * dpr);
    canvas.height = Math.round(rect.height * dpr);
    const ctx = canvas.getContext("2d");
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, rect.width, rect.height);
    return { ctx, w: rect.width, h: rect.height };
  }

  function renderCompareCharts() {
    if (state.activeTab !== "compare") return;
    if (state.compareView === "charts") {
      drawRadarChart();
      drawParetoChart();
    } else if (state.compareView === "capacity") {
      drawAddedCapacityChart();
      drawCostBarChart();
    }
  }

  function drawRadarChart() {
    const prep = prepareCanvas($("incRadarCanvas"));
    if (!prep) return;
    const { ctx, w, h } = prep;
    const pal = chartColors();
    const cols = (state.projectView?.analysis?.columns || []).filter((c) => c.scores);
    if (!cols.length) {
      ctx.fillStyle = pal.muted;
      ctx.font = "12px Inter, sans-serif";
      ctx.textAlign = "center";
      ctx.fillText("—", w / 2, h / 2);
      return;
    }

    const axes = [
      { key: "safety", label: tr("安全性") },
      { key: "low_carbon", label: tr("低碳性") },
      { key: "economy", label: tr("经济性") },
    ];
    const cx = w * 0.42;
    const cy = h * 0.56;
    const radius = Math.max(40, Math.min(w * 0.32, h * 0.36));

    // 同心网格
    for (let ring = 1; ring <= 4; ring++) {
      const r = (radius * ring) / 4;
      ctx.beginPath();
      axes.forEach((_, i) => {
        const ang = -Math.PI / 2 + (i * Math.PI * 2) / axes.length;
        const px = cx + r * Math.cos(ang);
        const py = cy + r * Math.sin(ang);
        if (i === 0) ctx.moveTo(px, py);
        else ctx.lineTo(px, py);
      });
      ctx.closePath();
      ctx.strokeStyle = pal.grid;
      ctx.lineWidth = 1;
      ctx.stroke();
    }

    // 轴线与标题
    ctx.font = "600 12px Inter, Microsoft YaHei, sans-serif";
    ctx.fillStyle = pal.text;
    axes.forEach((ax, i) => {
      const ang = -Math.PI / 2 + (i * Math.PI * 2) / axes.length;
      const x2 = cx + radius * Math.cos(ang);
      const y2 = cy + radius * Math.sin(ang);
      ctx.beginPath();
      ctx.moveTo(cx, cy);
      ctx.lineTo(x2, y2);
      ctx.strokeStyle = pal.axis;
      ctx.stroke();

      const lx = cx + (radius + 18) * Math.cos(ang);
      const ly = cy + (radius + 18) * Math.sin(ang);
      ctx.textAlign = Math.abs(Math.cos(ang)) < 0.2 ? "center" : Math.cos(ang) > 0 ? "left" : "right";
      ctx.textBaseline = "middle";
      ctx.fillText(ax.label, lx, ly);
    });

    // 多边形轮廓
    cols.forEach((c, idx) => {
      const color = pal.series[idx % pal.series.length];
      ctx.beginPath();
      axes.forEach((ax, i) => {
        const score = Math.max(0, Math.min(100, num(c.scores?.[ax.key], 50)));
        const r = (radius * score) / 100;
        const ang = -Math.PI / 2 + (i * Math.PI * 2) / axes.length;
        const px = cx + r * Math.cos(ang);
        const py = cy + r * Math.sin(ang);
        if (i === 0) ctx.moveTo(px, py);
        else ctx.lineTo(px, py);
      });
      ctx.closePath();
      ctx.fillStyle = `${color}28`;
      ctx.fill();
      ctx.strokeStyle = color;
      ctx.lineWidth = c.id === "baseline" ? 1.8 : 2.4;
      if (c.id === "baseline") ctx.setLineDash([5, 3]);
      else ctx.setLineDash([]);
      ctx.stroke();
      ctx.setLineDash([]);
    });

    // 右侧图例
    const lx = Math.max(cx + radius + 36, w * 0.68);
    let ly = 24;
    ctx.font = "11.5px Inter, Microsoft YaHei, sans-serif";
    ctx.textAlign = "left";
    cols.forEach((c, idx) => {
      const color = pal.series[idx % pal.series.length];
      ctx.fillStyle = color;
      ctx.fillRect(lx, ly - 5, 10, 10);
      ctx.fillStyle = pal.text;
      ctx.fillText(`${c.name} (${fmt(c.scores?.overall, 1)})`, lx + 15, ly);
      ly += 20;
    });
  }

  function drawParetoChart() {
    const prep = prepareCanvas($("incParetoCanvas"));
    if (!prep) return;
    const { ctx, w, h } = prep;
    const pal = chartColors();
    const pts = state.projectView?.analysis?.pareto_points || [];
    if (!pts.length) {
      ctx.fillStyle = pal.muted;
      ctx.font = "12px Inter, sans-serif";
      ctx.textAlign = "center";
      ctx.fillText("—", w / 2, h / 2);
      return;
    }

    const mode = state.paretoMode;
    const xKey = mode === "co2" ? "incremental_capex" : "lcoe";
    const yKey = mode === "co2" ? "co2_reduction_tons" : mode === "green" ? "green_ratio_pct" : "reliability_pct";
    const xLabel = mode === "co2" ? "新增投资 (万元)" : "LCOE (元/kWh)";
    const yLabel = mode === "co2" ? "年减碳量 (tCO2)" : mode === "green" ? "绿电占比 (%)" : "供电可靠率 (%)";

    const valid = pts.filter((p) => p[xKey] !== null && p[xKey] !== undefined && p[yKey] !== null && p[yKey] !== undefined);
    if (!valid.length) {
      ctx.fillStyle = pal.muted;
      ctx.font = "12px Inter, sans-serif";
      ctx.textAlign = "center";
      ctx.fillText("—", w / 2, h / 2);
      return;
    }

    const pad = { l: 54, r: 24, t: 22, b: 36 };
    const pw = Math.max(40, w - pad.l - pad.r);
    const ph = Math.max(40, h - pad.t - pad.b);

    let xMin = Math.min(...valid.map((p) => num(p[xKey])));
    let xMax = Math.max(...valid.map((p) => num(p[xKey])));
    let yMin = Math.min(...valid.map((p) => num(p[yKey])));
    let yMax = Math.max(...valid.map((p) => num(p[yKey])));
    const xSpan = Math.max(1e-3, xMax - xMin);
    const ySpan = Math.max(1e-3, yMax - yMin);
    xMin -= xSpan * 0.12;
    xMax += xSpan * 0.12;
    yMin -= ySpan * 0.12;
    yMax += ySpan * 0.12;

    const toX = (v) => pad.l + ((v - xMin) / (xMax - xMin)) * pw;
    const toY = (v) => pad.t + ph - ((v - yMin) / (yMax - yMin)) * ph;

    // 网格与坐标轴
    ctx.strokeStyle = pal.grid;
    ctx.lineWidth = 1;
    for (let i = 0; i <= 4; i++) {
      const gy = pad.t + (ph * i) / 4;
      ctx.beginPath();
      ctx.moveTo(pad.l, gy);
      ctx.lineTo(w - pad.r, gy);
      ctx.stroke();
      const val = yMax - ((yMax - yMin) * i) / 4;
      ctx.fillStyle = pal.muted;
      ctx.font = "10.5px JetBrains Mono, monospace";
      ctx.textAlign = "right";
      ctx.textBaseline = "middle";
      ctx.fillText(fmt(val, 2), pad.l - 6, gy);
    }

    ctx.strokeStyle = pal.axis;
    ctx.beginPath();
    ctx.moveTo(pad.l, pad.t);
    ctx.lineTo(pad.l, pad.t + ph);
    ctx.lineTo(w - pad.r, pad.t + ph);
    ctx.stroke();

    ctx.fillStyle = pal.muted;
    ctx.font = "11px Inter, Microsoft YaHei, sans-serif";
    ctx.textAlign = "center";
    ctx.fillText(xLabel, pad.l + pw / 2, h - 10);
    ctx.textAlign = "left";
    ctx.fillText(yLabel, pad.l, 12);

    // 散点与半透明胶囊标签
    valid.forEach((p, idx) => {
      const x = toX(num(p[xKey]));
      const y = toY(num(p[yKey]));
      const color = pal.series[idx % pal.series.length];
      ctx.beginPath();
      ctx.arc(x, y, p.id === "baseline" ? 5.5 : 7, 0, Math.PI * 2);
      ctx.fillStyle = color;
      ctx.fill();
      ctx.strokeStyle = pal.bg;
      ctx.lineWidth = 1.6;
      ctx.stroke();

      const label = p.name;
      ctx.font = "11px Inter, Microsoft YaHei, sans-serif";
      const tw = ctx.measureText(label).width;
      const bx = Math.min(w - pad.r - tw - 10, Math.max(pad.l + 4, x + 8));
      const by = Math.max(pad.t + 2, y - 16);
      ctx.fillStyle = pal.pillBg;
      ctx.strokeStyle = pal.pillBorder;
      ctx.lineWidth = 1;
      ctx.beginPath();
      ctx.roundRect(bx, by, tw + 10, 18, 4);
      ctx.fill();
      ctx.stroke();
      ctx.fillStyle = pal.text;
      ctx.textAlign = "left";
      ctx.textBaseline = "middle";
      ctx.fillText(label, bx + 5, by + 9);
    });
  }

  function drawGroupedBars(canvas, groups, seriesDefs, yUnit) {
    const prep = prepareCanvas(canvas);
    if (!prep) return;
    const { ctx, w, h } = prep;
    const pal = chartColors();
    if (!groups.length || !seriesDefs.length) {
      ctx.fillStyle = pal.muted;
      ctx.font = "12px Inter, sans-serif";
      ctx.textAlign = "center";
      ctx.fillText("—", w / 2, h / 2);
      return;
    }

    const pad = { l: 52, r: 16, t: 28, b: 36 };
    const pw = Math.max(40, w - pad.l - pad.r);
    const ph = Math.max(40, h - pad.t - pad.b);

    let maxVal = 1;
    groups.forEach((g) => {
      seriesDefs.forEach((s) => {
        maxVal = Math.max(maxVal, Math.abs(num(g.values[s.key], 0)));
      });
    });
    maxVal *= 1.15;

    ctx.strokeStyle = pal.grid;
    for (let i = 0; i <= 4; i++) {
      const gy = pad.t + (ph * i) / 4;
      ctx.beginPath();
      ctx.moveTo(pad.l, gy);
      ctx.lineTo(w - pad.r, gy);
      ctx.stroke();
      ctx.fillStyle = pal.muted;
      ctx.font = "10.5px JetBrains Mono, monospace";
      ctx.textAlign = "right";
      ctx.textBaseline = "middle";
      ctx.fillText(fmt(maxVal * (1 - i / 4), 1), pad.l - 6, gy);
    }

    // 图例
    let lx = pad.l;
    ctx.font = "11px Inter, Microsoft YaHei, sans-serif";
    ctx.textAlign = "left";
    seriesDefs.forEach((s, idx) => {
      const col = pal.series[idx % pal.series.length];
      ctx.fillStyle = col;
      ctx.fillRect(lx, 7, 10, 10);
      ctx.fillStyle = pal.text;
      ctx.fillText(s.label, lx + 14, 12);
      lx += ctx.measureText(s.label).width + 26;
    });

    const groupW = pw / groups.length;
    const barW = Math.min(26, Math.max(8, (groupW * 0.72) / seriesDefs.length));
    groups.forEach((g, gi) => {
      const gx = pad.l + gi * groupW + (groupW - barW * seriesDefs.length) / 2;
      seriesDefs.forEach((s, si) => {
        const val = Math.max(0, num(g.values[s.key], 0));
        const bh = (val / maxVal) * ph;
        const bx = gx + si * barW;
        const by = pad.t + ph - bh;
        ctx.fillStyle = pal.series[si % pal.series.length];
        ctx.fillRect(bx, by, barW - 2, bh);
      });
      ctx.fillStyle = pal.text;
      ctx.font = "11px Inter, Microsoft YaHei, sans-serif";
      ctx.textAlign = "center";
      ctx.fillText(g.label.slice(0, 10), pad.l + (gi + 0.5) * groupW, h - 14);
    });
  }

  function drawAddedCapacityChart() {
    const cols = (state.projectView?.analysis?.columns || []).filter((c) => c.id !== "baseline" && c.metrics);
    const typeSet = new Set();
    cols.forEach((c) => {
      Object.entries(c.added_capacity_by_type || {}).forEach(([k, v]) => {
        if (num(v, 0) > 0) typeSet.add(k);
      });
    });
    const seriesDefs = Array.from(typeSet).map((k) => ({ key: k, label: k }));
    const groups = cols.map((c) => ({ label: c.name, values: c.added_capacity_by_type || {} }));
    drawGroupedBars($("incCapBarCanvas"), groups, seriesDefs, "kW/kWh");
  }

  function drawCostBarChart() {
    const cols = (state.projectView?.analysis?.columns || []).filter((c) => c.metrics);
    const seriesDefs = [
      { key: "incremental_capex", label: "新增总投资" },
      { key: "annual_diesel_cost", label: "年柴油成本" },
      { key: "incremental_annual_total_cost", label: "增量年综合成本" },
    ];
    const groups = cols.map((c) => ({ label: c.name, values: c.metrics || {} }));
    drawGroupedBars($("incCostBarCanvas"), groups, seriesDefs, "万元");
  }

  // ==================== 事件绑定与视图切换 ====================

  function switchTab(tab) {
    state.activeTab = tab;
    document.querySelectorAll("[data-inc-tab]").forEach((btn) => {
      const on = btn.getAttribute("data-inc-tab") === tab;
      btn.classList.toggle("active", on);
      btn.setAttribute("aria-selected", String(on));
    });
    document.querySelectorAll("[data-inc-pane]").forEach((pane) => {
      const on = pane.getAttribute("data-inc-pane") === tab;
      pane.classList.toggle("active", on);
      pane.hidden = !on;
    });
    if (tab === "compare") {
      requestAnimationFrame(renderCompareCharts);
    }
  }

  function bindEvents() {
    $("incSchemeSelect").addEventListener("change", () => {
      state.selectedResult = "";
      onSchemeChange();
    });
    $("incResultSelect").addEventListener("change", () => {
      state.selectedResult = $("incResultSelect").value || "";
      refreshBaselineSourceMeta();
    });
    $("incRefreshAllBtn").addEventListener("click", () => onSchemeChange());
    $("incNewProjectBtn").addEventListener("click", createNewProject);

    // 主页签切换
    document.querySelectorAll("[data-inc-tab]").forEach((btn) => {
      btn.addEventListener("click", () => switchTab(btn.getAttribute("data-inc-tab")));
    });

    // 左侧项目列表与运行模型包列表点击/删除
    $("incProjectList").addEventListener("click", async (e) => {
      const delBtn = e.target.closest("[data-del-project]");
      if (delBtn) {
        e.stopPropagation();
        const pid = delBtn.getAttribute("data-del-project");
        if (await confirmDanger(tr("删除增量项目"), `${tr("确认删除项目")} ${pid} ?`)) {
          try {
            const q = new URLSearchParams({ scheme: state.currentScheme, project_id: pid });
            await apiJson(`/api/incremental/project?${q.toString()}`, { method: "DELETE" });
            await loadProjects();
            toast(tr("项目已删除"), "ok");
          } catch (err) {
            toast(err.message, "error");
          }
        }
        return;
      }
      const item = e.target.closest("[data-project-id]");
      if (item) selectProject(item.getAttribute("data-project-id"));
    });

    $("incBundleList").addEventListener("click", async (e) => {
      const delBtn = e.target.closest("[data-del-bundle]");
      if (delBtn) {
        e.stopPropagation();
        const bname = delBtn.getAttribute("data-del-bundle");
        if (await confirmDanger(tr("删除运行模型包"), `${tr("确认删除")} ${bname} ?`)) {
          try {
            const q = new URLSearchParams({ scheme: state.currentScheme, bundle: bname });
            await apiJson(`/api/bridge/bundle?${q.toString()}`, { method: "DELETE" });
            await loadBundles();
            toast(tr("运行模型包已删除"), "ok");
          } catch (err) {
            toast(err.message, "error");
          }
        }
        return;
      }
      const item = e.target.closest("[data-bundle-name]");
      if (item) selectBundle(item.getAttribute("data-bundle-name"));
    });

    // Tab 1: 规划 ↔ 运行事件
    $("btnGenOperation").addEventListener("click", generateOperationModel);
    $("btnExportOpJson").addEventListener("click", () => exportOperation("json"));
    $("btnExportOpSvg").addEventListener("click", () => exportOperation("svg"));
    $("btnExportOpCsv").addEventListener("click", () => exportOperation("csv"));
    $("btnExportOpZip").addEventListener("click", () => exportOperation("zip"));
    $("btnTplJson").addEventListener("click", () => { window.location.href = "/api/bridge/template?format=json"; });
    $("btnTplCsv").addEventListener("click", () => { window.location.href = "/api/bridge/template?format=csv"; });
    $("btnOpToPlan").addEventListener("click", () => convertOperationToPlanning(null));
    $("bridgeUploadFile").addEventListener("change", (e) => {
      const file = e.target.files?.[0];
      if (file) handleUploadExternalOperation(file);
      e.target.value = "";
    });
    $("bridgeRightViewTabs").addEventListener("click", (e) => {
      const btn = e.target.closest("[data-bridge-right]");
      if (!btn) return;
      state.bridgeRightView = btn.getAttribute("data-bridge-right");
      $("bridgeRightViewTabs").querySelectorAll("button").forEach((b) => b.classList.toggle("active", b === btn));
      renderBridgeRightTable();
    });
    $("bridgeSignalFilter").addEventListener("change", renderBridgeRightTable);
    $("bridgePointSearch").addEventListener("input", renderBridgeRightTable);
    $("bridgeClearDevFilter").addEventListener("click", () => {
      state.bridgeSelectedDeviceIds = [];
      renderBridgeWorkspace();
    });

    // Tab 2: 增量规划配置与求解事件
    $("incDeviceTableHost").addEventListener("input", (e) => {
      const inp = e.target.closest("[data-dev-idx]");
      if (!inp) return;
      const idx = Number(inp.getAttribute("data-dev-idx"));
      const field = inp.getAttribute("data-dev-field");
      if (state.draftDevices[idx]) {
        state.draftDevices[idx][field] = Math.max(0, Math.round(num(inp.value, 0)));
        setConfigDirty(true);
      }
    });
    ["incProjectName", "scLoadScale", "scGreenPct", "scDieselPrice", "scCarbonFactor", "scRelYears", "scFreqEnabled", "scRunRel"].forEach((id) => {
      const el = $(id);
      if (el) el.addEventListener("change", () => setConfigDirty(true));
    });
    $("btnSaveIncProject").addEventListener("click", async () => {
      try {
        await saveCurrentProjectConfig(false);
      } catch (err) {
        toast(err.message, "error");
      }
    });
    $("btnRunBaseline").addEventListener("click", () =>
      triggerJob("/api/incremental/run-baseline", { force: false }, tr("正在评估现状系统基准"))
    );
    $("btnForceBaseline").addEventListener("click", () =>
      triggerJob("/api/incremental/run-baseline", { force: true }, tr("正在强制重算现状系统基准"))
    );
    $("btnRunOptimize").addEventListener("click", () =>
      triggerJob("/api/incremental/run-optimize", {}, tr("正在求解增量规划联合优化"))
    );
    $("btnDeleteProject").addEventListener("click", async () => {
      if (!state.currentProjectId) return;
      if (await confirmDanger(tr("删除增量项目"), `${tr("确认删除当前增量项目")} ${state.currentProjectId} ?`)) {
        try {
          const q = new URLSearchParams({ scheme: state.currentScheme, project_id: state.currentProjectId });
          await apiJson(`/api/incremental/project?${q.toString()}`, { method: "DELETE" });
          await loadProjects();
          toast(tr("项目已删除"), "ok");
        } catch (err) {
          toast(err.message, "error");
        }
      }
    });

    // Tab 3: 多方案三维对比事件
    $("btnAddVariant").addEventListener("click", () => createManualVariant(false));
    $("incPresetSelect").addEventListener("change", (e) => {
      const pid = e.target.value;
      if (pid) addPresetVariant(pid);
      e.target.value = "";
    });
    $("btnCloneOptVariant").addEventListener("click", () => createManualVariant(true));
    $("btnEvalPendingVariants").addEventListener("click", () => evaluateAllVariants(true));
    $("btnEvalAllVariants").addEventListener("click", () => evaluateAllVariants(false));
    $("btnToggleDeltaMode").addEventListener("click", () => {
      state.showDelta = !state.showDelta;
      $("btnToggleDeltaMode").setAttribute("aria-pressed", String(state.showDelta));
      render3dComparisonTable();
    });
    $("btnExportCompareCsv").addEventListener("click", () => {
      if (!state.currentScheme || !state.currentProjectId) return;
      const q = new URLSearchParams({ scheme: state.currentScheme, project_id: state.currentProjectId });
      window.location.href = `/api/incremental/export-csv?${q.toString()}`;
    });

    $("compareViewSwitch").addEventListener("click", (e) => {
      const btn = e.target.closest("[data-cmp-view]");
      if (!btn) return;
      state.compareView = btn.getAttribute("data-cmp-view");
      $("compareViewSwitch").querySelectorAll("button").forEach((b) => b.classList.toggle("active", b === btn));
      $("inc3dTableView").hidden = state.compareView !== "table";
      $("inc3dChartsView").hidden = state.compareView !== "charts";
      $("inc3dCapacityView").hidden = state.compareView !== "capacity";
      requestAnimationFrame(renderCompareCharts);
    });

    $("compareDimFilter").addEventListener("click", (e) => {
      const btn = e.target.closest("[data-dim-filter]");
      if (!btn) return;
      state.compareDimFilter = btn.getAttribute("data-dim-filter");
      $("compareDimFilter").querySelectorAll("button").forEach((b) => b.classList.toggle("active", b === btn));
      render3dComparisonTable();
    });

    $("incParetoMode").addEventListener("change", () => {
      state.paretoMode = $("incParetoMode").value || "co2";
      drawParetoChart();
    });

    // 人工增量方案矩阵编辑 & 单方案评估/删除
    $("incVariantMatrixHost").addEventListener("input", (e) => {
      const inp = e.target.closest("[data-var-id]");
      if (!inp) return;
      const vid = inp.getAttribute("data-var-id");
      const did = inp.getAttribute("data-var-dev");
      const v = state.draftVariants[vid];
      if (!v) return;
      v.add_quantities[did] = Math.max(0, Math.round(num(inp.value, 0)));
      v.dirty = true;
      let sumCapex = 0;
      state.draftDevices.forEach((d) => {
        sumCapex += num(v.add_quantities?.[d.id], 0) * num(d.cost, 0);
      });
      const capCell = $("incVariantMatrixHost").querySelector(`[data-var-capex="${CSS.escape(vid)}"]`);
      if (capCell) capCell.textContent = fmt(sumCapex, 2);
    });

    $("incVariantMatrixHost").addEventListener("click", async (e) => {
      const renEl = e.target.closest("[data-rename-var]");
      if (renEl) {
        renameVariant(renEl.getAttribute("data-rename-var"));
        return;
      }
      const evalBtn = e.target.closest("[data-eval-var]");
      if (evalBtn) {
        evaluateVariant(evalBtn.getAttribute("data-eval-var"));
        return;
      }
      const opBtn = e.target.closest("[data-op-var]");
      if (opBtn) {
        exportVariantToOperation(opBtn.getAttribute("data-op-var"));
        return;
      }
      const scBtn = e.target.closest("[data-scheme-var]");
      if (scBtn) {
        materializeVariantAsScheme(scBtn.getAttribute("data-scheme-var"));
        return;
      }
      const delBtn = e.target.closest("[data-del-var]");
      if (delBtn) {
        const vid = delBtn.getAttribute("data-del-var");
        const vname = state.draftVariants[vid]?.name || vid;
        if (await confirmDanger(tr("删除增量方案"), `${tr("确认删除")} ${vname} ?`)) {
          try {
            const q = new URLSearchParams({
              scheme: state.currentScheme,
              project_id: state.currentProjectId,
              variant_id: vid,
            });
            const res = await apiJson(`/api/incremental/variant?${q.toString()}`, { method: "DELETE" });
            state.projectView = res;
            syncDraftFromProjectView();
            renderAllProjectViews();
            toast(tr("增量方案已删除"), "ok");
          } catch (err) {
            toast(err.message, "error");
          }
        }
      }
    });

    window.addEventListener("resize", () => requestAnimationFrame(renderCompareCharts));
    window.addEventListener("powerplan-theme-change", () => requestAnimationFrame(renderCompareCharts));
    window.addEventListener("powerplan-language-change", () => {
      renderAllProjectViews();
      renderBridgeWorkspace();
    });
  }

  document.addEventListener("DOMContentLoaded", initPage);
})();
