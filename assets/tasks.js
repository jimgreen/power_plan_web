const taskState = {
  tasks: [],
  loading: false,
  pollTimer: null,
  heightSyncFrame: 0,
  activeTaskType: "optimization",
  evaluationSchemeFilter: "",
  frequencySchemeFilter: "",
  reliabilitySchemeFilter: "",
  lastRenderedTaskSignature: "",
};
const TASKS_PAGE_STATE_KEY = "tasks";
const TASK_COLUMN_GROUP = `
      <colgroup>
        <col class="task-col-scheme">
        <col class="task-col-result">
        <col class="task-col-actions">
        <col class="task-col-status">
        <col class="task-col-process">
        <col class="task-col-start">
        <col class="task-col-end">
        <col class="task-col-elapsed">
        <col class="task-col-log">
      </colgroup>
`;

document.addEventListener("DOMContentLoaded", () => {
  restoreTasksPageState();
  document.getElementById("optimizationTaskTable")?.addEventListener("click", handleTaskAction);
  document.getElementById("evaluationTaskTable")?.addEventListener("click", handleTaskAction);
  document.getElementById("frequencyTaskTable")?.addEventListener("click", handleTaskAction);
  document.getElementById("reliabilityTaskTable")?.addEventListener("click", handleTaskAction);
  document.querySelectorAll("[data-task-page]").forEach((button) => {
    button.addEventListener("click", () => switchTaskPage(button.dataset.taskPage || "optimization"));
  });
  document.getElementById("evaluationSchemeFilter")?.addEventListener("change", handleEvaluationSchemeFilterChange);
  document.getElementById("frequencySchemeFilter")?.addEventListener("change", handleFrequencySchemeFilterChange);
  document.getElementById("reliabilitySchemeFilter")?.addEventListener("change", handleReliabilitySchemeFilterChange);
  loadTasks().catch(showTaskError);
  // 接入全站 SSE 实时推送（300ms 防抖去重），并将兜底轮询退避至 20s 且隐藏页暂停
  let sseTaskTimer = 0;
  window.PowerPlanEvents?.on?.("tasks", () => {
    if (document.hidden) return;
    if (sseTaskTimer) window.clearTimeout(sseTaskTimer);
    sseTaskTimer = window.setTimeout(() => {
      sseTaskTimer = 0;
      if (!document.hidden) loadTasks({ silent: true }).catch(() => null);
    }, 300);
  });
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) loadTasks({ silent: true }).catch(() => null);
  });
  taskState.pollTimer = window.setInterval(() => {
    if (!document.hidden) loadTasks({ silent: true }).catch(showTaskError);
  }, 20000);
});

function restoreTasksPageState() {
  const saved = window.PowerPlanPageState?.read?.(TASKS_PAGE_STATE_KEY, {}) || {};
  if (["optimization", "evaluation", "frequency", "reliability"].includes(saved.activeTaskType)) {
    taskState.activeTaskType = saved.activeTaskType;
  }
  if (typeof saved.evaluationSchemeFilter === "string") taskState.evaluationSchemeFilter = saved.evaluationSchemeFilter;
  if (typeof saved.frequencySchemeFilter === "string") taskState.frequencySchemeFilter = saved.frequencySchemeFilter;
  if (typeof saved.reliabilitySchemeFilter === "string") taskState.reliabilitySchemeFilter = saved.reliabilitySchemeFilter;
  updateTaskPageVisibility();
}

function tasksPageStateSnapshot() {
  return {
    activeTaskType: taskState.activeTaskType,
    evaluationSchemeFilter: taskState.evaluationSchemeFilter || "",
    frequencySchemeFilter: taskState.frequencySchemeFilter || "",
    reliabilitySchemeFilter: taskState.reliabilitySchemeFilter || "",
  };
}

function rememberTasksPageState(partial = {}) {
  window.PowerPlanPageState?.write?.(TASKS_PAGE_STATE_KEY, { ...tasksPageStateSnapshot(), ...(partial || {}) });
}

async function taskApi(path, options = {}) {
  const method = String(options.method || "GET").toUpperCase();
  if (window.PowerPlanUI?.fetchJson && method === "GET") {
    return await window.PowerPlanUI.fetchJson(path, {
      ...options,
      slot: options.slot ?? (path === "/api/tasks" ? "tasks-page-list" : ""),
      headers: { "Content-Type": "application/json", ...(options.headers || {}) },
    });
  }
  const response = await fetch(path, {
    ...options,
    headers: { "Content-Type": "application/json", ...(options.headers || {}) },
  });
  const data = await response.json().catch(() => ({}));
  if (!response.ok) {
    const error = new Error(data.message || data.error || "请求失败");
    error.status = response.status;
    error.payload = data;
    throw error;
  }
  return data;
}

async function loadTasks(options = {}) {
  if (taskState.loading) return;
  taskState.loading = true;
  if (!options.silent) setTaskError("");
  try {
    const payload = await taskApi("/api/tasks");
    applyTasksPayload(payload);
  } catch (err) {
    if (err && err.name === "AbortError") return;
    throw err;
  } finally {
    taskState.loading = false;
  }
}

function applyTasksPayload(payload, options = {}) {
  const nextTasks = Array.isArray(payload.tasks) ? payload.tasks : [];
  const signature = JSON.stringify(nextTasks);
  if (!options.force && signature === taskState.lastRenderedTaskSignature) return false;
  taskState.tasks = nextTasks;
  taskState.lastRenderedTaskSignature = signature;
  renderTasks();
  return true;
}

function renderTasks() {
  renderSchemeFilter("evaluation", "evaluationSchemeFilter", "evaluationSchemeFilter");
  renderSchemeFilter("frequency", "frequencySchemeFilter", "frequencySchemeFilter");
  renderSchemeFilter("reliability", "reliabilitySchemeFilter", "reliabilitySchemeFilter");
  renderTaskSection("optimization", "optimizationTaskTable", "暂无规划计算任务");
  renderTaskSection("evaluation", "evaluationTaskTable", "暂无方案评估任务");
  renderTaskSection("frequency", "frequencyTaskTable", "暂无频率计算任务");
  renderTaskSection("reliability", "reliabilityTaskTable", "暂无供电可靠性任务");
  updateTaskPageVisibility();
}

function renderTaskSection(taskTypeKey, targetId, emptyText) {
  const target = document.getElementById(targetId);
  if (!target) return;
  const tasks = filteredTasksForSection(taskTypeKey);
  if (!tasks.length) {
    target.innerHTML = `<div class="task-empty">${escapeHtml(emptyText)}</div>`;
    translateNode(target);
    return;
  }
  target.innerHTML = `
    <table>
      ${TASK_COLUMN_GROUP}
      <thead>
        <tr>
          <th>任务所用方案</th>
          <th>任务所用结果</th>
          <th>操作</th>
          <th>任务状态</th>
          <th>进程号</th>
          <th>计算开始时刻</th>
          <th>计算结束时刻</th>
          <th>计算总用时(秒)</th>
          <th>最新更新日志</th>
        </tr>
      </thead>
      <tbody>
        ${tasks.map(renderTaskRow).join("")}
      </tbody>
    </table>
  `;
  translateNode(target);
}

function filteredTasksForSection(taskTypeKey) {
  const tasks = taskState.tasks.filter((task) => task.task_type_key === taskTypeKey);
  if (taskTypeKey === "evaluation" && taskState.evaluationSchemeFilter) {
    return tasks.filter((task) => String(task.scheme || "") === taskState.evaluationSchemeFilter);
  }
  if (taskTypeKey === "frequency" && taskState.frequencySchemeFilter) {
    return tasks.filter((task) => String(task.scheme || "") === taskState.frequencySchemeFilter);
  }
  if (taskTypeKey === "reliability" && taskState.reliabilitySchemeFilter) {
    return tasks.filter((task) => String(task.scheme || "") === taskState.reliabilitySchemeFilter);
  }
  return tasks;
}

function renderSchemeFilter(taskTypeKey, selectId, stateKey) {
  const select = document.getElementById(selectId);
  if (!select) return false;
  const schemeNames = Array.from(
    new Set(taskState.tasks.filter((task) => task.task_type_key === taskTypeKey).map((task) => String(task.scheme || "").trim()).filter(Boolean))
  ).sort((left, right) => left.localeCompare(right, "zh-Hans-CN"));
  const selectedScheme = String(taskState[stateKey] || "").trim();
  if (selectedScheme && !schemeNames.includes(selectedScheme)) schemeNames.push(selectedScheme);
  schemeNames.sort((left, right) => left.localeCompare(right, "zh-Hans-CN"));
  select.innerHTML = [`<option value="">全部方案</option>`, ...schemeNames.map((name) => `<option value="${escapeHtml(name)}">${escapeHtml(name)}</option>`)].join("");
  select.value = selectedScheme;
  translateNode(select);
}

function handleEvaluationSchemeFilterChange(event) {
  taskState.evaluationSchemeFilter = String(event.target?.value || "");
  rememberTasksPageState({ evaluationSchemeFilter: taskState.evaluationSchemeFilter });
  renderTaskSection("evaluation", "evaluationTaskTable", "暂无方案评估任务");
}

function handleFrequencySchemeFilterChange(event) {
  taskState.frequencySchemeFilter = String(event.target?.value || "");
  rememberTasksPageState({ frequencySchemeFilter: taskState.frequencySchemeFilter });
  renderTaskSection("frequency", "frequencyTaskTable", "暂无频率计算任务");
}

function handleReliabilitySchemeFilterChange(event) {
  taskState.reliabilitySchemeFilter = String(event.target?.value || "");
  rememberTasksPageState({ reliabilitySchemeFilter: taskState.reliabilitySchemeFilter });
  renderTaskSection("reliability", "reliabilityTaskTable", "暂无供电可靠性任务");
}

function switchTaskPage(taskTypeKey) {
  if (!["optimization", "evaluation", "frequency", "reliability"].includes(taskTypeKey)) return;
  taskState.activeTaskType = taskTypeKey;
  rememberTasksPageState({ activeTaskType: taskState.activeTaskType });
  updateTaskPageVisibility();
}

function updateTaskPageVisibility() {
  document.querySelectorAll("[data-task-page]").forEach((button) => {
    const active = button.dataset.taskPage === taskState.activeTaskType;
    button.classList.toggle("active", active);
    button.setAttribute("aria-selected", String(active));
  });
  document.querySelectorAll("[data-task-section]").forEach((section) => {
    const active = section.dataset.taskSection === taskState.activeTaskType;
    section.classList.toggle("active", active);
    section.hidden = !active;
  });
  document.querySelectorAll("[data-task-filter]").forEach((sel) => {
    sel.hidden = sel.dataset.taskFilter !== taskState.activeTaskType;
  });
}

function taskTargetHref(task) {
  const pageMap = {
    optimization: "optimize.html",
    evaluation: "evaluation.html",
    frequency: "frequency.html",
    reliability: "reliability.html",
  };
  const page = pageMap[task.task_type_key] || "optimize.html";
  const params = new URLSearchParams();
  if (task.scheme) params.set("scheme", task.scheme);
  if (task.result && task.task_type_key !== "optimization") params.set("file", task.result);
  const qs = params.toString();
  return qs ? `${page}?${qs}` : page;
}

function renderTaskRow(task) {
  const statusClass = taskStatusClass(task.status);
  const queueText = task.queue_position ? `#${task.queue_position}` : "";
  const terminalAction = taskTerminalAction(task);
  const viewHref = taskTargetHref(task);
  return `
    <tr>
      <td>${escapeHtml(task.scheme || "-")}</td>
      <td>${escapeHtml(task.result || "-")}</td>
      <td class="task-actions-cell">
        <div class="task-actions">
          <button class="primary" type="button" data-task-action="start" data-task-type="${escapeHtml(task.task_type_key || "")}" data-scheme="${escapeHtml(task.scheme || "")}" data-result="${escapeHtml(task.result || "")}" ${task.can_start ? "" : "disabled"}>启动</button>
          <button type="button" data-task-action="queue" data-task-type="${escapeHtml(task.task_type_key || "")}" data-scheme="${escapeHtml(task.scheme || "")}" data-result="${escapeHtml(task.result || "")}" ${task.can_queue ? "" : "disabled"}>排队</button>
          <button class="danger" type="button" data-task-action="${escapeHtml(terminalAction.action)}" data-task-type="${escapeHtml(task.task_type_key || "")}" data-scheme="${escapeHtml(task.scheme || "")}" data-result="${escapeHtml(task.result || "")}" ${terminalAction.enabled ? "" : "disabled"}>${escapeHtml(terminalAction.label)}</button>
          <a class="task-view-link" href="${escapeHtml(viewHref)}">查看</a>
        </div>
      </td>
      <td><span class="task-status-pill ${statusClass}">${escapeHtml(task.status || "未计算")}${queueText ? ` <em>${escapeHtml(queueText)}</em>` : ""}</span></td>
      <td>${escapeHtml(task.process_id || "-")}</td>
      <td>${escapeHtml(task.start_time || "-")}</td>
      <td>${escapeHtml(task.end_time || "-")}</td>
      <td>${escapeHtml(task.elapsed_seconds ?? 0)}</td>
      <td class="task-log-cell" title="${escapeHtml(task.latest_log || "")}">${escapeHtml(task.latest_log || "-")}</td>
    </tr>
  `;
}

function taskTerminalAction(task) {
  if (task.queued) return { action: "cancel_queue", label: "离队", enabled: true };
  if (task.can_stop) return { action: "stop", label: "停止", enabled: true };
  return { action: "stop", label: "停止", enabled: false };
}

function taskStatusClass(status) {
  if (status === "计算中") return "running";
  if (status === "排队中") return "queued";
  if (status === "退出队列") return "dequeued";
  if (status === "完成计算") return "completed";
  if (status === "计算中止") return "interrupted";
  if (status === "计算失败") return "failed";
  if (status === "计算超时") return "timeout";
  return "idle";
}

async function handleTaskAction(event) {
  const button = event.target?.closest?.("[data-task-action]");
  if (!button || button.disabled) return;
  button.disabled = true;
  setTaskError("");
  try {
    const payload = await taskApi("/api/tasks/control", {
      method: "POST",
      body: JSON.stringify({
        action: button.dataset.taskAction,
        task_type: button.dataset.taskType,
        scheme: button.dataset.scheme,
        result: button.dataset.result,
      }),
    });
    applyTasksPayload(payload, { force: true });
  } catch (error) {
    showTaskError(error);
    await loadTasks({ silent: true }).catch(() => null);
  }
}

function showTaskError(error) {
  setTaskError(error?.message || "请求失败");
}

function setTaskError(message) {
  const target = document.getElementById("taskError");
  if (!target) return;
  target.textContent = message || "";
  target.hidden = !message;
}

function translateNode(target) {
  if (window.PowerPlanI18n) window.PowerPlanI18n.translate(target, window.PowerPlanI18n.currentLanguage());
}

function escapeHtml(value) {
  return String(value ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}
