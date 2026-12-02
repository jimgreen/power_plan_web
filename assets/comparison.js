const MAX_TABS = 8;
const COMPARISON_TABS_STORAGE_KEY = "powerPlanLastComparisonTabs";
const COMPARISON_PAGE_STATE_KEY = "comparison";
const COLLAPSED_PANEL_SIZE = 0;
const MIN_COMPARISON_TABLE_FR = 0;
const HOURLY_CURVE_PRELOAD_BATCH_SIZE = 8;
const HOURLY_CURVE_PRELOAD_DELAY_MS = 300;
const HOURLY_CURVE_PRELOAD_BATCH_DELAY_MS = 120;
const RESULT_FILES_CACHE_TTL_MS = 15000;

const state = {
  schemes: [],
  tabs: [{ id: "tab-1", scheme: "", result: "", results: [] }],
  activeTabId: "tab-1",
  draggingTabId: "",
  comparison: { items: [], tables: { capacity: [], energy: [], safety: [], reliability: [] }, curve_groups: {}, annual_table: [], curves: [], series: {} },
  comparisonCurveViewer: null,
  selectedCurves: [],
  baselineLabel: "",
  showDelta: false,
  showReliabilityTable: false,
  tableHeight: null,
  tableColumnWidths: [1, 1, 1],
  hoverIndex: null,
  axisRanges: {},
  curveDataKey: "",
  loadedCurveKeys: new Set(),
  hourlyCurvePreloadToken: 0,
  resultFilesCache: new Map(),
};

let restoredComparisonPageState = {};

function restoreComparisonPageState() {
  restoredComparisonPageState = window.PowerPlanPageState?.read?.(COMPARISON_PAGE_STATE_KEY, {}) || {};
  const saved = restoredComparisonPageState;
  if (Array.isArray(saved.tabs) && saved.tabs.length) {
    state.tabs = saved.tabs
      .slice(0, MAX_TABS)
      .map((item, index) => ({
        id: item?.id || `tab-${index + 1}`,
        scheme: String(item?.scheme || ""),
        result: String(item?.result || ""),
        results: [],
      }))
      .filter((tab) => tab.scheme || tab.result);
    if (!state.tabs.length) state.tabs = [{ id: "tab-1", scheme: "", result: "", results: [] }];
  }
  if (typeof saved.activeTabId === "string" && state.tabs.some((tab) => tab.id === saved.activeTabId)) {
    state.activeTabId = saved.activeTabId;
  } else {
    state.activeTabId = state.tabs[0]?.id || "tab-1";
  }
  const tableHeight = window.PowerPlanPageState?.number?.(saved.tableHeight);
  if (Number.isFinite(tableHeight)) {
    state.tableHeight = tableHeight;
    document.documentElement.style.setProperty("--comparison-table-height", `${Math.round(state.tableHeight)}px`);
  }
  if (Array.isArray(saved.tableColumnWidths) && saved.tableColumnWidths.length === 3) {
    state.tableColumnWidths = normalizeTableColumnWidths(saved.tableColumnWidths);
    applyComparisonTableColumnWidthVariables();
  }
  if (Array.isArray(saved.selectedCurves)) state.selectedCurves = saved.selectedCurves.map((item) => String(item || "")).filter(Boolean);
  if (saved.axisRanges && typeof saved.axisRanges === "object") state.axisRanges = normalizeAxisRanges(saved.axisRanges);
}

function comparisonPageStateSnapshot() {
  return {
    tabs: state.tabs.slice(0, MAX_TABS).map((tab) => ({ id: tab.id, scheme: tab.scheme || "", result: tab.result || "" })),
    activeTabId: state.activeTabId || state.tabs[0]?.id || "",
    tableHeight: state.tableHeight,
    tableColumnWidths: state.tableColumnWidths,
    selectedCurves: state.selectedCurves,
    axisRanges: state.axisRanges || {},
  };
}

function rememberComparisonPageState(partial = {}) {
  const next = { ...comparisonPageStateSnapshot(), ...(partial || {}) };
  restoredComparisonPageState = next;
  window.PowerPlanPageState?.write?.(COMPARISON_PAGE_STATE_KEY, next);
}

document.addEventListener("DOMContentLoaded", () => {
  state.comparisonCurveViewer = window.ResultCurveViewer
    ? window.ResultCurveViewer.create({
        listId: "curveNameList",
        chartId: "comparisonCurveChart",
        emptyText: "暂无小时级曲线",
        promptText: "请选择小时级曲线",
        enableAnnualBarComparison: true,
        stateKey: "comparison-result-curves",
        onSelectionChange: () => syncComparisonCurveViewerIfHourlyActive(),
      })
    : null;
  restoreComparisonPageState();
  restoreComparisonTabs();
  applyComparisonUrlAddParam();
  bindAddTab();
  bindComparisonDecisionControls();
  bindComparisonTableColumnResizeHandles();
  bindComparisonTableCurveResizeHandle();
  bindComparisonAxisRangeControls();
  loadSchemes().catch(showError);
});

async function api(path, options = {}) {
  if (window.PowerPlanUI?.fetchJson && (!options.method || String(options.method).toUpperCase() === "GET")) {
    const slot = path.startsWith("/api/comparison/data") ? "cmp-data" : "";
    try {
      return await window.PowerPlanUI.fetchJson(path, {
        ...options,
        slot,
        ttlMs: path.startsWith("/api/comparison/curves") ? 15000 : 0,
        headers: { "Content-Type": "application/json", ...(options.headers || {}) },
      });
    } catch (error) {
      if (error && error.name === "AbortError") return null;
      throw error;
    }
  }
  let response;
  try {
    response = await fetch(path, {
      ...options,
      headers: { "Content-Type": "application/json", ...(options.headers || {}) },
    });
  } catch (error) {
    throw new Error("请求后台失败，请检查 WEB 服务是否正常运行，或查看服务器错误日志。");
  }
  const data = await response.json().catch(() => ({}));
  if (!response.ok) {
    const error = new Error(data.message || data.error || "请求失败");
    error.payload = data;
    error.status = response.status;
    throw error;
  }
  return data;
}

function readStoredJson(key, fallback = null) {
  try {
    const raw = localStorage.getItem(key);
    return raw ? JSON.parse(raw) : fallback;
  } catch (error) {
    return fallback;
  }
}

function writeStoredJson(key, value) {
  try {
    localStorage.setItem(key, JSON.stringify(value));
  } catch (error) {
    // 本地存储不可用时，只跳过对比项记忆，不影响对比页面使用。
  }
}

function restoreComparisonTabs() {
  if (Array.isArray(restoredComparisonPageState.tabs) && restoredComparisonPageState.tabs.length) return;
  const stored = readStoredJson(COMPARISON_TABS_STORAGE_KEY, []);
  if (!Array.isArray(stored) || !stored.length) return;
  const tabs = stored
    .slice(0, MAX_TABS)
    .map((item, index) => ({
      id: `tab-${index + 1}`,
      scheme: String(item?.scheme || ""),
      result: String(item?.result || ""),
      results: [],
    }))
    .filter((tab) => tab.scheme || tab.result);
  if (!tabs.length) return;
  state.tabs = tabs;
  state.activeTabId = state.tabs[0].id;
}

function rememberComparisonTabs() {
  writeStoredJson(
    COMPARISON_TABS_STORAGE_KEY,
    state.tabs.slice(0, MAX_TABS).map((tab) => ({ scheme: tab.scheme || "", result: tab.result || "" })),
  );
  rememberComparisonPageState({
    tabs: state.tabs.slice(0, MAX_TABS).map((tab) => ({ id: tab.id, scheme: tab.scheme || "", result: tab.result || "" })),
    activeTabId: state.activeTabId || state.tabs[0]?.id || "",
  });
}

async function loadSchemes() {
  state.schemes = (await api("/api/planning/schemes")).schemes || [];
  const schemeNames = new Set(state.schemes.map((scheme) => scheme.name));
  state.tabs.forEach((tab) => {
    if (tab.scheme && !schemeNames.has(tab.scheme)) {
      tab.scheme = "";
      tab.result = "";
    }
    if (!tab.scheme && state.schemes.length) tab.scheme = state.schemes[0].name;
  });
  await loadResultFilesForTabs(state.tabs);
  rememberComparisonTabs();
  renderComparisonTabs();
  await refreshComparisonData();
}

async function loadResultFilesForTabs(tabs) {
  const schemes = [...new Set(tabs.map((tab) => tab.scheme).filter(Boolean))];
  const resultsByScheme = new Map();
  await Promise.all(
    schemes.map(async (scheme) => {
      const data = await loadResultFilesForScheme(scheme);
      resultsByScheme.set(scheme, data);
    }),
  );
  tabs.forEach((tab) => {
    const data = resultsByScheme.get(tab.scheme) || {};
    applyResultFilesToTab(tab, data.results || [], data.selected || "");
  });
}

async function loadResultFilesForTab(tab) {
  if (!tab.scheme) {
    tab.results = [];
    tab.result = "";
    return;
  }
  const data = await loadResultFilesForScheme(tab.scheme, tab.result);
  applyResultFilesToTab(tab, data.results || [], data.selected || "");
}

async function loadResultFilesForScheme(scheme, selected = "") {
  const cacheKey = `${scheme}\0${selected || ""}`;
  const cached = state.resultFilesCache.get(cacheKey);
  const now = Date.now();
  if (cached && now - cached.time < RESULT_FILES_CACHE_TTL_MS) return cached.data;
  const selectedParam = selected ? `&filename=${encodeURIComponent(selected)}` : "";
  const data = await api(`/api/evaluation/results?scheme=${encodeURIComponent(scheme)}${selectedParam}`);
  state.resultFilesCache.set(cacheKey, { time: now, data });
  return data;
}

function applyResultFilesToTab(tab, results, selected = "") {
  tab.results = results || [];
  const readableNames = tab.results.filter((item) => item.readable !== false).map((item) => item.name);
  tab.result = readableNames.includes(tab.result) ? tab.result : selected || readableNames[0] || "";
}

function bindAddTab() {
  const addButton = document.getElementById("addComparisonTab");
  addButton?.addEventListener("click", async () => {
    if (state.tabs.length >= MAX_TABS) return;
    const tab = {
      id: `tab-${Date.now()}`,
      scheme: leftTabForNewComparison()?.scheme || state.schemes[0]?.name || "",
      result: "",
      results: [],
    };
    state.tabs.push(tab);
    state.activeTabId = tab.id;
    await loadResultFilesForTab(tab);
    rememberComparisonTabs();
    renderComparisonTabs();
    refreshComparisonData().catch(showError);
  });
  window.addEventListener("powerplan:themechange", () => renderComparisonTabs());
}

function leftTabForNewComparison() {
  return state.tabs[state.tabs.length - 1] || null;
}

function comparisonSeriesDotColor(index) {
  const series = window.PowerPlanUI?.getChartPalette?.()?.series || [
    "#38BDF8",
    "#FBBF24",
    "#34D399",
    "#FB7185",
    "#A78BFA",
    "#94A3B8",
    "#2DD4BF",
    "#FB923C",
  ];
  return series[index % series.length];
}

function renderComparisonTabs() {
  const container = document.getElementById("comparisonTabs");
  container.innerHTML = state.tabs.map((tab, index) => renderComparisonTab(tab, index)).join("");
  const addBtn = document.getElementById("addComparisonTab");
  if (addBtn) addBtn.disabled = state.tabs.length >= MAX_TABS;
  const countBadge = document.getElementById("comparisonCountBadge");
  if (countBadge) countBadge.textContent = `${state.tabs.length}/${MAX_TABS}`;
  renderComparisonResultWarnings();

  container.querySelectorAll("[data-comparison-tab]").forEach((element) => {
    element.addEventListener("click", (event) => {
      if (event.target.closest("select")) return;
      state.activeTabId = element.dataset.comparisonTab || state.activeTabId;
      rememberComparisonPageState({ activeTabId: state.activeTabId });
      renderComparisonTabs();
    });
    element.addEventListener("dragstart", (event) => {
      state.draggingTabId = element.dataset.comparisonTab || "";
      event.dataTransfer.effectAllowed = "move";
    });
    element.addEventListener("dragover", (event) => {
      event.preventDefault();
      event.dataTransfer.dropEffect = "move";
    });
    element.addEventListener("drop", (event) => {
      event.preventDefault();
      moveComparisonTab(state.draggingTabId, element.dataset.comparisonTab || "");
    });
  });

  container.querySelectorAll(".comparison-tab-selectors select").forEach((select) => {
    select.addEventListener("click", (event) => event.stopPropagation());
    select.addEventListener("mousedown", (event) => event.stopPropagation());
  });

  container.querySelectorAll("[data-close-comparison-tab]").forEach((button) => {
    button.addEventListener("click", (event) => {
      event.stopPropagation();
      const tabId = button.dataset.closeComparisonTab || "";
      state.tabs = state.tabs.filter((tab, index) => index === 0 || tab.id !== tabId);
      if (!state.tabs.some((tab) => tab.id === state.activeTabId)) state.activeTabId = state.tabs[0]?.id || "";
      rememberComparisonTabs();
      renderComparisonTabs();
      clearComparisonDisplayForSwitch();
      refreshComparisonData().catch(showError);
    });
  });

  container.querySelectorAll("[data-scheme-select]").forEach((schemeSelect) => {
    schemeSelect.addEventListener("change", async () => {
      const tab = tabById(schemeSelect.dataset.schemeSelect);
      if (!tab) return;
      tab.scheme = schemeSelect.value;
      tab.result = "";
      clearComparisonDisplayForSwitch();
      await loadResultFilesForTab(tab);
      rememberComparisonTabs();
      renderComparisonTabs();
      refreshComparisonData().catch(showError);
    });
  });

  container.querySelectorAll("[data-result-select]").forEach((resultSelect) => {
    resultSelect.addEventListener("change", () => {
      const tab = tabById(resultSelect.dataset.resultSelect);
      if (!tab) return;
      tab.result = resultSelect.value;
      rememberComparisonTabs();
      clearComparisonDisplayForSwitch();
      refreshComparisonData().catch(showError);
    });
  });
}

function renderComparisonTab(tab, index) {
  const active = tab.id === state.activeTabId ? " active" : "";
  const dotColor = comparisonSeriesDotColor(index);
  return `
    <section class="comparison-tab comparison-pill${active}" data-comparison-tab="${escapeHtml(tab.id)}" draggable="true" title="拖动可调整对比顺序">
      <span class="comparison-pill-dot" style="background:${dotColor}" aria-hidden="true"></span>
      <div class="comparison-tab-selectors">
        <select data-scheme-select="${escapeHtml(tab.id)}" aria-label="方案列表">${renderSchemeOptions(tab.scheme)}</select>
        <span class="comparison-pill-sep" aria-hidden="true">/</span>
        <select data-result-select="${escapeHtml(tab.id)}" aria-label="结果列表">${renderResultOptions(tab)}</select>
      </div>
      ${index === 0 ? "" : `<button type="button" class="comparison-pill-close" data-close-comparison-tab="${escapeHtml(tab.id)}" aria-label="关闭对比${index + 1}">×</button>`}
    </section>`;
}

function renderSchemeOptions(selected) {
  if (!state.schemes.length) return '<option value="">暂无方案</option>';
  return state.schemes
    .map((scheme) => `<option value="${escapeHtml(scheme.name)}"${scheme.name === selected ? " selected" : ""}>${escapeHtml(scheme.name)}</option>`)
    .join("");
}

function renderResultOptions(tab) {
  if (!tab.results.length) return '<option value="">暂无结果</option>';
  return tab.results
    .map((item) => {
      const unreadable = item.readable === false;
      const selected = item.name === tab.result ? " selected" : "";
      const disabled = unreadable ? " disabled" : "";
      const label = `${resultDisplayName(item.name)}${unreadable ? "（无法读取）" : ""}`;
      return `<option value="${escapeHtml(item.name)}"${selected}${disabled}>${escapeHtml(label)}</option>`;
    })
    .join("");
}

function renderComparisonResultWarnings() {
  const host = document.getElementById("comparisonResultWarnings");
  if (!host) return;
  const warnings = state.tabs.flatMap((tab) =>
    (tab.results || [])
      .filter((item) => item.readable === false)
      .map((item) => ({ scheme: tab.scheme, item }))
  );
  host.innerHTML = warnings
    .map(({ scheme, item }) => `<div class="validation-item error">${escapeHtml(scheme || "未选择方案")} 的结果文件 ${escapeHtml(item.name)} ${escapeHtml(item.message || "无法读取，请重新生成或删除该文件。")}</div>`)
    .join("");
  host.hidden = warnings.length === 0;
}

function moveComparisonTab(sourceId, targetId) {
  if (!sourceId || !targetId || sourceId === targetId) return;
  const sourceIndex = state.tabs.findIndex((tab) => tab.id === sourceId);
  const targetIndex = state.tabs.findIndex((tab) => tab.id === targetId);
  if (sourceIndex < 0 || targetIndex < 0) return;
  const [tab] = state.tabs.splice(sourceIndex, 1);
  state.tabs.splice(targetIndex, 0, tab);
  rememberComparisonTabs();
  renderComparisonTabs();
  clearComparisonDisplayForSwitch();
  refreshComparisonData().catch(showError);
}

async function refreshComparisonData() {
  const items = state.tabs.filter((tab) => tab.scheme && tab.result).map((tab) => ({ scheme: tab.scheme, filename: tab.result }));
  const requestKey = JSON.stringify(items);
  state.curveDataKey = requestKey;
  state.loadedCurveKeys = new Set();
  state.hourlyCurvePreloadToken += 1;
  if (!items.length) {
    state.comparison = { items: [], tables: { capacity: [], energy: [], safety: [] }, curve_groups: {}, annual_table: [], curves: [], series: {} };
  } else {
    const summary = await api(`/api/comparison/data?mode=summary&items=${encodeURIComponent(requestKey)}`);
    if (!summary || state.curveDataKey !== requestKey) return;
    state.comparison = summary;
  }
  state.selectedCurves = state.selectedCurves.filter((name) => state.comparison.curves.includes(name));
  if (!state.selectedCurves.length && state.comparison.curves.length) {
    state.selectedCurves = [state.comparison.curves[0]];
  }
  rememberComparisonPageState({ selectedCurves: state.selectedCurves });
  state.hoverIndex = null;
  renderComparisonTables();
  state.comparisonCurveViewer?.setData(state.comparison);
  if (!state.comparisonCurveViewer) {
    renderCurveNameList();
    renderComparisonCurveChart();
  }
  scheduleComparisonHourlyCurvePreload(items, requestKey, state.comparison.curves || []);
}

function clearComparisonDisplayForSwitch() {
  state.comparison = { items: [], tables: { capacity: [], energy: [], safety: [] }, curve_groups: {}, annual_table: [], curves: [], series: {} };
  state.selectedCurves = [];
  state.hoverIndex = null;
  state.curveDataKey = "";
  state.loadedCurveKeys = new Set();
  state.hourlyCurvePreloadToken += 1;
  renderComparisonTables();
  state.comparisonCurveViewer?.clear("正在加载小时级曲线");
  if (!state.comparisonCurveViewer) {
    renderCurveNameList();
    renderComparisonCurveChart();
  }
}

function scheduleComparisonHourlyCurvePreload(items, key, curveNames) {
  const token = state.hourlyCurvePreloadToken;
  const names = uniqueCurveNames(curveNames);
  if (!items.length || !names.length) return;
  window.setTimeout(() => {
    preloadComparisonHourlyCurves(items, key, names, token).catch(showError);
  }, HOURLY_CURVE_PRELOAD_DELAY_MS);
}

async function preloadComparisonHourlyCurves(items, key, curveNames, token) {
  for (let index = 0; index < curveNames.length; index += HOURLY_CURVE_PRELOAD_BATCH_SIZE) {
    if (state.curveDataKey !== key || state.hourlyCurvePreloadToken !== token) return;
    const batch = curveNames
      .slice(index, index + HOURLY_CURVE_PRELOAD_BATCH_SIZE)
      .filter((name) => !state.loadedCurveKeys.has(curveLoadKey(key, "hourly", name)));
    if (!batch.length) continue;
    const data = await api(
      `/api/comparison/data?mode=curves&group=hourly&curves=${encodeURIComponent(JSON.stringify(batch))}&items=${encodeURIComponent(key)}`,
    );
    if (state.curveDataKey !== key || state.hourlyCurvePreloadToken !== token) return;
    mergeComparisonCurvePayload(data);
    batch.forEach((name) => state.loadedCurveKeys.add(curveLoadKey(key, "hourly", name)));
    syncComparisonCurveViewerIfHourlyActive();
    if (index + HOURLY_CURVE_PRELOAD_BATCH_SIZE < curveNames.length) {
      await delay(HOURLY_CURVE_PRELOAD_BATCH_DELAY_MS);
    }
  }
}

function syncComparisonCurveViewerIfHourlyActive() {
  const selection = state.comparisonCurveViewer?.getSelection?.();
  if (selection?.group !== "hourly") return;
  state.comparisonCurveViewer?.setData(state.comparison);
  if (!state.comparisonCurveViewer) {
    renderCurveNameList();
    renderComparisonCurveChart();
  }
}

function uniqueCurveNames(curveNames) {
  return Array.from(new Set((curveNames || []).map((name) => String(name || "").trim()).filter(Boolean)));
}

function delay(ms) {
  return new Promise((resolve) => window.setTimeout(resolve, ms));
}

function curveLoadKey(itemsKey, group, name) {
  return `${itemsKey}|${group}|${name}`;
}

function mergeComparisonCurvePayload(data) {
  const nextGroups = { ...(state.comparison.curve_groups || {}) };
  Object.entries(data.curve_groups || {}).forEach(([groupKey, groupData]) => {
    const current = nextGroups[groupKey] || { title: groupData?.title || "", curves: [], series: {} };
    const curves = [...(current.curves || [])];
    (groupData?.curves || []).forEach((name) => {
      if (!curves.includes(name)) curves.push(name);
    });
    const series = { ...(current.series || {}) };
    Object.entries(groupData?.series || {}).forEach(([curveName, curveSeries]) => {
      series[curveName] = Array.isArray(curveSeries) ? curveSeries : [];
    });
    nextGroups[groupKey] = {
      title: groupData?.title || current.title || "",
      curves,
      series,
    };
  });
  const hourly = nextGroups.hourly || { curves: [], series: {} };
  state.comparison = {
    ...state.comparison,
    items: data.items?.length ? data.items : state.comparison.items,
    curve_groups: nextGroups,
    curves: hourly.curves || [],
    series: hourly.series || {},
    annual_table: data.annual_table?.length ? data.annual_table : state.comparison.annual_table || [],
  };
}

function applyComparisonUrlAddParam() {
  try {
    const params = new URLSearchParams(window.location.search || "");
    const raw = String(params.get("add") || "").trim();
    if (!raw) return;
    const [scheme, filename] = raw.split("|").map((s) => String(s || "").trim());
    if (!scheme || !filename) return;
    const exists = state.tabs.some((tab) => tab.scheme === scheme && tab.result === filename);
    if (!exists) {
      const emptyTab = state.tabs.find((tab) => !tab.scheme && !tab.result);
      if (emptyTab) {
        emptyTab.scheme = scheme;
        emptyTab.result = filename;
        state.activeTabId = emptyTab.id;
      } else if (state.tabs.length < MAX_TABS) {
        const nextId = `tab-${Date.now()}`;
        state.tabs.push({ id: nextId, scheme, result: filename, results: [] });
        state.activeTabId = nextId;
      }
      rememberComparisonTabs();
    }
  } catch (_) {
    // 忽略 URL 解析异常
  }
}

function bindComparisonDecisionControls() {
  const baselineSelect = document.getElementById("comparisonBaselineSelect");
  const deltaBtn = document.getElementById("comparisonDeltaToggle");
  const relBtn = document.getElementById("comparisonReliabilityToggle");
  const exportBtn = document.getElementById("exportComparisonCsv");

  baselineSelect?.addEventListener("change", () => {
    state.baselineLabel = baselineSelect.value || "";
    if (state.baselineLabel && !state.showDelta) {
      state.showDelta = true;
    }
    syncComparisonDecisionControls();
    renderComparisonTables();
  });

  deltaBtn?.addEventListener("click", () => {
    state.showDelta = !state.showDelta;
    if (state.showDelta && !state.baselineLabel && state.comparison.items?.length) {
      state.baselineLabel = state.comparison.items[0].label || "";
    }
    syncComparisonDecisionControls();
    renderComparisonTables();
  });

  relBtn?.addEventListener("click", () => {
    state.showReliabilityTable = !state.showReliabilityTable;
    syncComparisonDecisionControls();
  });

  const radarBtn = document.getElementById("comparisonRadarToggle");
  radarBtn?.addEventListener("click", () => {
    state.showRadarPanel = !state.showRadarPanel;
    syncComparisonDecisionControls();
    if (state.showRadarPanel) renderComparisonRadarPanel();
  });

  exportBtn?.addEventListener("click", exportComparisonTablesCsv);
  syncComparisonDecisionControls();
}

function renderComparisonRadarPanel() {
  const section = document.getElementById("comparisonRadarSection");
  if (!section) return;
  section.hidden = !state.showRadarPanel;
  if (!state.showRadarPanel) return;
  const items = Array.isArray(state.comparison.items) ? state.comparison.items : [];
  if (window.PowerPlanCharts?.renderComparisonRadar) {
    window.PowerPlanCharts.renderComparisonRadar(section, items, state.comparison.tables || {});
  }
}

function syncComparisonDecisionControls() {
  const baselineSelect = document.getElementById("comparisonBaselineSelect");
  const deltaBtn = document.getElementById("comparisonDeltaToggle");
  const relBtn = document.getElementById("comparisonReliabilityToggle");
  const radarBtn = document.getElementById("comparisonRadarToggle");
  const relSection = document.getElementById("reliabilityComparisonSection");
  const radarSection = document.getElementById("comparisonRadarSection");
  const items = Array.isArray(state.comparison.items) ? state.comparison.items : [];
  const labels = items.map((item) => String(item.label || "")).filter(Boolean);

  if (state.baselineLabel && !labels.includes(state.baselineLabel)) {
    state.baselineLabel = "";
  }
  if (baselineSelect) {
    baselineSelect.innerHTML = [
      `<option value="">无基准</option>`,
      ...labels.map((label) => `<option value="${escapeHtml(label)}"${label === state.baselineLabel ? " selected" : ""}>${escapeHtml(label)}</option>`),
    ].join("");
    baselineSelect.value = state.baselineLabel;
  }
  if (deltaBtn) {
    deltaBtn.classList.toggle("active", Boolean(state.showDelta));
    deltaBtn.setAttribute("aria-pressed", String(Boolean(state.showDelta)));
  }
  const hasRelRows = Array.isArray(state.comparison.tables?.reliability) && state.comparison.tables.reliability.length > 0;
  if (relBtn) {
    relBtn.classList.toggle("active", Boolean(state.showReliabilityTable));
    relBtn.setAttribute("aria-pressed", String(Boolean(state.showReliabilityTable)));
    relBtn.dataset.hasData = String(hasRelRows);
  }
  if (relSection) {
    relSection.hidden = !state.showReliabilityTable;
  }
  if (radarBtn) {
    radarBtn.classList.toggle("active", Boolean(state.showRadarPanel));
    radarBtn.setAttribute("aria-pressed", String(Boolean(state.showRadarPanel)));
  }
  if (radarSection) {
    radarSection.hidden = !state.showRadarPanel;
    if (state.showRadarPanel) renderComparisonRadarPanel();
  }
  // 过期结果警示汇总
  const staleItems = items.filter((it) => it.stale);
  const warnBox = document.getElementById("comparisonResultWarnings");
  if (warnBox && staleItems.length) {
    const names = staleItems.map((it) => it.label || it.scheme).join("、");
    warnBox.hidden = false;
    warnBox.innerHTML = `<span class="stale-inline-tag">参数已变·待重算</span> ${escapeHtml(names)} 的结果早于方案参数更新时间，建议重新计算后再做最终决策。`;
  }
}

function parseNumericCellValue(raw) {
  if (raw === null || raw === undefined || raw === "") return null;
  if (typeof raw === "number") return Number.isFinite(raw) ? raw : null;
  const cleaned = String(raw).trim().replace(/,/g, "").replace(/%$/, "");
  if (!cleaned || !/^[-+]?\d+(\.\d+)?([eE][-+]?\d+)?$/.test(cleaned)) return null;
  const num = Number(cleaned);
  return Number.isFinite(num) ? num : null;
}

function formatComparisonDeltaHtml(row, header) {
  if (!state.showDelta || !state.baselineLabel) return "";
  if (header === state.baselineLabel || header === "指标" || header === "设备类型" || header === "单位") return "";
  const baseVal = parseNumericCellValue(row[state.baselineLabel]);
  const curVal = parseNumericCellValue(row[header]);
  if (baseVal === null || curVal === null) return "";
  const diff = curVal - baseVal;
  if (Math.abs(diff) < 1e-9) return ` <span class="cmp-delta is-flat">0</span>`;
  const sign = diff > 0 ? "+" : "";
  const pct = Math.abs(baseVal) > 1e-9 ? `${sign}${((diff / Math.abs(baseVal)) * 100).toFixed(1)}%` : `${sign}${diff.toFixed(2)}`;
  const cls = diff > 0 ? "is-up" : "is-down";
  return ` <span class="cmp-delta ${cls}" title="Δ ${sign}${diff.toFixed(4)}">(${pct})</span>`;
}

function exportComparisonTablesCsv() {
  const sections = [
    ["规划容量对比", state.comparison.tables?.capacity || []],
    ["经济性指标对比", state.comparison.tables?.energy || []],
    ["安全性指标对比", state.comparison.tables?.safety || []],
    ["供电可靠性指标对比", state.comparison.tables?.reliability || []],
  ];
  const lines = [];
  const csvEscape = (val) => {
    const s = String(val ?? "");
    return /[",\r\n]/.test(s) ? `"${s.replace(/"/g, '""')}"` : s;
  };
  sections.forEach(([title, rows]) => {
    if (!rows.length) return;
    lines.push(csvEscape(title));
    const headers = Object.keys(rows[0]);
    lines.push(headers.map(csvEscape).join(","));
    rows.forEach((row) => {
      lines.push(headers.map((h) => csvEscape(formatDisplayValue(row[h] ?? "", row, h))).join(","));
    });
    lines.push("");
  });
  if (!lines.length) {
    window.PowerPlanUI?.toast?.("暂无可导出的对比数据", { level: "warn" });
    return;
  }
  const blob = new Blob(["\uFEFF" + lines.join("\r\n")], { type: "text/csv;charset=utf-8;" });
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = `power_plan_comparison_${new Date().toISOString().slice(0, 10)}.csv`;
  document.body.appendChild(a);
  a.click();
  a.remove();
  URL.revokeObjectURL(url);
  window.PowerPlanUI?.toast?.("对比表格 CSV 已导出", { level: "success" });
}

function renderComparisonTables() {
  const relRows = state.comparison.tables?.reliability || [];
  if (relRows.length && !state.showReliabilityTable && state.comparison.items?.length) {
    state.showReliabilityTable = true;
  }
  syncComparisonDecisionControls();
  renderTable("capacityComparisonTable", state.comparison.tables?.capacity || [], "暂无规划容量对比");
  renderTable("energyComparisonTable", state.comparison.tables?.energy || [], "暂无经济性指标对比");
  renderTable("safetyComparisonTable", state.comparison.tables?.safety || [], "暂无安全性指标对比");
  renderTable("reliabilityComparisonTable", relRows, "所选方案尚未生成供电可靠性结果");
}

function renderTable(id, rows, emptyText) {
  const target = document.getElementById(id);
  if (!target) return;
  if (!rows.length) {
    target.innerHTML = `<div class="empty-summary">${escapeHtml(emptyText)}</div>`;
    return;
  }
  const headers = Object.keys(rows[0]);
  target.innerHTML = `<table><thead><tr>${headers
    .map((header) => `<th${header === state.baselineLabel ? ' class="is-baseline-col"' : ""}>${escapeHtml(header)}${header === state.baselineLabel ? ' <em class="cmp-base-tag">基准</em>' : ""}</th>`)
    .join("")}</tr></thead><tbody>${rows
    .map(
      (row) =>
        `<tr>${headers
          .map((header) => {
            const rawVal = row[header] ?? "";
            const display = rawVal === "" ? "—" : formatDisplayValue(rawVal, row, header);
            return `<td${header === state.baselineLabel ? ' class="is-baseline-col"' : ""}>${escapeHtml(display)}${formatComparisonDeltaHtml(row, header)}</td>`;
          })
          .join("")}</tr>`,
    )
    .join("")}</tbody></table>`;
  if (window.PowerPlanI18n) {
    window.PowerPlanI18n.translate(target, window.PowerPlanI18n.currentLanguage());
  }
}

function renderCurveNameList() {
  if (state.comparisonCurveViewer) {
    state.comparisonCurveViewer.render();
    return;
  }
  const target = document.getElementById("curveNameList");
  if (!state.comparison.curves.length) {
    target.innerHTML = '<div class="empty-summary">暂无小时级曲线</div>';
    return;
  }
  target.innerHTML = state.comparison.curves
    .map(
      (name) =>
        `<li class="comparison-curve-name-item${state.selectedCurves.includes(name) ? " active" : ""}" data-curve-name="${escapeHtml(name)}" role="option" aria-selected="${state.selectedCurves.includes(name) ? "true" : "false"}" tabindex="0">${escapeHtml(name)}</li>`
    )
    .join("");
  target.innerHTML = `<ul aria-multiselectable="true">${target.innerHTML}</ul>`;
  target.querySelectorAll("[data-curve-name]").forEach((button) => {
    button.addEventListener("click", (event) => {
      toggleSelectedCurve(button.dataset.curveName || "", { multi: isMultiCurveSelectionEvent(event) });
    });
    button.addEventListener("keydown", (event) => {
      if (event.key === "Enter" || event.key === " ") {
        event.preventDefault();
        toggleSelectedCurve(button.dataset.curveName || "", { multi: isMultiCurveSelectionEvent(event) });
      }
    });
  });
}

function isMultiCurveSelectionEvent(event) {
  return Boolean(event?.ctrlKey || event?.shiftKey || event?.metaKey);
}

function toggleSelectedCurve(name, options = {}) {
  if (!name) return;
  const multi = Boolean(options.multi);
  if (!multi) {
    state.selectedCurves = [name];
  } else if (state.selectedCurves.includes(name)) {
    state.selectedCurves = state.selectedCurves.filter((item) => item !== name);
  } else {
    state.selectedCurves = [...state.selectedCurves, name];
  }
  renderCurveNameList();
  renderComparisonCurveChart();
  syncComparisonCurveViewerIfHourlyActive();
  rememberComparisonPageState({ selectedCurves: state.selectedCurves });
}

function selectedCurveNames() {
  return state.selectedCurves.filter((name) => state.comparison.curves.includes(name));
}

function selectedCurveSeries() {
  return selectedCurveNames().flatMap((curveName) =>
    (state.comparison.series?.[curveName] || []).map((item) => ({
      ...item,
      curveName,
      displayLabel: `${curveName} / ${item.label}`,
    }))
  );
}

function renderComparisonCurveChart() {
  if (state.comparisonCurveViewer) {
    state.comparisonCurveViewer.render();
    return;
  }
  const target = document.getElementById("comparisonCurveChart");
  const curveNames = selectedCurveNames();
  const series = selectedCurveSeries();
  if (!curveNames.length || !series.length) {
    target.innerHTML = '<div class="empty-summary">请选择小时级曲线</div>';
    return;
  }
  const width = 1080;
  const height = 360;
  const margin = { top: 18, right: 24, bottom: 28, left: 58 };
  const plotWidth = width - margin.left - margin.right;
  const plotHeight = height - margin.top - margin.bottom;
  const allY = series.flatMap((item) => item.points.map((point) => Number(point.y)).filter(Number.isFinite));
  const autoMinY = Math.min(...allY, 0);
  const autoMaxY = Math.max(...allY, 1);
  const axisRange = applyAxisRange(autoMinY, autoMaxY, state.axisRanges.comparisonHourly);
  const minY = axisRange.min;
  const maxY = axisRange.max;
  const ySpan = Math.max(maxY - minY, 0.00001);
  const maxPoints = Math.max(...series.map((item) => item.points.length), 1);
  const xAt = (index, total) => margin.left + (total <= 1 ? plotWidth / 2 : (index / (total - 1)) * plotWidth);
  const yAt = (value) => margin.top + plotHeight - ((value - minY) / ySpan) * plotHeight;
  const colors = window.PowerPlanUI?.getChartPalette?.().series || ["#38BDF8", "#FBBF24", "#34D399", "#FB7185", "#A78BFA", "#94A3B8", "#2DD4BF", "#FB923C"];
  const yTicks = [0, 0.5, 1].map((ratio) => ({
    ratio,
    value: minY + ySpan * ratio,
    y: yAt(minY + ySpan * ratio),
  }));
  target.innerHTML = `
    ${renderComparisonAxisRangeControls()}
    <div class="comparison-chart-frame" style="--comparison-chart-left:${((margin.left / width) * 100).toFixed(3)}%; --comparison-chart-right:${((margin.right / width) * 100).toFixed(3)}%; --comparison-chart-top:${((margin.top / height) * 100).toFixed(3)}%; --comparison-chart-bottom:${((margin.bottom / height) * 100).toFixed(3)}%;">
      <svg viewBox="0 0 ${width} ${height}" preserveAspectRatio="none" role="img" aria-label="${escapeHtml(curveNames.join('、'))}曲线对比">
        <line class="comparison-chart-axis" x1="${margin.left}" y1="${margin.top}" x2="${margin.left}" y2="${height - margin.bottom}"></line>
        <line class="comparison-chart-axis" x1="${margin.left}" y1="${height - margin.bottom}" x2="${width - margin.right}" y2="${height - margin.bottom}"></line>
        ${yTicks.map((tick) => renderYAxisGrid(tick.y, margin.left, width - margin.right)).join("")}
        ${series.map((item, index) => renderSeriesPath(item.points, xAt, yAt, colors[index % colors.length])).join("")}
        <g id="comparisonChartHover" hidden>
          <line class="comparison-chart-hover-line" x1="${margin.left}" y1="${margin.top}" x2="${margin.left}" y2="${height - margin.bottom}"></line>
        </g>
        <rect class="comparison-chart-hover-capture" x="${margin.left}" y="${margin.top}" width="${plotWidth}" height="${plotHeight}"></rect>
      </svg>
      ${renderComparisonAxisLabels({ yTicks, series, maxPoints })}
      ${renderComparisonCurveStats(series)}
      <div id="comparisonChartTooltip" class="comparison-chart-tooltip" hidden></div>
    </div>`;
  bindComparisonChartHover({ width, height, margin, plotWidth, plotHeight, series });
}

function renderComparisonAxisRangeControls() {
  const range = state.axisRanges.comparisonHourly || {};
  return `
    <div class="axis-range-controls" aria-label="纵坐标显示范围">
      <button type="button" class="axis-range-toggle">纵坐标配置</button>
      <div class="axis-range-panel">
        <label>最小值<input type="number" step="any" data-comparison-axis-min value="${escapeHtml(range.min ?? "")}" placeholder="自动"></label>
        <label>最大值<input type="number" step="any" data-comparison-axis-max value="${escapeHtml(range.max ?? "")}" placeholder="自动"></label>
        <button type="button" data-comparison-axis-reset>自动</button>
      </div>
    </div>`;
}

function applyAxisRange(autoMin, autoMax, range = {}) {
  const min = storedAxisNumber(range.min);
  const max = storedAxisNumber(range.max);
  const hasMin = Number.isFinite(min);
  const hasMax = Number.isFinite(max);
  if (hasMin && hasMax && max > min) return { min, max };
  if (hasMin && !hasMax) return { min, max: Math.max(autoMax, min + 1) };
  if (!hasMin && hasMax) return { min: Math.min(autoMin, max - 1), max };
  return { min: autoMin, max: autoMax };
}

function bindComparisonAxisRangeControls() {
  document.addEventListener("change", (event) => {
    if (!event.target.matches("[data-comparison-axis-min], [data-comparison-axis-max]")) return;
    const previous = state.axisRanges.comparisonHourly || {};
    const value = storedAxisNumber(event.target.value);
    const next = { ...previous };
    if (event.target.matches("[data-comparison-axis-min]")) {
      if (Number.isFinite(value)) next.min = value;
      else delete next.min;
    }
    if (event.target.matches("[data-comparison-axis-max]")) {
      if (Number.isFinite(value)) next.max = value;
      else delete next.max;
    }
    if (Object.keys(next).length) state.axisRanges.comparisonHourly = next;
    else delete state.axisRanges.comparisonHourly;
    renderComparisonCurveChart();
    rememberComparisonPageState({ axisRanges: state.axisRanges });
  });
  document.addEventListener("click", (event) => {
    if (!event.target.closest("[data-comparison-axis-reset]")) return;
    delete state.axisRanges.comparisonHourly;
    renderComparisonCurveChart();
    rememberComparisonPageState({ axisRanges: state.axisRanges });
  });
}

function storedAxisNumber(value, fallback = null) {
  const helper = window.PowerPlanPageState?.number;
  if (typeof helper === "function") return helper(value, fallback);
  return value !== null && value !== "" && Number.isFinite(Number(value)) ? Number(value) : fallback;
}

function normalizeAxisRanges(value) {
  if (!value || typeof value !== "object") return {};
  return Object.entries(value).reduce((next, [key, range]) => {
    if (!key || !range || typeof range !== "object") return next;
    const min = storedAxisNumber(range.min);
    const max = storedAxisNumber(range.max);
    const normalized = {};
    if (Number.isFinite(min)) normalized.min = min;
    if (Number.isFinite(max)) normalized.max = max;
    if (Object.keys(normalized).length) next[String(key)] = normalized;
    return next;
  }, {});
}

function renderYAxisGrid(y, left, right) {
  return `<line class="comparison-chart-grid" x1="${left}" y1="${y.toFixed(2)}" x2="${right}" y2="${y.toFixed(2)}"></line>`;
}

function renderComparisonAxisLabels({ yTicks, series, maxPoints }) {
  const firstPoints = series[0]?.points || [];
  const xTicks = [0, 0.25, 0.5, 0.75, 1].map((ratio) => {
    const index = Math.min(Math.round(ratio * Math.max(maxPoints - 1, 0)), firstPoints.length - 1);
    return {
      ratio,
      label: firstPoints[index]?.x ?? Math.round(ratio * Math.max(maxPoints - 1, 0)) + 1,
    };
  });
  return `
    <div class="comparison-chart-y-axis" aria-hidden="true">${yTicks
      .map((tick) => `<span style="bottom:${(tick.ratio * 100).toFixed(2)}%">${escapeHtml(formatAxis(tick.value))}</span>`)
      .join("")}</div>
    <div class="comparison-chart-x-axis" aria-hidden="true">${xTicks
      .map((tick) => `<span style="left:${(tick.ratio * 100).toFixed(2)}%">${escapeHtml(tick.label)}</span>`)
      .join("")}</div>`;
}

function renderComparisonCurveStats(series) {
  return `<div class="comparison-curve-stats" aria-label="当前曲线统计信息">${series.map((item) => {
    const values = item.points.map((point) => Number(point.y)).filter(Number.isFinite);
    const min = values.length ? Math.min(...values) : 0;
    const max = values.length ? Math.max(...values) : 0;
    const sum = values.reduce((total, value) => total + value, 0);
    const average = values.length ? sum / values.length : 0;
    return `<section><strong>${escapeHtml(item.displayLabel)}</strong><span>最小 ${escapeHtml(formatAxis(min))}</span><span>最大 ${escapeHtml(formatAxis(max))}</span><span>平均 ${escapeHtml(formatAxis(average))}</span><span>合计 ${escapeHtml(formatAxis(sum))}</span></section>`;
  }).join("")}</div>`;
}

function renderSeriesPath(points, xAt, yAt, color) {
  const total = points.length;
  const sampled = downsample(points, 720);
  const path = sampled
    .map((entry, idx) => `${idx === 0 ? "M" : "L"} ${xAt(entry.index, total).toFixed(2)} ${yAt(Number(entry.point.y)).toFixed(2)}`)
    .join(" ");
  return `<path class="comparison-series-line" d="${path}" stroke="${color}"></path>`;
}

function downsample(points, limit) {
  if (!Array.isArray(points) || !points.length) return [];
  if (points.length <= limit) {
    return points.map((point, index) => ({ point, index }));
  }
  // Min-Max 极值包络降采样：保留每桶最小值、最大值及原始索引，确保尖峰与时间横坐标精准无失真
  const buckets = Math.max(2, Math.floor(limit / 2));
  const out = [{ point: points[0], index: 0 }];
  const innerCount = points.length - 2;
  const step = innerCount / buckets;
  let lastIdx = 0;
  for (let b = 0; b < buckets; b += 1) {
    const start = 1 + Math.floor(b * step);
    const end = b === buckets - 1 ? points.length - 1 : Math.min(points.length - 1, 1 + Math.floor((b + 1) * step));
    if (start >= end) continue;
    let minIdx = start;
    let maxIdx = start;
    let minVal = Number(points[start].y);
    let maxVal = minVal;
    for (let i = start + 1; i < end; i += 1) {
      const v = Number(points[i].y);
      if (v < minVal) {
        minVal = v;
        minIdx = i;
      }
      if (v > maxVal) {
        maxVal = v;
        maxIdx = i;
      }
    }
    const first = minIdx <= maxIdx ? minIdx : maxIdx;
    const second = minIdx <= maxIdx ? maxIdx : minIdx;
    if (first > lastIdx) {
      out.push({ point: points[first], index: first });
      lastIdx = first;
    }
    if (second > lastIdx) {
      out.push({ point: points[second], index: second });
      lastIdx = second;
    }
  }
  if (lastIdx < points.length - 1) {
    out.push({ point: points[points.length - 1], index: points.length - 1 });
  }
  return out;
}

function bindComparisonChartHover(chart) {
  const target = document.getElementById("comparisonCurveChart");
  const capture = target.querySelector(".comparison-chart-hover-capture");
  const tooltip = document.getElementById("comparisonChartTooltip");
  if (!capture || !tooltip) return;
  capture.addEventListener("mousemove", (event) => {
    const rect = capture.getBoundingClientRect();
    const ratio = Math.min(Math.max((event.clientX - rect.left) / Math.max(rect.width, 1), 0), 1);
    const maxPoints = Math.max(...chart.series.map((item) => item.points.length), 1);
    const index = Math.round(ratio * (maxPoints - 1));
    state.hoverIndex = index;
    renderComparisonChartHover(chart, event, index);
  });
  capture.addEventListener("mouseleave", () => {
    state.hoverIndex = null;
    const hover = document.getElementById("comparisonChartHover");
    if (hover) hover.setAttribute("hidden", "");
    tooltip.hidden = true;
  });
}

function renderComparisonChartHover(chart, event, pointIndex) {
  const hover = document.getElementById("comparisonChartHover");
  const tooltip = document.getElementById("comparisonChartTooltip");
  const chartTarget = document.getElementById("comparisonCurveChart");
  if (!hover || !tooltip || !chartTarget) return;
  const maxPoints = Math.max(...chart.series.map((item) => item.points.length), 1);
  const ratio = maxPoints <= 1 ? 0 : Math.min(Math.max(pointIndex / (maxPoints - 1), 0), 1);
  const x = chart.margin.left + ratio * chart.plotWidth;
  hover.removeAttribute("hidden");
  hover.querySelector("line")?.setAttribute("x1", x.toFixed(2));
  hover.querySelector("line")?.setAttribute("x2", x.toFixed(2));
  const rows = chart.series.map((item) => {
    const index = Math.min(Math.max(pointIndex, 0), item.points.length - 1);
    const point = item.points[index] || {};
    return { label: item.displayLabel || item.label, x: point.x ?? index + 1, y: point.y };
  });
  tooltip.innerHTML = `
    <h3>${escapeHtml(rows[0]?.x ?? "")}</h3>
    ${rows.map((row) => `<div><span>${escapeHtml(row.label)}</span><strong>${escapeHtml(formatAxis(row.y))}</strong></div>`).join("")}`;
  tooltip.hidden = false;
  const bounds = chartTarget.getBoundingClientRect();
  const tooltipX = Math.min(Math.max(event.clientX - bounds.left + 14, 8), Math.max(bounds.width - tooltip.offsetWidth - 8, 8));
  const tooltipY = Math.min(Math.max(event.clientY - bounds.top + 14, 8), Math.max(bounds.height - tooltip.offsetHeight - 8, 8));
  tooltip.style.left = `${Math.round(tooltipX)}px`;
  tooltip.style.top = `${Math.round(tooltipY)}px`;
}

function bindComparisonTableColumnResizeHandles() {
  document.querySelectorAll("[data-comparison-table-column-resize]").forEach((handle) => {
    const resizeType = handle.dataset.comparisonTableColumnResize;
    const leftIndex = resizeType === "capacity-energy" ? 0 : 1;
    const rightIndex = resizeType === "capacity-energy" ? 1 : 2;
    const applyWidths = (nextWidths) => {
      const widths = normalizeTableColumnWidths(nextWidths);
      state.tableColumnWidths = widths;
      applyComparisonTableColumnWidthVariables();
      handle.setAttribute("aria-valuenow", String(Math.round(widths[leftIndex] * 100)));
      rememberComparisonPageState({ tableColumnWidths: state.tableColumnWidths });
    };
    applyWidths(state.tableColumnWidths);
    handle.addEventListener("pointerdown", (event) => {
      event.preventDefault();
      const grid = document.querySelector(".comparison-table-grid");
      if (!grid) return;
      const startX = event.clientX;
      const startWidths = [...state.tableColumnWidths];
      const totalPixelWidth = grid.getBoundingClientRect().width - 20;
      const totalFr = startWidths.reduce((sum, value) => sum + value, 0) || 1;
      const pixelsPerFr = Math.max(totalPixelWidth / totalFr, 1);
      handle.classList.add("dragging");
      handle.setPointerCapture?.(event.pointerId);
      const onMove = (moveEvent) => {
        const deltaFr = (moveEvent.clientX - startX) / pixelsPerFr;
        const next = [...startWidths];
        next[leftIndex] = startWidths[leftIndex] + deltaFr;
        next[rightIndex] = startWidths[rightIndex] - deltaFr;
        applyWidths(next);
      };
      const onDone = () => {
        handle.classList.remove("dragging");
        window.removeEventListener("pointermove", onMove);
        window.removeEventListener("pointerup", onDone);
        window.removeEventListener("pointercancel", onDone);
      };
      window.addEventListener("pointermove", onMove);
      window.addEventListener("pointerup", onDone);
      window.addEventListener("pointercancel", onDone);
    });
    handle.addEventListener("keydown", (event) => {
      if (event.key === "ArrowLeft" || event.key === "ArrowRight") {
        event.preventDefault();
        const delta = event.key === "ArrowLeft" ? -0.08 : 0.08;
        const next = [...state.tableColumnWidths];
        next[leftIndex] += delta;
        next[rightIndex] -= delta;
        applyWidths(next);
      }
    });
  });
}

function normalizeTableColumnWidths(widths) {
  return widths.map((value) => {
    const numericValue = Number(value);
    return Math.max(Number.isFinite(numericValue) ? numericValue : 1, MIN_COMPARISON_TABLE_FR);
  });
}

function applyComparisonTableColumnWidthVariables() {
  const widths = normalizeTableColumnWidths(state.tableColumnWidths);
  state.tableColumnWidths = widths;
  document.documentElement.style.setProperty("--comparison-capacity-table-width", `${widths[0].toFixed(3)}fr`);
  document.documentElement.style.setProperty("--comparison-energy-table-width", `${widths[1].toFixed(3)}fr`);
  document.documentElement.style.setProperty("--comparison-safety-table-width", `${widths[2].toFixed(3)}fr`);
}

function bindComparisonTableCurveResizeHandle() {
  const handle = document.getElementById("comparisonTableCurveResizeHandle");
  const panel = document.querySelector(".comparison-panel");
  if (!handle || !panel) return;
  const applyHeight = (height) => {
    const safeHeight = Math.max(COLLAPSED_PANEL_SIZE, Math.min(Number(height) || 320, Math.max(COLLAPSED_PANEL_SIZE, panel.clientHeight)));
    state.tableHeight = safeHeight;
    document.documentElement.style.setProperty("--comparison-table-height", `${Math.round(safeHeight)}px`);
    handle.setAttribute("aria-valuenow", String(Math.round(safeHeight)));
    rememberComparisonPageState({ tableHeight: state.tableHeight });
  };
  handle.addEventListener("pointerdown", (event) => {
    event.preventDefault();
    const startY = event.clientY;
    const startHeight = document.querySelector(".comparison-table-grid")?.getBoundingClientRect().height || 320;
    handle.classList.add("dragging");
    handle.setPointerCapture?.(event.pointerId);
    const onMove = (moveEvent) => applyHeight(startHeight + moveEvent.clientY - startY);
    const onDone = () => {
      handle.classList.remove("dragging");
      window.removeEventListener("pointermove", onMove);
      window.removeEventListener("pointerup", onDone);
      window.removeEventListener("pointercancel", onDone);
    };
    window.addEventListener("pointermove", onMove);
    window.addEventListener("pointerup", onDone);
    window.addEventListener("pointercancel", onDone);
  });
  handle.addEventListener("keydown", (event) => {
    if (event.key === "ArrowUp" || event.key === "ArrowDown") {
      event.preventDefault();
      const current = state.tableHeight || document.querySelector(".comparison-table-grid")?.getBoundingClientRect().height || 320;
      applyHeight(current + (event.key === "ArrowUp" ? -24 : 24));
    }
  });
}

function tabById(id) {
  return state.tabs.find((tab) => tab.id === id);
}

function resultDisplayName(filename) {
  return String(filename || "").replace(/_results\.xlsx$/, "");
}

function formatAxis(value) {
  const number = Number(value);
  if (!Number.isFinite(number)) return "-";
  return number.toLocaleString("zh-CN", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
}

function formatDisplayValue(value) {
  const row = arguments[1] || null;
  const header = arguments[2] || "";
  if (row?.["指标"] === "度电成本" && header !== "指标") return formatLevelizedCostValue(value);
  if (typeof value !== "number" || !Number.isFinite(value)) return value ?? "";
  return Number.isInteger(value) ? value.toLocaleString("zh-CN") : formatAxis(value);
}

function formatLevelizedCostValue(value) {
  const number = Number(value);
  if (!Number.isFinite(number)) return value ?? "";
  return number.toLocaleString("zh-CN", { minimumFractionDigits: 3, maximumFractionDigits: 3 });
}

function escapeHtml(value) {
  return String(value ?? "").replace(/[&<>"]/g, (char) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" })[char]);
}

function showError(error) {
  alert(error.message || String(error));
}
