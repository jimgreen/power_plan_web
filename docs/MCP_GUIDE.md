# Power Plan Web · MCP 服务接入指南

本系统已将全流程能源规划与校核能力封装为标准 **MCP（Model Context Protocol）** 服务，统一采用 **Streamable HTTP** 传输协议（同时兼容 `stdio`），供 Antigravity、Cursor、Claude Desktop、Codex 等 AI 智能体直接调用。

---

## 1. 接入地址与启动方式

### 方式一：直接复用主 Web 服务（推荐，零额外端口）

启动现有的 `server.py`（默认监听 `8866` 端口）后，MCP Streamable HTTP 端点即自动就绪，与浏览器**完全共享任务队列、运行态进程池与 SSE 实时推送**：

- **主端点**：`http://127.0.0.1:8866/mcp`
- **API 别名**：`http://127.0.0.1:8866/api/mcp`
- 支持方法：`POST`（JSON-RPC 2.0 请求）、`GET`（服务元信息发现）、`DELETE`（注销 `Mcp-Session-Id` 会话）、`OPTIONS`。

### 方式二：独立运行 MCP 进程

```bash
# Streamable HTTP 独立端口（默认代理连接 http://127.0.0.1:8866，离线自动降级为进程内直连）
python mcp_server.py --transport streamable-http --host 127.0.0.1 --port 8867

# 或使用脚本
./start_mcp.sh
# Windows: start_mcp.bat

# 若客户端仅支持 stdio 传输
python mcp_server.py --transport stdio --mode auto --api-url http://127.0.0.1:8866
```

---

## 2. 鉴权说明

- **本机单人开发**：启动 `server.py` 时设置 `POWER_PLAN_LOCAL_AUTH_BYPASS=1` 即可免令牌调用。
- **局域网 / 多用户部署**：设置环境变量 `POWER_PLAN_MCP_TOKEN=<自定义高强度密钥>`，AI 客户端在请求头携带 `Authorization: Bearer <密钥>` 即可安全接入（也兼容 Web 登录态 Cookie）。

---

## 3. AI 客户端即拷即用配置

### Streamable HTTP 配置（推荐，适用于 Antigravity / Cursor / Codex / Claude 等）

```json
{
  "mcpServers": {
    "power-plan": {
      "type": "streamable-http",
      "url": "http://127.0.0.1:8866/mcp",
      "headers": {
        "Authorization": "Bearer YOUR_OPTIONAL_MCP_TOKEN"
      }
    }
  }
}
```

> 若本地已启用 `POWER_PLAN_LOCAL_AUTH_BYPASS=1` 且未配置 `POWER_PLAN_MCP_TOKEN`，可直接省略 `headers`。

### stdio 回退配置（适用于仅支持 stdio 的客户端）

```json
{
  "mcpServers": {
    "power-plan": {
      "command": "python",
      "args": [
        "d:/codex/power_plan_web/mcp_server.py",
        "--transport", "stdio",
        "--mode", "auto",
        "--api-url", "http://127.0.0.1:8866"
      ]
    }
  }
}
```

---

## 4. 标准能力支持

- **协议版本**：`2025-03-26`（向下兼容 `2024-11-05`）
- **标准方法**：
  - `initialize`、`notifications/initialized`、`ping`
  - `tools/list`、`tools/call`
  - `resources/list`、`resources/templates/list`、`resources/read`
  - `prompts/list`、`prompts/get`

---

## 5. 工具命名规范与安全风险分级（共 31 个工具）

所有工具由统一适配层按模块自动添加 `powerplan_<module>_<action>` 前缀，并在标准 `annotations`（`readOnlyHint` / `destructiveHint` / `idempotentHint` / `openWorldHint`）、`_meta.risk_level` 与描述前缀中清晰标注：

| 风险级别 | 前缀标识 | 安全护栏 |
| :--- | :--- | :--- |
| `read_only` | `[只读]` | 无副作用，8760 时序/曲线自动摘要或分页防上下文溢出 |
| `write` | `[写操作]` | 修改方案或参数，支持局部 Patch 合并防误覆盖 |
| `control` | `[控机/计算任务]` | 启停后台求解/评估/可靠性/频率计算进程或批量排队 |
| `destructive` | `[高危写/删除]` | 涉及删除方案、删除结果或批量清理，**必须显式传 `confirm=true`** |

### 按模块工具速查表

| 模块 | 工具名 | 风险级别 | 功能说明 |
| :--- | :--- | :--- | :--- |
| `system` | `powerplan_system_status` | `[只读]` | 健康检查、求解器诊断（MOSEK/Gurobi/CPLEX/SciPy）与任务概况 |
| `tasks` | `powerplan_tasks_list` | `[只读]` | 列出 4 类后台任务状态与排队信息 |
| `tasks` | `powerplan_tasks_control` | `[控机/计算任务]` | 统一 `start/queue/stop/cancel_queue` 控制任务 |
| `scheme` | `powerplan_scheme_list` | `[只读]` | 列出当前账号可见的全部规划方案 |
| `scheme` | `powerplan_scheme_get` | `[只读]` | 读取方案参数、设备表、校验告警与 8760 统计摘要 |
| `scheme` | `powerplan_scheme_time_series` | `[只读]` | 按小时区间（最多 240 行）或月份切片读取 8760 时序 |
| `scheme` | `powerplan_scheme_create_or_copy` | `[写操作]` | 新建默认方案或基于已有方案复制派生 |
| `scheme` | `powerplan_scheme_update_parameters` | `[写操作]` | 局部 Patch 更新规划参数或设备表并保存 |
| `scheme` | `powerplan_scheme_manage` | `[高危写/删除]` | 重命名、分享、取消分享或永久删除方案（删除需 `confirm=true`） |
| `weather` | `powerplan_weather_geocode` | `[只读]` | 地名查坐标 / 坐标反查地名 |
| `weather` | `powerplan_weather_fetch_history` | `[写操作]` | 拉取 NASA POWER 8760h 历史气象并可选直接写入方案 |
| `weather` | `powerplan_weather_apply_extreme_scenario` | `[控机/计算任务]` | 叠加降温/大风/暴风雪/采暖耦合派生极端工况方案 |
| `curve` | `powerplan_curve_generate_load` | `[写操作]` | 生成 8760h 负荷曲线并可选写入方案 |
| `opt` | `powerplan_opt_precheck` | `[只读]` | 规划求解前快速可行性与参数校验 |
| `opt` | `powerplan_opt_control` | `[控机/计算任务]` | 启停/排队 MILP 规划求解（支持可选同步等待） |
| `opt` | `powerplan_opt_status` | `[只读]` | 查询规划求解状态、进度、日志与核心指标摘要 |
| `eval` | `powerplan_eval_list_results` | `[只读]` | 列出方案下结果文件（含过期标记）与装机配置 |
| `eval` | `powerplan_eval_control` | `[控机/计算任务]` | 启停/排队固定装机运行评估 |
| `eval` | `powerplan_eval_manage_result` | `[高危写/删除]` | 复制/重命名/保存/删除评估结果（删除需 `confirm=true`） |
| `eval` | `powerplan_eval_status` | `[只读]` | 查询评估状态、经济性与安全性汇总指标 |
| `reliability` | `powerplan_reliability_parameters` | `[写操作]` | 读取或局部更新可靠性仿真参数 |
| `reliability` | `powerplan_reliability_control` | `[控机/计算任务]` | 启停 N-1 与序贯蒙特卡洛可靠性评估 |
| `reliability` | `powerplan_reliability_status` | `[只读]` | 查询可靠性状态与 LOLE / LOLP / EENS / 最差场景 |
| `freq` | `powerplan_freq_control` | `[控机/计算任务]` | 启停/排队全年 8760h 频率稳定校核 |
| `freq` | `powerplan_freq_status` | `[只读]` | 查询频率计算状态、最低频率 Nadir 与越限统计 |
| `freq` | `powerplan_freq_time_curve` | `[只读]` | 查询指定小时的 0–3s 高频/低频暂态波形 |
| `sensitivity` | `powerplan_sensitivity_generate` | `[控机/计算任务]` | 生成单/双变量批量扫参情景（上限 36 个）并可选排队 |
| `sensitivity` | `powerplan_sensitivity_manage` | `[高危写/删除]` | 一键重试失败情景或批量清理删除情景（清理需 `confirm=true`） |
| `sensitivity` | `powerplan_sensitivity_summary` | `[只读]` | 汇总批量扫参结果与龙卷风敏感度排序 |
| `compare` | `powerplan_compare_schemes` | `[只读]` | 最多 8 方案四维核心指标横向对比 |
| `report` | `powerplan_report_insights` | `[只读]` | 获取一页式综合评审简报与工程洞察（LCOE 瀑布/桑基/典型日） |

---

## 6. 快速 `curl` 联调验证示例

```bash
# 1. 初始化握手（响应头将返回 Mcp-Session-Id）
curl -i -X POST http://127.0.0.1:8866/mcp \
  -H "Content-Type: application/json" \
  -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-03-26","capabilities":{},"clientInfo":{"name":"curl","version":"1.0"}}}'

# 2. 获取工具清单（含模块前缀与 annotations 风险标注）
curl -s -X POST http://127.0.0.1:8866/mcp \
  -H "Content-Type: application/json" \
  -d '{"jsonrpc":"2.0","id":2,"method":"tools/list","params":{}}'

# 3. 调用系统状态工具
curl -s -X POST http://127.0.0.1:8866/mcp \
  -H "Content-Type: application/json" \
  -d '{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"powerplan_system_status","arguments":{}}}'
```
