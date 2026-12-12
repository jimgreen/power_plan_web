#!/usr/bin/env python3
"""考察站风-光-氢-储-柴联合规划系统 · 标准 MCP 服务核心模块。

核心特性：
1. 完整实现 MCP Streamable HTTP（2025-03-26 / 向下兼容 2024-11-05）JSON-RPC 2.0 协议引擎：
   支持 initialize、notifications/initialized、ping、tools/list、tools/call、
   resources/list、resources/templates/list、resources/read、prompts/list、prompts/get。
2. 统一工具命名与安全标注：
   通过统一适配层按模块自动生成 `powerplan_<module>_<action>` 工具名，
   并在标准 `annotations`、`_meta` 与 `description` 中清晰标注只读、写操作、控机任务与高危删除级别。
3. 上下文防溢出与高危护栏：
   8760 小时时序与结果曲线默认输出统计摘要或分页切片；删除/清理等不可逆操作强制要求 `confirm=true`。
"""

from __future__ import annotations

import json
import math
import os
import re
import secrets
import threading
import time
from collections import OrderedDict
from copy import deepcopy
from dataclasses import dataclass, field
from http import HTTPStatus
import http.client
from http.cookiejar import CookieJar
from pathlib import Path
from typing import Any, Callable
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlparse
from urllib.request import HTTPCookieProcessor, ProxyHandler, Request, build_opener

MCP_SERVER_NAME = "power-plan-mcp"
MCP_SERVER_VERSION = "1.0.0"
LATEST_PROTOCOL_VERSION = "2025-03-26"
SUPPORTED_PROTOCOL_VERSIONS = ("2025-03-26", "2024-11-05")

RISK_PREFIX_MAP = {
    "read_only": "[只读]",
    "write": "[写操作]",
    "control": "[控机/计算任务]",
    "destructive": "[高危写/删除]",
}

SENSITIVITY_PARAM_ENUM = [
    "load_scale",
    "wind_scale",
    "solar_scale",
    "diesel_price",
    "green_power_ratio_lower",
    "storage_cost_scale",
]

DEFAULT_LOCAL_ADMIN = {"id": 0, "username": "local", "role": "admin"}


class McpBackendError(RuntimeError):
    """后端业务调用异常（带 HTTP 状态码与错误码）。"""

    def __init__(self, message: str, status: int = 400, code: str = "backend_error", payload: Any = None) -> None:
        super().__init__(message)
        self.status = int(status)
        self.code = str(code or "backend_error")
        self.payload = payload


# =========================================================================
# 后端通信适配层：支持进程内直调（嵌入 server.py）与 HTTP 代理（独立运行）
# =========================================================================


class DirectServerAdapter:
    """进程内直接调用 server.py 路由函数，天然共享任务队列、缓存与运行态。"""

    def __init__(self, server_module: Any) -> None:
        self._server = server_module
        self._ts_summary_cache: OrderedDict[tuple[str, int, int], dict[str, Any]] = OrderedDict()
        self._ts_summary_lock = threading.Lock()

    def get_time_series_summary_fast(self, scheme: str) -> dict[str, Any] | None:
        """进程内零 JSON 序列化直通获取 8760h 时序摘要（按文件 mtime+size 缓存，免去 945KB JSON 往返）。"""
        store = getattr(self._server, "PLANNING_STORE", None)
        if store is None or not hasattr(store, "read_time_series"):
            return None
        try:
            wb_path = store.workbook_path(scheme)
            ts_path = wb_path.with_name("time_series.xlsx")
            target = ts_path if ts_path.exists() else wb_path
            st = target.stat()
            cache_key = (str(target), int(st.st_mtime_ns), int(st.st_size))
        except Exception:
            return None
        with self._ts_summary_lock:
            cached = self._ts_summary_cache.get(cache_key)
            if cached is not None:
                self._ts_summary_cache.move_to_end(cache_key)
                return deepcopy(cached)
        try:
            payload = store.read_time_series(scheme)
            rows = payload.get("time_series") if isinstance(payload, dict) else []
            summary = _summarize_time_series_rows(rows if isinstance(rows, list) else [])
        except Exception:
            return None
        with self._ts_summary_lock:
            self._ts_summary_cache[cache_key] = summary
            self._ts_summary_cache.move_to_end(cache_key)
            while len(self._ts_summary_cache) > 64:
                self._ts_summary_cache.popitem(last=False)
        return deepcopy(summary)

    def request_json(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        current_user: dict | None = None,
    ) -> dict[str, Any]:
        clean_method = method.upper()
        user = current_user if current_user is not None else DEFAULT_LOCAL_ADMIN
        query = urlencode(
            {k: v for k, v in (params or {}).items() if v is not None and v != ""},
            doseq=True,
        )
        body = json.dumps(json_body, ensure_ascii=False).encode("utf-8") if json_body is not None else b""

        if clean_method == "GET":
            status, _headers, resp_body = self._server.handle_api_path(path, query, current_user=user)
        elif clean_method == "POST":
            if path in {"/api/evaluation/control", "/api/planning/apply-weather-scenario"}:
                status, _headers, resp_body = self._server.handle_control_path(path, body, current_user=user)
            elif path.startswith("/api/planning/"):
                status, _headers, resp_body = self._server.handle_planning_api_path(path, "POST", body, current_user=user)
            elif path.startswith("/api/bridge/"):
                status, _headers, resp_body = self._server.handle_bridge_api_path(path, "POST", body, query, current_user=user)
            elif path.startswith("/api/incremental/"):
                status, _headers, resp_body = self._server.handle_incremental_api_path(path, "POST", body, query, current_user=user)
            elif path.startswith("/api/evaluation/"):
                status, _headers, resp_body = self._server.handle_evaluation_results_api_path(
                    path, "POST", body, query, current_user=user
                )
            else:
                status, _headers, resp_body = self._server.handle_control_path(path, body, current_user=user)
        elif clean_method == "PUT":
            if path.startswith("/api/planning/"):
                status, _headers, resp_body = self._server.handle_planning_api_path(path, "PUT", body, current_user=user)
            elif path.startswith("/api/reliability/"):
                status, _headers, resp_body = self._server.handle_reliability_api_path(
                    path, "PUT", body, query, current_user=user
                )
            else:
                raise McpBackendError(f"不支持的 PUT 路由: {path}", status=404, code="not_found")
        elif clean_method == "DELETE":
            if path.startswith("/api/planning/"):
                status, _headers, resp_body = self._server.handle_planning_api_path(path, "DELETE", b"", current_user=user)
            elif path.startswith("/api/bridge/"):
                status, _headers, resp_body = self._server.handle_bridge_api_path(path, "DELETE", b"", query, current_user=user)
            elif path.startswith("/api/incremental/"):
                status, _headers, resp_body = self._server.handle_incremental_api_path(path, "DELETE", b"", query, current_user=user)
            else:
                raise McpBackendError(f"不支持的 DELETE 路由: {path}", status=404, code="not_found")
        else:
            raise McpBackendError(f"不支持的 HTTP 方法: {clean_method}", status=405, code="method_not_allowed")

        parsed = _decode_json_bytes(resp_body)
        if int(status) >= 400:
            msg = str(parsed.get("message") or parsed.get("error") or f"后端接口返回 HTTP {int(status)}")
            raise McpBackendError(msg, status=int(status), code=str(parsed.get("error") or "http_error"), payload=parsed)
        return parsed


def _normalize_loopback_base_url(base_url: str) -> tuple[str, bool]:
    """将 localhost 规范化为 127.0.0.1，避免 Windows IPv6 (::1) 回退造成 2 秒延迟。"""
    clean = base_url.strip().rstrip("/")
    parsed = urlparse(clean)
    hostname = (parsed.hostname or "").lower()
    is_loopback = hostname in {"localhost", "127.0.0.1", "::1"}
    if hostname == "localhost":
        netloc = f"127.0.0.1:{parsed.port}" if parsed.port else "127.0.0.1"
        clean = parsed._replace(netloc=netloc).geturl().rstrip("/")
    return clean, is_loopback


class HttpServerAdapter:
    """通过 HTTP/1.1 Keep-Alive 连接复用代理调用 Power Plan Web 服务（绕过回环系统代理，并发无锁阻塞）。"""

    def __init__(
        self,
        base_url: str,
        *,
        username: str = "",
        password: str = "",
        bearer_token: str = "",
        timeout: float = 60.0,
    ) -> None:
        self.base_url, self._is_loopback = _normalize_loopback_base_url(base_url)
        self._parsed = urlparse(self.base_url)
        self._scheme = (self._parsed.scheme or "http").lower()
        self._host = self._parsed.hostname or "127.0.0.1"
        self._port = self._parsed.port or (443 if self._scheme == "https" else 80)
        self._base_path = self._parsed.path.rstrip("/")
        self.username = username.strip()
        self.password = password
        self.bearer_token = bearer_token.strip()
        self.timeout = float(timeout)
        self._jar = CookieJar()
        handlers: list[Any] = [HTTPCookieProcessor(self._jar)]
        if self._is_loopback:
            # 显式绕过本机代理设置，避免代理软件/PAC 劫持本地回环请求
            handlers.insert(0, ProxyHandler({}))
        self._opener = build_opener(*handlers)
        self._auth_lock = threading.Lock()
        self._logged_in = False
        self._cookie_header = ""
        self._tls = threading.local()

    def _get_conn(self) -> http.client.HTTPConnection:
        conn: http.client.HTTPConnection | None = getattr(self._tls, "conn", None)
        if conn is not None:
            return conn
        if self._scheme == "https":
            conn = http.client.HTTPSConnection(self._host, self._port, timeout=self.timeout)
        else:
            conn = http.client.HTTPConnection(self._host, self._port, timeout=self.timeout)
        self._tls.conn = conn
        return conn

    def _reset_conn(self) -> None:
        conn: http.client.HTTPConnection | None = getattr(self._tls, "conn", None)
        self._tls.conn = None
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass

    def is_healthy(self, timeout: float = 1.5) -> bool:
        try:
            conn_cls = http.client.HTTPSConnection if self._scheme == "https" else http.client.HTTPConnection
            conn = conn_cls(self._host, self._port, timeout=timeout)
            try:
                conn.request("GET", f"{self._base_path}/api/health", headers={"Connection": "close"})
                resp = conn.getresponse()
                resp.read()
                return int(resp.status) == 200
            finally:
                conn.close()
        except Exception:
            return False

    def _ensure_login(self, *, force: bool = False) -> None:
        if (self._logged_in and not force) or not self.username or not self.password:
            return
        with self._auth_lock:
            if self._logged_in and not force:
                return
            body = json.dumps({"username": self.username, "password": self.password}).encode("utf-8")
            req = Request(
                f"{self.base_url}/api/auth/login",
                data=body,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with self._opener.open(req, timeout=self.timeout) as resp:
                if int(getattr(resp, "status", 200)) < 400:
                    self._logged_in = True
                    cookies = [f"{c.name}={c.value}" for c in self._jar]
                    self._cookie_header = "; ".join(cookies)

    def request_json(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        current_user: dict | None = None,
    ) -> dict[str, Any]:
        del current_user
        query = urlencode(
            {k: v for k, v in (params or {}).items() if v is not None and v != ""},
            doseq=True,
        )
        req_target = f"{self._base_path}{path}" + (f"?{query}" if query else "")
        headers = {"Accept": "application/json", "Connection": "keep-alive"}
        if self.bearer_token:
            headers["Authorization"] = f"Bearer {self.bearer_token}"
        data: bytes | None = None
        if json_body is not None:
            data = json.dumps(json_body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            headers["Content-Type"] = "application/json"

        self._ensure_login()
        clean_method = method.upper()
        for attempt in range(2):
            if self._cookie_header:
                headers["Cookie"] = self._cookie_header
            try:
                conn = self._get_conn()
                conn.request(clean_method, req_target, body=data, headers=headers)
                resp = conn.getresponse()
                raw = resp.read()
                status = int(resp.status)
                if status == 401 and attempt == 0 and self.username and self.password:
                    self._ensure_login(force=True)
                    continue
                parsed = _decode_json_bytes(raw)
                if status >= 400:
                    msg = str(parsed.get("message") or parsed.get("error") or f"HTTP {status}")
                    raise McpBackendError(msg, status=status, code=str(parsed.get("error") or "http_error"), payload=parsed)
                return parsed
            except McpBackendError:
                raise
            except (http.client.HTTPException, OSError) as exc:
                self._reset_conn()
                if attempt == 0:
                    continue
                raise McpBackendError(f"无法连接 Power Plan Web 服务（{self.base_url}）：{exc}", status=502, code="unreachable") from exc
        raise McpBackendError("请求失败", status=500)


def _decode_json_bytes(raw: bytes) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw.decode("utf-8"))
        return parsed if isinstance(parsed, dict) else {"data": parsed}
    except Exception:
        return {"raw_text": raw.decode("utf-8", errors="replace")[:2000]}


# =========================================================================
# 数据精简与上下文防溢出辅助函数
# =========================================================================


def _safe_float(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        num = float(value)
        return num if math.isfinite(num) else None
    except (TypeError, ValueError):
        return None


def _summarize_time_series_rows(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """对 8760 小时时序数据计算精简统计摘要，避免一次性输出 8760 行撑爆 AI 上下文。"""
    fields = ("wind_speed", "solar_irradiance", "temperature", "load")
    stats: dict[str, dict[str, Any]] = {}
    for key in fields:
        vals = [v for row in rows if isinstance(row, dict) and (v := _safe_float(row.get(key))) is not None]
        if not vals:
            stats[key] = {"count": 0}
            continue
        total = sum(vals)
        stats[key] = {
            "count": len(vals),
            "min": round(min(vals), 4),
            "max": round(max(vals), 4),
            "avg": round(total / len(vals), 4),
            "sum": round(total, 2),
        }
    return {
        "row_count": len(rows),
        "first_datetime": rows[0].get("datetime", "") if rows else "",
        "last_datetime": rows[-1].get("datetime", "") if rows else "",
        "stats": stats,
    }


def _compact_status_payload(payload: dict[str, Any], *, max_logs: int = 25, include_daily_curves: bool = False) -> dict[str, Any]:
    """裁剪规划求解 / 方案评估 / 频率状态响应中的巨量曲线与冗长日志。"""
    out = deepcopy(payload)
    logs = out.get("logs")
    if isinstance(logs, list) and len(logs) > max_logs:
        out["logs_total_count"] = len(logs)
        out["logs"] = logs[-max_logs:]
    results = out.get("results")
    if isinstance(results, dict):
        curves = results.get("curves")
        if isinstance(curves, dict):
            summary_curves: dict[str, Any] = {}
            for key, items in curves.items():
                if not isinstance(items, list):
                    summary_curves[key] = items
                elif include_daily_curves and key != "green_hourly" and len(items) <= 400:
                    summary_curves[key] = items
                else:
                    summary_curves[key] = {"point_count": len(items), "omitted_for_brevity": True}
            results["curves"] = summary_curves
    # 频率 8760 表默认输出统计摘要而不是全部 8760 行
    freq_rows = out.get("frequency_8760_table")
    if isinstance(freq_rows, list) and len(freq_rows) > 48:
        out["frequency_8760_summary"] = _summarize_frequency_rows(freq_rows)
        out["frequency_8760_table_total_rows"] = len(freq_rows)
        out["frequency_8760_table"] = freq_rows[:12]
    return out


def _summarize_frequency_rows(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """从 8760 小时频率表中提炼最低频率 Nadir、最高频率 Peak 与越限统计。"""
    min_candidates: list[tuple[float, dict[str, Any]]] = []
    max_candidates: list[tuple[float, dict[str, Any]]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        low = _safe_float(row.get("仿真频率最小值") or row.get("频率最小值") or row.get("calculated_min_frequency_hz"))
        high = _safe_float(row.get("仿真频率最大值") or row.get("频率最大值") or row.get("calculated_max_frequency_hz"))
        if low is not None:
            min_candidates.append((low, row))
        if high is not None:
            max_candidates.append((high, row))
    summary: dict[str, Any] = {"total_hours": len(rows)}
    if min_candidates:
        worst_low, worst_low_row = min(min_candidates, key=lambda x: x[0])
        summary["min_frequency_hz"] = round(worst_low, 4)
        summary["worst_min_hour"] = worst_low_row.get("时间") or worst_low_row.get("序号") or ""
        summary["below_49_5hz_hours"] = sum(1 for val, _ in min_candidates if val < 49.5)
    if max_candidates:
        worst_high, worst_high_row = max(max_candidates, key=lambda x: x[0])
        summary["max_frequency_hz"] = round(worst_high, 4)
        summary["worst_max_hour"] = worst_high_row.get("时间") or worst_high_row.get("序号") or ""
        summary["above_50_5hz_hours"] = sum(1 for val, _ in max_candidates if val > 50.5)
    return summary


def _require_confirm(args: dict[str, Any], action_desc: str) -> None:
    if not bool(args.get("confirm")):
        raise ValueError(f"高危操作拦截：{action_desc} 属于不可逆操作，必须显式传入 confirm=true 确认执行。")


# =========================================================================
# 工具、资源、提示词注册与 MCP JSON-RPC 2.0 调度引擎
# =========================================================================


@dataclass
class McpToolSpec:
    name: str
    module: str
    action: str
    title: str
    description: str
    risk_level: str
    input_schema: dict[str, Any]
    handler: Callable[[dict[str, Any], dict | None], Any]
    requires_confirm: bool = False
    open_world: bool = False
    destructive_override: bool | None = None

    def to_mcp_dict(self) -> dict[str, Any]:
        is_read_only = self.risk_level == "read_only"
        is_destructive = (
            bool(self.destructive_override)
            if self.destructive_override is not None
            else self.risk_level == "destructive"
        )
        prefix = RISK_PREFIX_MAP.get(self.risk_level, "")
        full_desc = f"{prefix} {self.description}".strip()
        if self.requires_confirm and "confirm=true" not in full_desc:
            full_desc += "（不可逆操作，必须显式传入 confirm=true）"
        return {
            "name": self.name,
            "description": full_desc,
            "inputSchema": self.input_schema,
            "annotations": {
                "title": self.title,
                "readOnlyHint": is_read_only,
                "destructiveHint": is_destructive,
                "idempotentHint": is_read_only,
                "openWorldHint": bool(self.open_world),
            },
            "_meta": {
                "module": self.module,
                "action": self.action,
                "risk_level": self.risk_level,
                "requires_confirm": bool(self.requires_confirm),
            },
        }


@dataclass
class McpResourceSpec:
    uri: str
    name: str
    description: str
    mime_type: str = "application/json"
    is_template: bool = False
    handler: Callable[[str, dict | None], tuple[str, str]] | None = None


@dataclass
class McpPromptSpec:
    name: str
    description: str
    arguments: list[dict[str, Any]] = field(default_factory=list)
    builder: Callable[[dict[str, Any]], list[dict[str, Any]]] | None = None


class PowerPlanMcpServer:
    """Power Plan 标准 MCP 服务注册表与 JSON-RPC 2.0 分发器（支持 Streamable HTTP 与 stdio）。"""

    def __init__(self, adapter: DirectServerAdapter | HttpServerAdapter, *, prefix: str = "powerplan") -> None:
        self.adapter = adapter
        self.prefix = prefix.strip("_")
        self._tools: OrderedDict[str, McpToolSpec] = OrderedDict()
        self._resources: list[McpResourceSpec] = []
        self._prompts: OrderedDict[str, McpPromptSpec] = OrderedDict()
        self._sessions: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._sessions_lock = threading.Lock()
        self._max_sessions = 512
        self._register_all_tools()
        self._register_all_resources()
        self._register_all_prompts()
        self._cached_tools_list: list[dict[str, Any]] = [spec.to_mcp_dict() for spec in self._tools.values()]

    # ---------- 注册辅助 ----------

    def register_tool(
        self,
        *,
        module: str,
        action: str,
        title: str,
        description: str,
        risk_level: str,
        input_schema: dict[str, Any],
        handler: Callable[[dict[str, Any], dict | None], Any],
        requires_confirm: bool = False,
        open_world: bool = False,
        destructive_override: bool | None = None,
    ) -> McpToolSpec:
        """统一适配层自动拼接 `<prefix>_<module>_<action>` 工具名并附加标准风险标注。"""
        tool_name = f"{self.prefix}_{module}_{action}"
        spec = McpToolSpec(
            name=tool_name,
            module=module,
            action=action,
            title=title,
            description=description,
            risk_level=risk_level,
            input_schema=input_schema,
            handler=handler,
            requires_confirm=requires_confirm,
            open_world=open_world,
            destructive_override=destructive_override,
        )
        self._tools[tool_name] = spec
        return spec

    def tool_names(self) -> list[str]:
        return list(self._tools.keys())

    def tool_count(self) -> int:
        return len(self._tools)

    # ---------- 会话管理（Streamable HTTP） ----------

    def create_session(self, protocol_version: str) -> str:
        sid = secrets.token_hex(16)
        with self._sessions_lock:
            self._sessions[sid] = {
                "created_at": time.time(),
                "last_seen": time.time(),
                "protocol_version": protocol_version,
            }
            self._sessions.move_to_end(sid)
            while len(self._sessions) > self._max_sessions:
                self._sessions.popitem(last=False)
        return sid

    def touch_session(self, session_id: str) -> bool:
        if not session_id:
            return False
        with self._sessions_lock:
            info = self._sessions.get(session_id)
            if not info:
                return False
            info["last_seen"] = time.time()
            self._sessions.move_to_end(session_id)
            return True

    def delete_session(self, session_id: str) -> bool:
        if not session_id:
            return False
        with self._sessions_lock:
            return self._sessions.pop(session_id, None) is not None

    # ---------- 协议核心处理：JSON-RPC 2.0 ----------

    def handle_jsonrpc_message(
        self,
        message: Any,
        *,
        current_user: dict | None = None,
        session_id: str = "",
    ) -> tuple[Any | None, str, str]:
        """处理单条或批量 JSON-RPC 2.0 请求。

        返回 `(response_payload_or_None, resolved_session_id, protocol_version)`。
        若请求全为通知（无 `id`），则 `response_payload_or_None` 为 `None`（HTTP 返回 202）。
        """
        if isinstance(message, list):
            if not message:
                return (
                    _jsonrpc_error(None, -32600, "Invalid Request: 空批量请求"),
                    session_id,
                    LATEST_PROTOCOL_VERSION,
                )
            responses: list[dict[str, Any]] = []
            resolved_sid = session_id
            resolved_ver = LATEST_PROTOCOL_VERSION
            for item in message:
                resp, resolved_sid, resolved_ver = self._handle_single_rpc(
                    item, current_user=current_user, session_id=resolved_sid
                )
                if resp is not None:
                    responses.append(resp)
            return (responses if responses else None), resolved_sid, resolved_ver
        return self._handle_single_rpc(message, current_user=current_user, session_id=session_id)

    def _handle_single_rpc(
        self,
        req: Any,
        *,
        current_user: dict | None = None,
        session_id: str = "",
    ) -> tuple[dict[str, Any] | None, str, str]:
        if not isinstance(req, dict) or req.get("jsonrpc") != "2.0" or not isinstance(req.get("method"), str):
            return (
                _jsonrpc_error(req.get("id") if isinstance(req, dict) else None, -32600, "Invalid JSON-RPC 2.0 Request"),
                session_id,
                LATEST_PROTOCOL_VERSION,
            )
        req_id = req.get("id")
        is_notification = "id" not in req
        method = str(req["method"])
        params = req.get("params") if isinstance(req.get("params"), dict) else {}
        if session_id:
            self.touch_session(session_id)

        if method == "initialize":
            client_ver = str(params.get("protocolVersion") or LATEST_PROTOCOL_VERSION)
            negotiated = client_ver if client_ver in SUPPORTED_PROTOCOL_VERSIONS else LATEST_PROTOCOL_VERSION
            new_sid = session_id or self.create_session(negotiated)
            result = {
                "protocolVersion": negotiated,
                "capabilities": {
                    "tools": {"listChanged": False},
                    "resources": {"subscribe": False, "listChanged": False},
                    "prompts": {"listChanged": False},
                },
                "serverInfo": {
                    "name": MCP_SERVER_NAME,
                    "title": "考察站风-光-氢-储-柴联合规划系统 MCP 服务",
                    "version": MCP_SERVER_VERSION,
                },
                "instructions": (
                    "本 MCP 服务封装了考察站风-光-氢-储-柴联合规划系统的全流程业务能力。"
                    "所有工具均带 `powerplan_<module>_<action>` 模块前缀；"
                    "调用标有 [控机/计算任务] 或 [高危写/删除] 的工具前请先核对目标方案名与影响范围，"
                    "删除/清理操作必须显式传入 confirm=true。"
                ),
            }
            return (None if is_notification else _jsonrpc_result(req_id, result)), new_sid, negotiated

        if method in {"notifications/initialized", "notifications/cancelled"}:
            return None, session_id, LATEST_PROTOCOL_VERSION

        if method == "ping":
            return (None if is_notification else _jsonrpc_result(req_id, {})), session_id, LATEST_PROTOCOL_VERSION

        if method == "tools/list":
            return (None if is_notification else _jsonrpc_result(req_id, {"tools": self._cached_tools_list})), session_id, LATEST_PROTOCOL_VERSION

        if method == "tools/call":
            tool_name = str(params.get("name") or "").strip()
            arguments = params.get("arguments")
            if arguments is None:
                arguments = {}
            if not isinstance(arguments, dict):
                return (
                    None if is_notification else _jsonrpc_error(req_id, -32602, "tools/call 参数 arguments 必须为 JSON 对象")
                ), session_id, LATEST_PROTOCOL_VERSION
            spec = self._tools.get(tool_name)
            if spec is None:
                return (
                    None if is_notification else _jsonrpc_error(req_id, -32601, f"未找到 MCP 工具: {tool_name}")
                ), session_id, LATEST_PROTOCOL_VERSION
            try:
                output = spec.handler(arguments, current_user)
                structured = output if isinstance(output, dict) else {"result": output}
                text_body = json.dumps(structured, ensure_ascii=False, separators=(",", ":"))
                call_result = {
                    "content": [{"type": "text", "text": text_body}],
                    "structuredContent": structured,
                    "isError": False,
                }
            except (McpBackendError, ValueError, FileNotFoundError, KeyError, TypeError) as exc:
                err_obj: dict[str, Any] = {"ok": False, "error": str(exc)}
                if isinstance(exc, McpBackendError):
                    err_obj["status"] = exc.status
                    err_obj["code"] = exc.code
                call_result = {
                    "content": [{"type": "text", "text": json.dumps(err_obj, ensure_ascii=False, separators=(",", ":"))}],
                    "structuredContent": err_obj,
                    "isError": True,
                }
            except Exception as exc:
                err_obj = {"ok": False, "error": f"工具执行内部错误: {exc}"}
                call_result = {
                    "content": [{"type": "text", "text": json.dumps(err_obj, ensure_ascii=False, separators=(",", ":"))}],
                    "structuredContent": err_obj,
                    "isError": True,
                }
            return (None if is_notification else _jsonrpc_result(req_id, call_result)), session_id, LATEST_PROTOCOL_VERSION

        if method == "resources/list":
            items = [
                {
                    "uri": r.uri,
                    "name": r.name,
                    "description": r.description,
                    "mimeType": r.mime_type,
                }
                for r in self._resources
                if not r.is_template
            ]
            return (None if is_notification else _jsonrpc_result(req_id, {"resources": items})), session_id, LATEST_PROTOCOL_VERSION

        if method == "resources/templates/list":
            items = [
                {
                    "uriTemplate": r.uri,
                    "name": r.name,
                    "description": r.description,
                    "mimeType": r.mime_type,
                }
                for r in self._resources
                if r.is_template
            ]
            return (
                None if is_notification else _jsonrpc_result(req_id, {"resourceTemplates": items})
            ), session_id, LATEST_PROTOCOL_VERSION

        if method == "resources/read":
            uri = str(params.get("uri") or "").strip()
            if not uri:
                return (
                    None if is_notification else _jsonrpc_error(req_id, -32602, "resources/read 缺少必填参数 uri")
                ), session_id, LATEST_PROTOCOL_VERSION
            try:
                mime_type, text = self._read_resource(uri, current_user)
                res_result = {"contents": [{"uri": uri, "mimeType": mime_type, "text": text}]}
                return (
                    None if is_notification else _jsonrpc_result(req_id, res_result)
                ), session_id, LATEST_PROTOCOL_VERSION
            except (McpBackendError, ValueError, FileNotFoundError) as exc:
                return (
                    None if is_notification else _jsonrpc_error(req_id, -32002, f"读取资源失败: {exc}")
                ), session_id, LATEST_PROTOCOL_VERSION

        if method == "prompts/list":
            items = [
                {
                    "name": p.name,
                    "description": p.description,
                    "arguments": p.arguments,
                }
                for p in self._prompts.values()
            ]
            return (None if is_notification else _jsonrpc_result(req_id, {"prompts": items})), session_id, LATEST_PROTOCOL_VERSION

        if method == "prompts/get":
            name = str(params.get("name") or "").strip()
            p_args = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
            spec = self._prompts.get(name)
            if spec is None or spec.builder is None:
                return (
                    None if is_notification else _jsonrpc_error(req_id, -32602, f"未找到 Prompt 模板: {name}")
                ), session_id, LATEST_PROTOCOL_VERSION
            messages = spec.builder(p_args)
            return (
                None if is_notification else _jsonrpc_result(req_id, {"description": spec.description, "messages": messages})
            ), session_id, LATEST_PROTOCOL_VERSION

        return (
            None if is_notification else _jsonrpc_error(req_id, -32601, f"不支持的 MCP 方法: {method}")
        ), session_id, LATEST_PROTOCOL_VERSION

    # ---------- HTTP (Streamable HTTP) 处理器 ----------

    def handle_http_post(
        self,
        body: bytes,
        *,
        headers: dict[str, str] | Any | None = None,
        current_user: dict | None = None,
    ) -> tuple[int, dict[str, str], bytes]:
        """处理 Streamable HTTP `POST /mcp` 或 `POST /api/mcp`。"""
        hdr_get = _make_header_getter(headers)
        session_id = hdr_get("Mcp-Session-Id").strip()
        accept = hdr_get("Accept").lower()
        try:
            raw_text = body.decode("utf-8") if body else ""
            payload = json.loads(raw_text) if raw_text.strip() else None
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            err = _jsonrpc_error(None, -32700, f"Parse error: {exc}")
            return self._http_json_reply(HTTPStatus.BAD_REQUEST, err, session_id=session_id)

        if payload is None:
            err = _jsonrpc_error(None, -32600, "Invalid Request: 请求体不能为空")
            return self._http_json_reply(HTTPStatus.BAD_REQUEST, err, session_id=session_id)

        resp_payload, out_sid, proto_ver = self.handle_jsonrpc_message(
            payload,
            current_user=current_user,
            session_id=session_id,
        )
        base_headers = {
            "Cache-Control": "no-store",
            "MCP-Protocol-Version": proto_ver,
        }
        if out_sid:
            base_headers["Mcp-Session-Id"] = out_sid

        if resp_payload is None:
            base_headers["Content-Type"] = "text/plain; charset=utf-8"
            return int(HTTPStatus.ACCEPTED), base_headers, b""

        # 若客户端显式只要求 text/event-stream（未包含 application/json），封装为标准单事件 SSE 流
        if "text/event-stream" in accept and "application/json" not in accept and "*/*" not in accept:
            base_headers["Content-Type"] = "text/event-stream; charset=utf-8"
            sse_data = json.dumps(resp_payload, ensure_ascii=False, separators=(",", ":"))
            return int(HTTPStatus.OK), base_headers, f"event: message\ndata: {sse_data}\n\n".encode("utf-8")

        return self._http_json_reply(HTTPStatus.OK, resp_payload, extra_headers=base_headers)

    def handle_http_get(self, *, headers: dict[str, str] | Any | None = None) -> tuple[int, dict[str, str], bytes]:
        """处理 `GET /mcp` / `GET /api/mcp`（返回端点元信息，帮助排查与服务发现）。"""
        del headers
        info = {
            "ok": True,
            "server": MCP_SERVER_NAME,
            "version": MCP_SERVER_VERSION,
            "transport": "streamable-http",
            "protocol_versions": list(SUPPORTED_PROTOCOL_VERSIONS),
            "endpoints": ["/mcp", "/api/mcp"],
            "tool_count": self.tool_count(),
            "resource_count": len(self._resources),
            "prompt_count": len(self._prompts),
            "hint": "请使用 POST /mcp 或 POST /api/mcp 发送标准 MCP JSON-RPC 2.0 请求（如 initialize / tools/list / tools/call）。",
        }
        return self._http_json_reply(HTTPStatus.OK, info)

    def handle_http_delete(self, *, headers: dict[str, str] | Any | None = None) -> tuple[int, dict[str, str], bytes]:
        """处理 `DELETE /mcp` / `DELETE /api/mcp` 主动注销会话。"""
        hdr_get = _make_header_getter(headers)
        sid = hdr_get("Mcp-Session-Id").strip()
        deleted = self.delete_session(sid)
        return self._http_json_reply(HTTPStatus.OK, {"ok": True, "session_deleted": deleted})

    def _http_json_reply(
        self,
        status: HTTPStatus | int,
        payload: Any,
        *,
        session_id: str = "",
        extra_headers: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, str], bytes]:
        headers = {
            "Content-Type": "application/json; charset=utf-8",
            "Cache-Control": "no-store",
            "MCP-Protocol-Version": LATEST_PROTOCOL_VERSION,
        }
        if session_id:
            headers["Mcp-Session-Id"] = session_id
        if extra_headers:
            headers.update(extra_headers)
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        return int(status), headers, body

    # =========================================================================
    # 全部 31 个带模块前缀的业务工具注册
    # =========================================================================

    def _register_all_tools(self) -> None:
        # -------------------- 1. 系统与任务（system / tasks） --------------------
        self.register_tool(
            module="system",
            action="status",
            title="系统状态与求解器诊断",
            description="获取系统健康状态、求解器可用性（MOSEK/Gurobi/CPLEX/SciPy）、方案数与任务概况。",
            risk_level="read_only",
            input_schema={"type": "object", "properties": {}, "additionalProperties": False},
            handler=self._tool_system_status,
        )
        self.register_tool(
            module="tasks",
            action="list",
            title="查询后台任务列表",
            description="列出规划求解、方案评估、频率计算、供电可靠性 4 类后台任务的状态、耗时与排队情况，支持按类型或方案筛选。",
            risk_level="read_only",
            input_schema={
                "type": "object",
                "properties": {
                    "task_type": {
                        "type": "string",
                        "enum": ["", "optimization", "evaluation", "frequency", "reliability"],
                        "description": "可选：按任务类型过滤",
                    },
                    "scheme": {"type": "string", "description": "可选：按方案名过滤"},
                },
                "additionalProperties": False,
            },
            handler=self._tool_tasks_list,
        )
        self.register_tool(
            module="tasks",
            action="control",
            title="控制后台计算任务",
            description="统一启动、加入排队、停止或移出队列（optimization/evaluation/frequency/reliability）。停止正在运行的计算任务会中止当前求解进程。",
            risk_level="control",
            destructive_override=True,
            input_schema={
                "type": "object",
                "required": ["action", "task_type", "scheme"],
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["start", "queue", "stop", "cancel_queue"],
                        "description": "操作类型：start 启动 / queue 排队 / stop 停止 / cancel_queue 移出队列",
                    },
                    "task_type": {
                        "type": "string",
                        "enum": ["optimization", "evaluation", "frequency", "reliability"],
                        "description": "任务类型",
                    },
                    "scheme": {"type": "string", "description": "目标规划方案名称"},
                    "result": {"type": "string", "description": "可选：结果文件名（如 opt_results.xlsx），评估/频率/可靠性任务建议提供"},
                },
                "additionalProperties": False,
            },
            handler=self._tool_tasks_control,
        )

        # -------------------- 2. 方案管理（scheme） --------------------
        self.register_tool(
            module="scheme",
            action="list",
            title="列出所有规划方案",
            description="列出当前账号可见的全部规划方案名称、归属、共享对象及更新时间。",
            risk_level="read_only",
            input_schema={"type": "object", "properties": {}, "additionalProperties": False},
            handler=self._tool_scheme_list,
        )
        self.register_tool(
            module="scheme",
            action="get",
            title="读取方案参数详情",
            description="读取指定方案的规划参数、8 类设备参数、装机容量上限、校验告警与 8760h 时序统计摘要（不含 8760 原始明细行以防上下文溢出）。",
            risk_level="read_only",
            input_schema={
                "type": "object",
                "required": ["scheme"],
                "properties": {
                    "scheme": {"type": "string", "description": "规划方案名称"},
                    "include_time_series_summary": {
                        "type": "boolean",
                        "default": True,
                        "description": "是否附带 8760h 风/光/温/荷极值与均值统计摘要",
                    },
                },
                "additionalProperties": False,
            },
            handler=self._tool_scheme_get,
        )
        self.register_tool(
            module="scheme",
            action="time_series",
            title="分页读取 8760h 时序数据",
            description="按小时区间（最多单次 240 行）或按月份切片读取方案的风速、太阳辐照、温度与负荷时序明细，并附带全局统计。",
            risk_level="read_only",
            input_schema={
                "type": "object",
                "required": ["scheme"],
                "properties": {
                    "scheme": {"type": "string", "description": "规划方案名称"},
                    "start_hour": {"type": "integer", "minimum": 1, "maximum": 8760, "default": 1, "description": "起始小时序号（1–8760）"},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 240, "default": 24, "description": "返回行数上限（1–240，默认 24）"},
                    "month": {"type": "integer", "minimum": 1, "maximum": 12, "description": "可选：按月份（1–12）筛选后再按 limit 截取"},
                },
                "additionalProperties": False,
            },
            handler=self._tool_scheme_time_series,
        )
        self.register_tool(
            module="scheme",
            action="create_or_copy",
            title="新建或复制规划方案",
            description="创建一个全新默认规划方案，或基于已有源方案（source）完整复制派生新方案。",
            risk_level="write",
            input_schema={
                "type": "object",
                "required": ["name"],
                "properties": {
                    "name": {"type": "string", "description": "新方案名称（支持中英文、数字、连字符与下划线）"},
                    "source": {"type": "string", "description": "可选：若填写则从该已有方案复制"},
                    "overwrite": {"type": "boolean", "default": False, "description": "复制时若目标已存在是否覆盖（默认 false）"},
                },
                "additionalProperties": False,
            },
            handler=self._tool_scheme_create_or_copy,
        )
        self.register_tool(
            module="scheme",
            action="update_parameters",
            title="局部更新方案参数",
            description=(
                "局部修改规划参数（planning_parameters）或指定设备表（diesel_generators / wind_turbines / "
                "photovoltaic / storage_pcs / storage_battery_packs / hydrogen_electrolyzers / hydrogen_tanks / "
                "fuel_cells）字段。自动先读取原方案再合并保存，不会清空未传入的其他表和 8760 时序数据。"
            ),
            risk_level="write",
            input_schema={
                "type": "object",
                "required": ["scheme"],
                "properties": {
                    "scheme": {"type": "string", "description": "要修改的方案名称"},
                    "planning_parameters_patch": {
                        "type": "object",
                        "description": "规划参数键值补丁，例如 {\"diesel_price\": 9.5, \"green_power_ratio_lower\": 0.8}",
                    },
                    "device_updates": {
                        "type": "object",
                        "description": "可选：按设备表名整体替换或更新对应行列表（如 wind_turbines / storage_pcs 等）",
                    },
                },
                "additionalProperties": False,
            },
            handler=self._tool_scheme_update_parameters,
        )
        self.register_tool(
            module="scheme",
            action="manage",
            title="重命名、共享或删除方案",
            description="对方案执行重命名（rename）、分享（share）、取消分享（unshare）或永久删除（delete）。执行 delete 时会删除整个方案目录及结果。",
            risk_level="destructive",
            requires_confirm=True,
            input_schema={
                "type": "object",
                "required": ["action", "scheme"],
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["rename", "share", "unshare", "delete"],
                        "description": "管理动作",
                    },
                    "scheme": {"type": "string", "description": "目标方案名称"},
                    "target_name": {"type": "string", "description": "action=rename 时的目标新名称"},
                    "username": {"type": "string", "description": "action=share/unshare 时的目标用户名"},
                    "confirm": {"type": "boolean", "default": False, "description": "执行 delete 时必须显式传 true"},
                },
                "additionalProperties": False,
            },
            handler=self._tool_scheme_manage,
        )

        # -------------------- 3. 气象与曲线（weather / curve） --------------------
        self.register_tool(
            module="weather",
            action="geocode",
            title="地名与经纬度互查",
            description="输入站点地名查询经纬度，或输入经纬度反查地名，用于拉取 NASA POWER 气象前定位坐标。",
            risk_level="read_only",
            open_world=True,
            input_schema={
                "type": "object",
                "properties": {
                    "place": {"type": "string", "description": "正向查询：地名关键词，例如“南极秦岭站”或“中山站”"},
                    "latitude": {"type": "number", "description": "反向查询：纬度（-90 到 90）"},
                    "longitude": {"type": "number", "description": "反向查询：经度（-180 到 180）"},
                },
                "additionalProperties": False,
            },
            handler=self._tool_weather_geocode,
        )
        self.register_tool(
            module="weather",
            action="fetch_history",
            title="拉取 NASA POWER 8760h 历史气象",
            description="按经纬度与年份从 NASA POWER 拉取全年 8760h 风速、太阳辐照与环境温度；若指定 apply_to_scheme，将直接写入该方案的时序数据并保存。",
            risk_level="write",
            open_world=True,
            input_schema={
                "type": "object",
                "required": ["latitude", "longitude", "year"],
                "properties": {
                    "latitude": {"type": "number", "minimum": -90, "maximum": 90, "description": "站点纬度（南纬为负）"},
                    "longitude": {"type": "number", "minimum": -180, "maximum": 180, "description": "站点经度（西经为负）"},
                    "year": {"type": "integer", "minimum": 1981, "maximum": 2030, "description": "历史气象年份（如 2023）"},
                    "apply_to_scheme": {"type": "string", "description": "可选：若提供方案名，自动将拉取的气象写入该方案并保存"},
                },
                "additionalProperties": False,
            },
            handler=self._tool_weather_fetch_history,
        )
        self.register_tool(
            module="curve",
            action="generate_load",
            title="生成 8760h 负荷曲线",
            description="按指定模式及最小/最大/平均负荷特征生成全年 8760h 负荷曲线，并支持直接写入指定方案（apply_to_scheme）。",
            risk_level="write",
            input_schema={
                "type": "object",
                "properties": {
                    "mode": {
                        "type": "string",
                        "enum": ["random", "scale"],
                        "default": "random",
                        "description": "生成模式：random 随机典型负荷 / scale 基于方案原负荷缩放",
                    },
                    "min_kw": {"type": "number", "minimum": 0, "description": "最小负荷 (kW)"},
                    "max_kw": {"type": "number", "minimum": 0, "description": "最大峰值负荷 (kW)"},
                    "average_kw": {"type": "number", "minimum": 0, "description": "平均负荷 (kW)"},
                    "apply_to_scheme": {"type": "string", "description": "可选：直接写入该方案并保存"},
                },
                "additionalProperties": False,
            },
            handler=self._tool_curve_generate_load,
        )
        self.register_tool(
            module="weather",
            action="apply_extreme_scenario",
            title="派生南极极端气象工况方案",
            description="在基准方案上叠加降温偏置、风速缩放、积雪辐照衰减、切出风速及极寒采暖负荷耦合，派生新的极端工况方案并可选直接加入求解队列。",
            risk_level="control",
            input_schema={
                "type": "object",
                "required": ["base_scheme"],
                "properties": {
                    "base_scheme": {"type": "string", "description": "基准规划方案名称"},
                    "scenario_tag": {"type": "string", "default": "extreme_wx", "description": "派生方案后缀标签"},
                    "temp_offset_c": {"type": "number", "default": -15.0, "description": "气温偏置 (°C，降温为负值)"},
                    "wind_scale": {"type": "number", "default": 1.25, "minimum": 0.05, "maximum": 3.0, "description": "风速缩放倍数"},
                    "snow_attenuation_pct": {"type": "number", "default": 60.0, "minimum": 0, "maximum": 98, "description": "积雪/暴风雪辐照衰减百分比 (%)"},
                    "cutout_wind_ms": {"type": "number", "default": 25.0, "minimum": 12, "maximum": 45, "description": "风机切出风速阈值 (m/s)"},
                    "enable_heating_coupling": {"type": "boolean", "default": True, "description": "是否启用极寒采暖负荷耦合"},
                    "auto_queue": {"type": "boolean", "default": False, "description": "生成后是否立即加入规划求解队列"},
                },
                "additionalProperties": False,
            },
            handler=self._tool_weather_apply_extreme_scenario,
        )

        # -------------------- 4. 规划求解（opt） --------------------
        self.register_tool(
            module="opt",
            action="precheck",
            title="规划求解前可行性预检",
            description="在启动耗时 MILP 优化前，快速检查方案参数完整性、SOC 上下限、设备容量上限与构网储能频率约束可行性。",
            risk_level="read_only",
            input_schema={
                "type": "object",
                "required": ["scheme"],
                "properties": {"scheme": {"type": "string", "description": "要预检的方案名称"}},
                "additionalProperties": False,
            },
            handler=self._tool_opt_precheck,
        )
        self.register_tool(
            module="opt",
            action="control",
            title="启停或排队 MILP 规划求解",
            description="对指定方案启动（start）、排队（queue）、停止（stop）或移出队列（cancel_queue）MILP 联合规划求解；支持可选同步等待直至完成。",
            risk_level="control",
            destructive_override=True,
            input_schema={
                "type": "object",
                "required": ["action", "scheme"],
                "properties": {
                    "action": {"type": "string", "enum": ["start", "queue", "stop", "cancel_queue"], "description": "控制指令"},
                    "scheme": {"type": "string", "description": "目标规划方案名称"},
                    "wait": {"type": "boolean", "default": False, "description": "仅 action=start 时有效：是否轮询等待求解结束"},
                    "timeout_seconds": {"type": "integer", "minimum": 5, "maximum": 1800, "default": 120, "description": "wait=true 时的最长等待秒数"},
                },
                "additionalProperties": False,
            },
            handler=self._tool_opt_control,
        )
        self.register_tool(
            module="opt",
            action="status",
            title="查询规划求解状态与结果",
            description="查询指定方案的规划求解运行状态、进度、最新日志、装机配置、度电成本及经济/安全指标摘要。",
            risk_level="read_only",
            input_schema={
                "type": "object",
                "required": ["scheme"],
                "properties": {
                    "scheme": {"type": "string", "description": "规划方案名称"},
                    "max_logs": {"type": "integer", "minimum": 0, "maximum": 100, "default": 20, "description": "返回最新日志条数"},
                },
                "additionalProperties": False,
            },
            handler=self._tool_opt_status,
        )

        # -------------------- 5. 方案评估（eval） --------------------
        self.register_tool(
            module="eval",
            action="list_results",
            title="列出方案评估结果文件",
            description="列出指定方案下的全部结果工作簿（opt_results.xlsx 及各 *_results.xlsx）、过期标记及当前装机台数配置。",
            risk_level="read_only",
            input_schema={
                "type": "object",
                "required": ["scheme"],
                "properties": {
                    "scheme": {"type": "string", "description": "规划方案名称"},
                    "filename": {"type": "string", "description": "可选：指定要查看装机配置的结果文件名"},
                },
                "additionalProperties": False,
            },
            handler=self._tool_eval_list_results,
        )
        self.register_tool(
            module="eval",
            action="control",
            title="启停或排队固定装机方案评估",
            description="对指定方案和结果文件启动（start）、排队（queue）、停止（stop）或移出队列（cancel_queue）固定装机运行评估。",
            risk_level="control",
            destructive_override=True,
            input_schema={
                "type": "object",
                "required": ["action", "scheme"],
                "properties": {
                    "action": {"type": "string", "enum": ["start", "queue", "stop", "cancel_queue"]},
                    "scheme": {"type": "string", "description": "规划方案名称"},
                    "filename": {"type": "string", "default": "opt_results.xlsx", "description": "目标结果文件名"},
                },
                "additionalProperties": False,
            },
            handler=self._tool_eval_control,
        )
        self.register_tool(
            module="eval",
            action="manage_result",
            title="复制、重命名、保存或删除评估结果",
            description="管理方案下的评估结果工作簿（copy / rename / save / delete）；其中 delete 会永久删除结果文件及曲线缓存。",
            risk_level="destructive",
            requires_confirm=True,
            input_schema={
                "type": "object",
                "required": ["action", "scheme", "filename"],
                "properties": {
                    "action": {"type": "string", "enum": ["copy", "rename", "save", "delete"]},
                    "scheme": {"type": "string", "description": "规划方案名称"},
                    "filename": {"type": "string", "description": "源结果文件名（如 case1_results.xlsx）"},
                    "target_name": {"type": "string", "description": "copy/rename 时的目标显示名"},
                    "planning_result_rows": {
                        "type": "array",
                        "items": {"type": "object"},
                        "description": "可选：action=save 时更新的装机台数配置行",
                    },
                    "confirm": {"type": "boolean", "default": False, "description": "执行 delete 时必须显式传 true"},
                },
                "additionalProperties": False,
            },
            handler=self._tool_eval_manage_result,
        )
        self.register_tool(
            module="eval",
            action="status",
            title="查询方案评估状态与指标摘要",
            description="读取指定方案和结果文件的评估运行状态、装机容量、经济性与安全性汇总表及最新日志。",
            risk_level="read_only",
            input_schema={
                "type": "object",
                "required": ["scheme"],
                "properties": {
                    "scheme": {"type": "string", "description": "规划方案名称"},
                    "filename": {"type": "string", "description": "可选：结果文件名"},
                    "max_logs": {"type": "integer", "minimum": 0, "maximum": 100, "default": 20},
                },
                "additionalProperties": False,
            },
            handler=self._tool_eval_status,
        )

        # -------------------- 6. 供电可靠性（reliability） --------------------
        self.register_tool(
            module="reliability",
            action="parameters",
            title="读取或更新供电可靠性参数",
            description="读取（action=get）或局部更新（action=update）供电可靠性仿真参数（模拟年数、故障率、MTTR、极寒降额系数等）。",
            risk_level="write",
            input_schema={
                "type": "object",
                "required": ["action", "scheme"],
                "properties": {
                    "action": {"type": "string", "enum": ["get", "update"], "description": "get 读取 / update 合并保存"},
                    "scheme": {"type": "string", "description": "规划方案名称"},
                    "filename": {"type": "string", "description": "可选：关联的结果文件名"},
                    "parameters_patch": {
                        "type": "object",
                        "description": "action=update 时要更新的可靠性参数字段（自动与原参数合并）",
                    },
                },
                "additionalProperties": False,
            },
            handler=self._tool_reliability_parameters,
        )
        self.register_tool(
            module="reliability",
            action="control",
            title="启停供电可靠性评估",
            description="对指定方案启动（start）、排队（queue）或停止（stop）N-1 压力测试与序贯蒙特卡洛供电可靠性评估。",
            risk_level="control",
            destructive_override=True,
            input_schema={
                "type": "object",
                "required": ["action", "scheme"],
                "properties": {
                    "action": {"type": "string", "enum": ["start", "queue", "stop"]},
                    "scheme": {"type": "string", "description": "规划方案名称"},
                    "filename": {"type": "string", "description": "可选：关联的结果文件名"},
                },
                "additionalProperties": False,
            },
            handler=self._tool_reliability_control,
        )
        self.register_tool(
            module="reliability",
            action="status",
            title="查询供电可靠性状态与结果指标",
            description="获取供电可靠性运行状态及结果核心指标（LOLE、LOLP、EENS、供电可靠率、N-1 场景与最差时段）。",
            risk_level="read_only",
            input_schema={
                "type": "object",
                "required": ["scheme"],
                "properties": {
                    "scheme": {"type": "string", "description": "规划方案名称"},
                    "filename": {"type": "string", "description": "可选：关联的结果文件名"},
                },
                "additionalProperties": False,
            },
            handler=self._tool_reliability_status,
        )

        # -------------------- 7. 频率稳定校核（freq） --------------------
        self.register_tool(
            module="freq",
            action="control",
            title="启停或排队 8760h 频率计算",
            description="对指定方案和结果文件启动（start）、排队（queue）、停止（stop）或移出队列（cancel_queue）全年 8760h 频率稳定校核。",
            risk_level="control",
            destructive_override=True,
            input_schema={
                "type": "object",
                "required": ["action", "scheme"],
                "properties": {
                    "action": {"type": "string", "enum": ["start", "queue", "stop", "cancel_queue"]},
                    "scheme": {"type": "string", "description": "规划方案名称"},
                    "filename": {"type": "string", "default": "opt_results.xlsx", "description": "目标结果文件名"},
                },
                "additionalProperties": False,
            },
            handler=self._tool_freq_control,
        )
        self.register_tool(
            module="freq",
            action="status",
            title="查询 8760h 频率计算状态与极值汇总",
            description="查询频率稳定校核状态、全年最低频率（Nadir）、最高频率（Peak）、越限小时数及代表性小时记录。",
            risk_level="read_only",
            input_schema={
                "type": "object",
                "required": ["scheme"],
                "properties": {
                    "scheme": {"type": "string", "description": "规划方案名称"},
                    "filename": {"type": "string", "description": "可选：结果文件名"},
                },
                "additionalProperties": False,
            },
            handler=self._tool_freq_status,
        )
        self.register_tool(
            module="freq",
            action="time_curve",
            title="查询单时刻频率暂态曲线",
            description="按 hour_index（1–8760）或 month/day/hour 查询该小时扰动后的高频/低频动态暂态响应曲线与指标表。",
            risk_level="read_only",
            input_schema={
                "type": "object",
                "required": ["scheme"],
                "properties": {
                    "scheme": {"type": "string", "description": "规划方案名称"},
                    "filename": {"type": "string", "description": "可选：结果文件名"},
                    "hour_index": {"type": "integer", "minimum": 1, "maximum": 8760, "description": "小时序号（1–8760）"},
                    "month": {"type": "integer", "minimum": 1, "maximum": 12},
                    "day": {"type": "integer", "minimum": 1, "maximum": 31},
                    "hour": {"type": "integer", "minimum": 0, "maximum": 23},
                },
                "additionalProperties": False,
            },
            handler=self._tool_freq_time_curve,
        )

        # -------------------- 8. 批量扫参、对比与简报（sensitivity / compare / report） --------------------
        self.register_tool(
            module="sensitivity",
            action="generate",
            title="生成单/双变量批量扫参情景并可选排队",
            description="基于基准方案生成单变量或双变量组合扫参子方案（最多 36 个情景，支持自动加入求解队列）。",
            risk_level="control",
            input_schema={
                "type": "object",
                "required": ["base_scheme", "parameter_key", "values"],
                "properties": {
                    "base_scheme": {"type": "string", "description": "基准规划方案名称"},
                    "parameter_key": {"type": "string", "enum": SENSITIVITY_PARAM_ENUM, "description": "第一扫描参数键"},
                    "values": {"type": "array", "items": {"type": "number"}, "minItems": 1, "description": "第一参数取值序列"},
                    "parameter_key_2": {"type": "string", "enum": ["", *SENSITIVITY_PARAM_ENUM], "description": "可选：第二扫描参数键（不可与第一参数相同）"},
                    "values_2": {"type": "array", "items": {"type": "number"}, "description": "可选：第二参数取值序列"},
                    "prefix": {"type": "string", "description": "可选：子方案名称前缀"},
                    "auto_queue": {"type": "boolean", "default": True, "description": "是否自动加入规划求解队列"},
                },
                "additionalProperties": False,
            },
            handler=self._tool_sensitivity_generate,
        )
        self.register_tool(
            module="sensitivity",
            action="manage",
            title="重试失败扫参情景或批量清理情景方案",
            description="对一批扫参子方案执行一键重试（retry_failed）或批量删除清理（cleanup）。执行 cleanup 会永久删除所列方案目录。",
            risk_level="destructive",
            requires_confirm=True,
            input_schema={
                "type": "object",
                "required": ["action", "schemes"],
                "properties": {
                    "action": {"type": "string", "enum": ["retry_failed", "cleanup"], "description": "retry_failed 重试 / cleanup 删除清理"},
                    "schemes": {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": 24, "description": "扫参子方案名称列表"},
                    "confirm": {"type": "boolean", "default": False, "description": "执行 cleanup 时必须显式传 true"},
                },
                "additionalProperties": False,
            },
            handler=self._tool_sensitivity_manage,
        )
        self.register_tool(
            module="sensitivity",
            action="summary",
            title="汇总批量扫参结果与龙卷风敏感性",
            description="汇总一批方案的度电成本、年总费用、绿电占比、装机台数与单变量龙卷风敏感度排序。",
            risk_level="read_only",
            input_schema={
                "type": "object",
                "required": ["schemes"],
                "properties": {
                    "schemes": {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": 36, "description": "方案名列表"},
                },
                "additionalProperties": False,
            },
            handler=self._tool_sensitivity_summary,
        )
        self.register_tool(
            module="compare",
            action="schemes",
            title="多方案结果横向对比",
            description="最多同时对比 8 套方案/评估结果的装机容量、经济性、绿电、安全性与供电可靠性四维指标（摘要模式，不含巨量 8760 原始点）。",
            risk_level="read_only",
            input_schema={
                "type": "object",
                "required": ["items"],
                "properties": {
                    "items": {
                        "type": "array",
                        "minItems": 1,
                        "maxItems": 8,
                        "items": {
                            "type": "object",
                            "required": ["scheme"],
                            "properties": {
                                "scheme": {"type": "string", "description": "方案名称"},
                                "result": {"type": "string", "description": "可选：结果文件名（默认 opt_results.xlsx）"},
                            },
                        },
                        "description": "待对比方案列表",
                    },
                },
                "additionalProperties": False,
            },
            handler=self._tool_compare_schemes,
        )
        self.register_tool(
            module="report",
            action="insights",
            title="获取综合评审简报与工程洞察",
            description="一次性读取方案的一页式综合评审简报（KPI、负荷/资源概况、月度供能结构）与工程洞察（LCOE 成本瀑布、能量流桑基、典型日与弃电诊断）。",
            risk_level="read_only",
            input_schema={
                "type": "object",
                "required": ["scheme"],
                "properties": {
                    "scheme": {"type": "string", "description": "规划方案名称"},
                    "filename": {"type": "string", "description": "可选：结果文件名"},
                    "include_insights": {"type": "boolean", "default": True, "description": "是否同时拉取工程洞察（弃电/成本拆解/典型日）"},
                },
                "additionalProperties": False,
            },
            handler=self._tool_report_insights,
        )

        # ---- 规划 ↔ 运行双向模型转化（bridge）----
        self.register_tool(
            module="bridge",
            action="list_or_get",
            title="查询运行模型包与四遥点表",
            description="列出指定规划方案下已生成的全部运行模型包，或读取单个运行模型包的摘要、设备台账、拓扑图结构及筛选后的 SCADA 四遥点表（YC/YX/YK/YT）。",
            risk_level="read_only",
            input_schema={
                "type": "object",
                "required": ["scheme"],
                "properties": {
                    "scheme": {"type": "string", "description": "规划方案名称"},
                    "bundle_name": {"type": "string", "description": "可选：指定运行模型包名；留空则列出全部模型包"},
                    "signal_type": {"type": "string", "enum": ["", "YC", "YX", "YK", "YT"], "default": "", "description": "可选：按四遥信号类型筛选点表"},
                    "point_limit": {"type": "integer", "minimum": 1, "maximum": 500, "default": 120, "description": "返回点表条数上限（防上下文溢出）"},
                    "include_svg": {"type": "boolean", "default": False, "description": "是否附带完整 topology_svg 矢量源码"},
                },
                "additionalProperties": False,
            },
            handler=self._tool_bridge_list_or_get,
        )
        self.register_tool(
            module="bridge",
            action="planning_to_operation",
            title="规划方案生成运行模型/图形/点表",
            description="基于规划方案及可选结果工作簿（或显式台数覆盖），自动生成并持久化运行设备模型（runtime_model）、一次接线拓扑图（topology_graph/SVG）与标准 SCADA 四遥点表（含 IEC 104 IOA 与 Modbus 地址）。",
            risk_level="write",
            input_schema={
                "type": "object",
                "required": ["scheme"],
                "properties": {
                    "scheme": {"type": "string", "description": "源规划方案名称"},
                    "result_filename": {"type": "string", "description": "可选：规划结果文件名（如 opt_results.xlsx）"},
                    "station_name": {"type": "string", "description": "可选：站场显示名称"},
                    "bundle_name": {"type": "string", "description": "可选：保存的运行模型包名称"},
                    "quantity_overrides": {"type": "object", "description": "可选：显式台数覆盖映射，键为 'device_key:index'，值为非负整数台数"},
                },
                "additionalProperties": False,
            },
            handler=self._tool_bridge_planning_to_operation,
        )
        self.register_tool(
            module="bridge",
            action="operation_to_planning",
            title="运行模型逆向生成规划基础模型",
            description="从已保存运行模型包、外部运行模型 JSON 或四遥点表 CSV 逆向聚合设备规格与存量台数，生成标准规划基础方案并可选自动初始化增量规划项目；支持 preview_only=true 仅预览解析结果不落盘。",
            risk_level="write",
            input_schema={
                "type": "object",
                "properties": {
                    "source_scheme": {"type": "string", "description": "从已有运行模型包转换时的源方案名"},
                    "bundle_name": {"type": "string", "description": "从已有运行模型包转换时的模型包名"},
                    "runtime_model": {"type": "object", "description": "可选：直接传入的外部运行模型 JSON 对象"},
                    "point_table_csv": {"type": "string", "description": "可选：直接传入的 SCADA 四遥点表 CSV 文本"},
                    "station_name": {"type": "string", "description": "可选：外部导入时的站场名称"},
                    "target_scheme": {"type": "string", "description": "目标规划基础方案名称（preview_only=false 时必填）"},
                    "template_scheme": {"type": "string", "description": "可选：复用其 8760h 气象与负荷时序的模板方案名"},
                    "expansion_headroom": {"type": "integer", "minimum": 0, "maximum": 100, "default": 10, "description": "默认扩建台数上限裕度"},
                    "overwrite": {"type": "boolean", "default": False, "description": "目标方案已存在时是否允许覆盖"},
                    "create_incremental_project": {"type": "boolean", "default": True, "description": "生成后是否自动初始化对应的增量规划项目"},
                    "preview_only": {"type": "boolean", "default": False, "description": "设为 true 时仅预览解析设备与存量台数，不写入磁盘"},
                },
                "additionalProperties": False,
            },
            handler=self._tool_bridge_operation_to_planning,
        )
        self.register_tool(
            module="bridge",
            action="delete_bundle",
            title="删除运行模型包",
            description="永久删除指定规划方案下的某个运行模型包（含模型/图形/点表文件），必须显式传 confirm=true。",
            risk_level="destructive",
            input_schema={
                "type": "object",
                "required": ["scheme", "bundle_name", "confirm"],
                "properties": {
                    "scheme": {"type": "string", "description": "规划方案名称"},
                    "bundle_name": {"type": "string", "description": "待删除的运行模型包名称"},
                    "confirm": {"type": "boolean", "description": "必须为 true 才会执行删除"},
                },
                "additionalProperties": False,
            },
            handler=self._tool_bridge_delete_bundle,
        )

        # ---- 增量规划与多方案三维对比（incremental）----
        self.register_tool(
            module="incremental",
            action="get_or_list",
            title="查询增量规划项目、存量设备与三维对比分析",
            description="读取已有系统的存量设备清单（baseline_devices）、列出全部增量规划项目（list）、获取单个项目的安全性/低碳性/经济性三维 Δ/% 对比分析（project）或查询后台任务状态（job_status）。",
            risk_level="read_only",
            input_schema={
                "type": "object",
                "required": ["scheme"],
                "properties": {
                    "scheme": {"type": "string", "description": "基准规划方案名称"},
                    "mode": {
                        "type": "string",
                        "enum": ["list", "baseline_devices", "project", "job_status"],
                        "default": "list",
                        "description": "查询模式：list / baseline_devices / project / job_status",
                    },
                    "project_id": {"type": "string", "description": "mode 为 project 或 job_status 时的项目 ID"},
                    "result_filename": {"type": "string", "description": "mode=baseline_devices 时可选指定存量结果文件名"},
                },
                "additionalProperties": False,
            },
            handler=self._tool_incremental_get_or_list,
        )
        self.register_tool(
            module="incremental",
            action="save_project",
            title="创建或更新增量规划项目配置",
            description="基于已有电力能源系统创建或更新增量规划项目，可配置各设备存量台数、扩建上下限及负荷缩放、绿电占比下限、柴油单价、碳排因子与可靠校核参数。",
            risk_level="write",
            input_schema={
                "type": "object",
                "required": ["scheme"],
                "properties": {
                    "scheme": {"type": "string", "description": "基准规划方案名称"},
                    "project_id": {"type": "string", "description": "可选：项目 ID（留空自动创建）"},
                    "name": {"type": "string", "description": "项目显示名称"},
                    "base_result": {"type": "string", "description": "可选：提取存量台数的结果文件名"},
                    "devices": {"type": "array", "items": {"type": "object"}, "description": "可选：自定义设备存量与扩建边界列表"},
                    "scenario": {"type": "object", "description": "可选：增量工况覆盖（load_scale / green_power_ratio_lower_pct / diesel_price / carbon_factor_t_per_ton / frequency_security_constraint_enabled / run_reliability / reliability_years / horizon_hours）"},
                },
                "additionalProperties": False,
            },
            handler=self._tool_incremental_save_project,
        )
        self.register_tool(
            module="incremental",
            action="run",
            title="执行增量规划求解或方案评估任务",
            description="启动现状系统基准评估（baseline，优先秒级复用现成结果）、增量规划 MILP 联合优化（optimize）或人工增量方案单/批量智能评估（evaluate，默认仅算待算/已改方案）。",
            risk_level="control",
            input_schema={
                "type": "object",
                "required": ["scheme", "project_id", "action"],
                "properties": {
                    "scheme": {"type": "string", "description": "基准规划方案名称"},
                    "project_id": {"type": "string", "description": "增量规划项目 ID"},
                    "action": {"type": "string", "enum": ["baseline", "optimize", "evaluate"], "description": "执行动作：baseline / optimize / evaluate"},
                    "variant_id": {"type": "string", "description": "action=evaluate 且非批量时指定的增量方案 ID"},
                    "all": {"type": "boolean", "default": False, "description": "action=evaluate 时是否批量评估项目方案"},
                    "only_stale": {"type": "boolean", "default": True, "description": "批量评估时是否仅评估待算/已修改方案（跳过已评方案以提速）"},
                    "force": {"type": "boolean", "default": False, "description": "action=baseline 时是否强制重新求解而不复用现成结果"},
                    "sync": {"type": "boolean", "default": False, "description": "是否同步等待计算完成并返回完整三维分析（短窗口或快速复用推荐 true）"},
                },
                "additionalProperties": False,
            },
            handler=self._tool_incremental_run,
        )
        self.register_tool(
            module="incremental",
            action="upsert_variant",
            title="新建或修改人工增量方案配置",
            description="在增量规划项目中新建或修改人工增量方案（自由调整各设备新增台数 add_quantities），用于后续安全性、低碳性与经济性三维变化对比。",
            risk_level="write",
            input_schema={
                "type": "object",
                "required": ["scheme", "project_id", "name", "add_quantities"],
                "properties": {
                    "scheme": {"type": "string", "description": "基准规划方案名称"},
                    "project_id": {"type": "string", "description": "增量规划项目 ID"},
                    "variant_id": {"type": "string", "description": "可选：已有方案 ID（提供则更新，留空则新建）"},
                    "name": {"type": "string", "description": "增量方案名称"},
                    "add_quantities": {"type": "object", "description": "各设备新增台数映射，键为 'device_key:index'，值为非负整数 Δq"},
                    "note": {"type": "string", "description": "可选：方案说明备注"},
                },
                "additionalProperties": False,
            },
            handler=self._tool_incremental_upsert_variant,
        )
        self.register_tool(
            module="incremental",
            action="export_variant",
            title="增量方案导出运行模型或固化为正式规划方案",
            description="将选定增量方案一键导出为扩建后运行模型/拓扑图/四遥点表（target='operation'，带新增角标），或固化为独立的正式规划方案（target='scheme'）。",
            risk_level="write",
            input_schema={
                "type": "object",
                "required": ["scheme", "project_id", "variant_id", "target"],
                "properties": {
                    "scheme": {"type": "string", "description": "基准规划方案名称"},
                    "project_id": {"type": "string", "description": "增量规划项目 ID"},
                    "variant_id": {"type": "string", "description": "增量方案 ID（如 optimal 或人工方案 ID）"},
                    "target": {"type": "string", "enum": ["operation", "scheme"], "description": "导出目标：operation（运行模型包）或 scheme（正式规划方案）"},
                    "bundle_name": {"type": "string", "description": "target=operation 时可选指定运行模型包名"},
                    "target_scheme": {"type": "string", "description": "target=scheme 时必填的目标正式规划方案名称"},
                    "overwrite": {"type": "boolean", "default": False, "description": "target=scheme 且目标已存在时是否允许覆盖"},
                },
                "additionalProperties": False,
            },
            handler=self._tool_incremental_export_variant,
        )
        self.register_tool(
            module="incremental",
            action="delete",
            title="删除增量规划项目或人工增量方案",
            description="永久删除指定的增量规划项目（未传 variant_id）或单个增量方案（传 variant_id），必须显式传 confirm=true。",
            risk_level="destructive",
            input_schema={
                "type": "object",
                "required": ["scheme", "project_id", "confirm"],
                "properties": {
                    "scheme": {"type": "string", "description": "基准规划方案名称"},
                    "project_id": {"type": "string", "description": "增量规划项目 ID"},
                    "variant_id": {"type": "string", "description": "可选：若提供则仅删除该增量方案；留空则删除整个项目"},
                    "confirm": {"type": "boolean", "description": "必须为 true 才会执行删除"},
                },
                "additionalProperties": False,
            },
            handler=self._tool_incremental_delete,
        )

    # =========================================================================
    # 工具实现体
    # =========================================================================

    def _tool_system_status(self, _args: dict[str, Any], user: dict | None) -> dict[str, Any]:
        # 管理员角色一次拉取 /api/admin/system-status 即可拿到环境、求解器与任务汇总，避免 4 次重复调用
        admin_status: dict[str, Any] | None = None
        if user is None or user.get("role") == "admin":
            try:
                admin_status = self.adapter.request_json("GET", "/api/admin/system-status", current_user=user)
            except McpBackendError:
                admin_status = None
        if isinstance(admin_status, dict) and admin_status.get("ok"):
            env = admin_status.get("environment") if isinstance(admin_status.get("environment"), dict) else {}
            solver_rows = admin_status.get("solvers") if isinstance(admin_status.get("solvers"), list) else []
            solvers_map = {
                str(r.get("key") or ""): {
                    "label": str(r.get("label") or r.get("key") or ""),
                    "native": bool(r.get("native")),
                    "cvxpy": bool(r.get("cvxpy")),
                }
                for r in solver_rows
                if isinstance(r, dict) and r.get("key")
            }
            return {
                "ok": True,
                "timestamp": admin_status.get("timestamp", ""),
                "mcp_server": {"name": MCP_SERVER_NAME, "version": MCP_SERVER_VERSION, "tool_count": self.tool_count()},
                "solvers": solvers_map,
                "default_interface": env.get("default_interface", "cvxpy"),
                "tasks_summary": {
                    "total": int(env.get("running_tasks") or 0) + int(env.get("queued_tasks") or 0),
                    "running": int(env.get("running_tasks") or 0),
                    "queued": int(env.get("queued_tasks") or 0),
                },
                "environment": env,
            }

        health = self.adapter.request_json("GET", "/api/health", current_user=user)
        caps = self.adapter.request_json("GET", "/api/planning/solver-capabilities", current_user=user)
        tasks_resp = self.adapter.request_json("GET", "/api/tasks", current_user=user)
        tasks = tasks_resp.get("tasks") if isinstance(tasks_resp.get("tasks"), list) else []
        return {
            "ok": bool(health.get("ok", True)),
            "timestamp": health.get("timestamp", ""),
            "mcp_server": {"name": MCP_SERVER_NAME, "version": MCP_SERVER_VERSION, "tool_count": self.tool_count()},
            "solvers": caps.get("solvers") or {},
            "default_interface": caps.get("default_interface", ""),
            "tasks_summary": {
                "total": len(tasks),
                "running": sum(1 for t in tasks if t.get("status") in {"运行中", "计算中"}),
                "queued": sum(1 for t in tasks if t.get("queued") or t.get("status") == "排队中"),
            },
            "environment": None,
        }

    def _tool_tasks_list(self, args: dict[str, Any], user: dict | None) -> dict[str, Any]:
        resp = self.adapter.request_json("GET", "/api/tasks", current_user=user)
        tasks = resp.get("tasks") if isinstance(resp.get("tasks"), list) else []
        task_type = str(args.get("task_type") or "").strip()
        scheme = str(args.get("scheme") or "").strip()
        if task_type:
            tasks = [t for t in tasks if str(t.get("task_type_key") or t.get("task_type") or "") == task_type]
        if scheme:
            tasks = [t for t in tasks if str(t.get("scheme") or "") == scheme]
        return {"ok": True, "count": len(tasks), "tasks": tasks}

    def _tool_tasks_control(self, args: dict[str, Any], user: dict | None) -> dict[str, Any]:
        payload = {
            "action": str(args.get("action") or "").strip(),
            "task_type": str(args.get("task_type") or "").strip(),
            "scheme": str(args.get("scheme") or "").strip(),
            "result": str(args.get("result") or "").strip(),
        }
        return self.adapter.request_json("POST", "/api/tasks/control", json_body=payload, current_user=user)

    def _tool_scheme_list(self, _args: dict[str, Any], user: dict | None) -> dict[str, Any]:
        resp = self.adapter.request_json("GET", "/api/planning/schemes", current_user=user)
        schemes = resp.get("schemes") if isinstance(resp.get("schemes"), list) else []
        return {"ok": True, "count": len(schemes), "schemes": schemes}

    def _tool_scheme_get(self, args: dict[str, Any], user: dict | None) -> dict[str, Any]:
        scheme = str(args.get("scheme") or "").strip()
        if not scheme:
            raise ValueError("必须指定 scheme")
        encoded = quote(scheme, safe="")
        overview = self.adapter.request_json("GET", f"/api/planning/schemes/{encoded}/overview", current_user=user)
        if args.get("include_time_series_summary", True):
            fast_summary = (
                self.adapter.get_time_series_summary_fast(scheme)
                if isinstance(self.adapter, DirectServerAdapter)
                else None
            )
            if fast_summary is not None:
                overview["time_series_summary"] = fast_summary
            else:
                ts_resp = self.adapter.request_json("GET", f"/api/planning/schemes/{encoded}/time-series", current_user=user)
                ts_rows = ts_resp.get("time_series") if isinstance(ts_resp.get("time_series"), list) else []
                overview["time_series_summary"] = _summarize_time_series_rows(ts_rows)
        overview.pop("time_series", None)
        return overview

    def _tool_scheme_time_series(self, args: dict[str, Any], user: dict | None) -> dict[str, Any]:
        scheme = str(args.get("scheme") or "").strip()
        if not scheme:
            raise ValueError("必须指定 scheme")
        encoded = quote(scheme, safe="")
        ts_resp = self.adapter.request_json("GET", f"/api/planning/schemes/{encoded}/time-series", current_user=user)
        rows = ts_resp.get("time_series") if isinstance(ts_resp.get("time_series"), list) else []
        summary = _summarize_time_series_rows(rows)
        month = args.get("month")
        filtered = rows
        if month is not None:
            m_int = int(month)
            prefix = f"-{m_int:02d}-"
            filtered = [r for r in rows if isinstance(r, dict) and prefix in str(r.get("datetime") or "")]
        start_hour = max(1, int(args.get("start_hour") or 1))
        limit = max(1, min(240, int(args.get("limit") or 24)))
        start_idx = 0 if month is not None else min(len(filtered), start_hour - 1)
        sliced = filtered[start_idx : start_idx + limit]
        return {
            "ok": True,
            "scheme": scheme,
            "summary": summary,
            "filter": {"month": month, "start_hour": start_hour, "limit": limit},
            "returned_count": len(sliced),
            "rows": sliced,
        }

    def _tool_scheme_create_or_copy(self, args: dict[str, Any], user: dict | None) -> dict[str, Any]:
        name = str(args.get("name") or "").strip()
        source = str(args.get("source") or "").strip()
        if not name:
            raise ValueError("必须提供新方案名称 name")
        if source:
            res = self.adapter.request_json(
                "POST",
                "/api/planning/schemes/copy",
                json_body={"source": source, "target": name, "overwrite": bool(args.get("overwrite", False))},
                current_user=user,
            )
            res.pop("time_series", None)
            return {"ok": True, "mode": "copy", "source": source, "scheme": name, "validation": res.get("validation", [])}
        res = self.adapter.request_json("POST", "/api/planning/schemes", json_body={"name": name}, current_user=user)
        res.pop("time_series", None)
        return {"ok": True, "mode": "create", "scheme": name, "validation": res.get("validation", [])}

    def _tool_scheme_update_parameters(self, args: dict[str, Any], user: dict | None) -> dict[str, Any]:
        scheme = str(args.get("scheme") or "").strip()
        if not scheme:
            raise ValueError("必须指定 scheme")
        pp_patch = args.get("planning_parameters_patch")
        dev_updates = args.get("device_updates")
        if not isinstance(pp_patch, dict) and not isinstance(dev_updates, dict):
            raise ValueError("请至少提供 planning_parameters_patch 或 device_updates 之一")
        encoded = quote(scheme, safe="")
        current = self.adapter.request_json("GET", f"/api/planning/schemes/{encoded}/overview", current_user=user)
        current.pop("time_series", None)
        if isinstance(pp_patch, dict) and pp_patch:
            pp = current.get("planning_parameters")
            if isinstance(pp, list) and pp and isinstance(pp[0], dict):
                pp[0].update(pp_patch)
            elif isinstance(pp, dict):
                pp.update(pp_patch)
            else:
                current["planning_parameters"] = [dict(pp_patch)]
        allowed_device_keys = {
            "diesel_generators",
            "wind_turbines",
            "photovoltaic",
            "storage_pcs",
            "storage_battery_packs",
            "hydrogen_electrolyzers",
            "hydrogen_tanks",
            "fuel_cells",
        }
        if isinstance(dev_updates, dict):
            for key, rows in dev_updates.items():
                if key not in allowed_device_keys:
                    raise ValueError(f"不支持的设备表名: {key}，允许值为 {sorted(allowed_device_keys)}")
                if not isinstance(rows, list):
                    raise ValueError(f"{key} 必须为设备行列表")
                current[key] = rows
        saved = self.adapter.request_json("PUT", f"/api/planning/schemes/{encoded}", json_body=current, current_user=user)
        saved.pop("time_series", None)
        return {
            "ok": True,
            "scheme": scheme,
            "planning_parameters": saved.get("planning_parameters"),
            "validation": saved.get("validation", []),
        }

    def _tool_scheme_manage(self, args: dict[str, Any], user: dict | None) -> dict[str, Any]:
        action = str(args.get("action") or "").strip()
        scheme = str(args.get("scheme") or "").strip()
        if not scheme:
            raise ValueError("必须指定 scheme")
        if action == "rename":
            target = str(args.get("target_name") or "").strip()
            if not target:
                raise ValueError("重命名必须提供 target_name")
            return self.adapter.request_json(
                "POST",
                "/api/planning/schemes/rename",
                json_body={"source": scheme, "target": target},
                current_user=user,
            )
        if action in {"share", "unshare"}:
            username = str(args.get("username") or "").strip()
            if not username:
                raise ValueError(f"{action} 操作必须提供 username")
            return self.adapter.request_json(
                "POST",
                f"/api/planning/schemes/{action}",
                json_body={"scheme": scheme, "username": username},
                current_user=user,
            )
        if action == "delete":
            _require_confirm(args, f"删除规划方案「{scheme}」")
            encoded = quote(scheme, safe="")
            return self.adapter.request_json("DELETE", f"/api/planning/schemes/{encoded}", current_user=user)
        raise ValueError(f"不支持的方案管理操作: {action}")

    def _tool_weather_geocode(self, args: dict[str, Any], user: dict | None) -> dict[str, Any]:
        place = str(args.get("place") or "").strip()
        if place:
            return self.adapter.request_json("POST", "/api/planning/geocode", json_body={"place": place}, current_user=user)
        lat = args.get("latitude")
        lon = args.get("longitude")
        if lat is not None and lon is not None:
            return self.adapter.request_json(
                "POST",
                "/api/planning/reverse-geocode",
                json_body={"latitude": float(lat), "longitude": float(lon)},
                current_user=user,
            )
        raise ValueError("请提供 place（地名查坐标）或 latitude + longitude（坐标反查地名）")

    def _tool_weather_fetch_history(self, args: dict[str, Any], user: dict | None) -> dict[str, Any]:
        lat = float(args["latitude"])
        lon = float(args["longitude"])
        year = int(args["year"])
        resp = self.adapter.request_json(
            "POST",
            "/api/planning/weather-history",
            json_body={"latitude": lat, "longitude": lon, "year": year},
            current_user=user,
        )
        rows = resp.get("rows") or resp.get("time_series") or []
        summary = _summarize_time_series_rows(rows if isinstance(rows, list) else [])
        applied_scheme = ""
        target = str(args.get("apply_to_scheme") or "").strip()
        if target and isinstance(rows, list) and rows:
            encoded = quote(target, safe="")
            scheme_full = self.adapter.request_json("GET", f"/api/planning/schemes/{encoded}", current_user=user)
            ts = scheme_full.get("time_series") or []
            merged = []
            for idx, wx in enumerate(rows[:8760]):
                base_row = dict(ts[idx]) if idx < len(ts) and isinstance(ts[idx], dict) else {"hour_index": idx + 1}
                for k in ("datetime", "wind_speed", "solar_irradiance", "temperature"):
                    if k in wx and wx[k] not in (None, ""):
                        base_row[k] = wx[k]
                merged.append(base_row)
            scheme_full["time_series"] = merged
            self.adapter.request_json("PUT", f"/api/planning/schemes/{encoded}", json_body=scheme_full, current_user=user)
            applied_scheme = target
        return {
            "ok": True,
            "source": resp.get("source", "NASA POWER"),
            "latitude": lat,
            "longitude": lon,
            "year": year,
            "applied_to_scheme": applied_scheme,
            "summary": summary,
            "message": resp.get("message", ""),
        }

    def _tool_curve_generate_load(self, args: dict[str, Any], user: dict | None) -> dict[str, Any]:
        target = str(args.get("apply_to_scheme") or "").strip()
        source_load = None
        scheme_full = None
        if target:
            encoded = quote(target, safe="")
            scheme_full = self.adapter.request_json("GET", f"/api/planning/schemes/{encoded}", current_user=user)
            source_load = [r.get("load") for r in (scheme_full.get("time_series") or []) if isinstance(r, dict)]
        resp = self.adapter.request_json(
            "POST",
            "/api/planning/load-curve/generate",
            json_body={
                "mode": str(args.get("mode") or "random"),
                "min": args.get("min_kw"),
                "max": args.get("max_kw"),
                "average": args.get("average_kw"),
                "source_load_curve": source_load,
            },
            current_user=user,
        )
        curve = resp.get("load_curve") or resp.get("values") or []
        if target and scheme_full is not None and isinstance(curve, list) and curve:
            ts = scheme_full.get("time_series") or []
            for idx, val in enumerate(curve[: len(ts)]):
                if isinstance(ts[idx], dict):
                    ts[idx]["load"] = val
            encoded = quote(target, safe="")
            self.adapter.request_json("PUT", f"/api/planning/schemes/{encoded}", json_body=scheme_full, current_user=user)
        vals = [num for raw_v in curve if (num := _safe_float(raw_v)) is not None] if isinstance(curve, list) else []
        return {
            "ok": True,
            "applied_to_scheme": target,
            "count": len(vals),
            "stats": {
                "min": round(min(vals), 3) if vals else None,
                "max": round(max(vals), 3) if vals else None,
                "avg": round(sum(vals) / len(vals), 3) if vals else None,
                "annual_mwh": round(sum(vals) / 1000.0, 2) if vals else None,
            },
        }

    def _tool_weather_apply_extreme_scenario(self, args: dict[str, Any], user: dict | None) -> dict[str, Any]:
        payload = {
            "base_scheme": str(args.get("base_scheme") or "").strip(),
            "scenario_tag": str(args.get("scenario_tag") or "extreme_wx").strip(),
            "temp_offset_c": float(args.get("temp_offset_c", -15.0)),
            "wind_scale": float(args.get("wind_scale", 1.25)),
            "snow_attenuation_pct": float(args.get("snow_attenuation_pct", 60.0)),
            "cutout_wind_ms": float(args.get("cutout_wind_ms", 25.0)),
            "enable_heating_coupling": bool(args.get("enable_heating_coupling", True)),
            "auto_queue": bool(args.get("auto_queue", False)),
        }
        return self.adapter.request_json("POST", "/api/planning/apply-weather-scenario", json_body=payload, current_user=user)

    def _tool_opt_precheck(self, args: dict[str, Any], user: dict | None) -> dict[str, Any]:
        scheme = str(args.get("scheme") or "").strip()
        if not scheme:
            raise ValueError("必须指定 scheme")
        encoded = quote(scheme, safe="")
        return self.adapter.request_json("GET", f"/api/planning/schemes/{encoded}/precheck", current_user=user)

    def _tool_opt_control(self, args: dict[str, Any], user: dict | None) -> dict[str, Any]:
        action = str(args.get("action") or "").strip()
        scheme = str(args.get("scheme") or "").strip()
        wait = bool(args.get("wait", False))
        timeout_sec = max(5, min(1800, int(args.get("timeout_seconds") or 120)))
        resp = self.adapter.request_json(
            "POST",
            "/api/tasks/control",
            json_body={"action": action, "task_type": "optimization", "scheme": scheme, "result": "opt_results.xlsx"},
            current_user=user,
        )
        if action == "start" and wait:
            deadline = time.monotonic() + timeout_sec
            last_status: dict[str, Any] = {}
            while time.monotonic() < deadline:
                time.sleep(1.5)
                last_status = self.adapter.request_json(
                    "GET", "/api/optimization/status", params={"scheme": scheme, "light": "1"}, current_user=user
                )
                if str(last_status.get("status") or "") not in {"运行中", "计算中", "排队中"}:
                    return {
                        "ok": True,
                        "waited": True,
                        "final_status": _compact_status_payload(last_status, max_logs=20),
                    }
            return {
                "ok": True,
                "waited": True,
                "timed_out": True,
                "latest_status": _compact_status_payload(last_status, max_logs=15),
            }
        return resp

    def _tool_opt_status(self, args: dict[str, Any], user: dict | None) -> dict[str, Any]:
        scheme = str(args.get("scheme") or "").strip()
        max_logs = max(0, min(100, int(args.get("max_logs") or 20)))
        resp = self.adapter.request_json(
            "GET", "/api/optimization/status", params={"scheme": scheme, "light": "1"}, current_user=user
        )
        return _compact_status_payload(resp, max_logs=max_logs)

    def _tool_eval_list_results(self, args: dict[str, Any], user: dict | None) -> dict[str, Any]:
        scheme = str(args.get("scheme") or "").strip()
        filename = str(args.get("filename") or "").strip()
        return self.adapter.request_json(
            "GET", "/api/evaluation/results", params={"scheme": scheme, "filename": filename}, current_user=user
        )

    def _tool_eval_control(self, args: dict[str, Any], user: dict | None) -> dict[str, Any]:
        return self.adapter.request_json(
            "POST",
            "/api/tasks/control",
            json_body={
                "action": str(args.get("action") or "").strip(),
                "task_type": "evaluation",
                "scheme": str(args.get("scheme") or "").strip(),
                "result": str(args.get("filename") or "opt_results.xlsx").strip(),
            },
            current_user=user,
        )

    def _tool_eval_manage_result(self, args: dict[str, Any], user: dict | None) -> dict[str, Any]:
        action = str(args.get("action") or "").strip()
        scheme = str(args.get("scheme") or "").strip()
        filename = str(args.get("filename") or "").strip()
        if action == "delete":
            _require_confirm(args, f"删除方案「{scheme}」的结果文件「{filename}」")
        body: dict[str, Any] = {"action": action, "scheme": scheme, "filename": filename}
        if args.get("target_name"):
            body["target_name"] = str(args["target_name"]).strip()
        if isinstance(args.get("planning_result_rows"), list):
            body["planning_result_rows"] = args["planning_result_rows"]
        return self.adapter.request_json("POST", "/api/evaluation/results", json_body=body, current_user=user)

    def _tool_eval_status(self, args: dict[str, Any], user: dict | None) -> dict[str, Any]:
        max_logs = max(0, min(100, int(args.get("max_logs") or 20)))
        resp = self.adapter.request_json(
            "GET",
            "/api/evaluation/status",
            params={"scheme": str(args.get("scheme") or "").strip(), "filename": str(args.get("filename") or "").strip(), "light": "1"},
            current_user=user,
        )
        return _compact_status_payload(resp, max_logs=max_logs)

    def _tool_reliability_parameters(self, args: dict[str, Any], user: dict | None) -> dict[str, Any]:
        action = str(args.get("action") or "get").strip()
        scheme = str(args.get("scheme") or "").strip()
        filename = str(args.get("filename") or "").strip()
        if action == "get":
            return self.adapter.request_json(
                "GET", "/api/reliability/parameters", params={"scheme": scheme, "filename": filename}, current_user=user
            )
        if action == "update":
            patch = args.get("parameters_patch")
            if not isinstance(patch, dict) or not patch:
                raise ValueError("action=update 必须提供非空 parameters_patch 对象")
            cur = self.adapter.request_json(
                "GET", "/api/reliability/parameters", params={"scheme": scheme, "filename": filename}, current_user=user
            )
            merged = deepcopy(cur.get("parameters") or {})
            merged.update(patch)
            return self.adapter.request_json(
                "PUT",
                "/api/reliability/parameters",
                json_body={"scheme": scheme, "filename": cur.get("selected") or filename, "parameters": merged},
                current_user=user,
            )
        raise ValueError(f"不支持的可靠性参数操作: {action}")

    def _tool_reliability_control(self, args: dict[str, Any], user: dict | None) -> dict[str, Any]:
        return self.adapter.request_json(
            "POST",
            "/api/reliability/control",
            json_body={
                "action": str(args.get("action") or "").strip(),
                "scheme": str(args.get("scheme") or "").strip(),
                "filename": str(args.get("filename") or "").strip(),
            },
            current_user=user,
        )

    def _tool_reliability_status(self, args: dict[str, Any], user: dict | None) -> dict[str, Any]:
        scheme = str(args.get("scheme") or "").strip()
        filename = str(args.get("filename") or "").strip()
        status = self.adapter.request_json(
            "GET", "/api/reliability/status", params={"scheme": scheme, "filename": filename, "light": "1"}, current_user=user
        )
        results = self.adapter.request_json(
            "GET", "/api/reliability/results", params={"scheme": scheme, "filename": filename}, current_user=user
        )
        # 裁剪冗余曲线，保留关键汇总指标
        rel_obj = results.get("result")
        compact_rel: dict[str, Any] | None = None
        if isinstance(rel_obj, dict):
            compact_rel = {
                "monte_carlo_summary": (rel_obj.get("monte_carlo") or {}).get("summary"),
                "n_minus_1_summary": (rel_obj.get("n_minus_1") or {}).get("summary"),
                "n_minus_1_scenario_count": len((rel_obj.get("n_minus_1") or {}).get("scenarios") or []),
                "device_contributions": rel_obj.get("device_contributions"),
                "worst_scenarios": (rel_obj.get("worst_scenarios") or [])[:5],
            }
        return {
            "ok": True,
            "scheme": scheme,
            "selected": results.get("selected", ""),
            "status": _compact_status_payload(status, max_logs=15),
            "result_file": results.get("result_file", ""),
            "export_file": results.get("export_file", ""),
            "summary": compact_rel,
        }

    def _tool_freq_control(self, args: dict[str, Any], user: dict | None) -> dict[str, Any]:
        return self.adapter.request_json(
            "POST",
            "/api/tasks/control",
            json_body={
                "action": str(args.get("action") or "").strip(),
                "task_type": "frequency",
                "scheme": str(args.get("scheme") or "").strip(),
                "result": str(args.get("filename") or "opt_results.xlsx").strip(),
            },
            current_user=user,
        )

    def _tool_freq_status(self, args: dict[str, Any], user: dict | None) -> dict[str, Any]:
        resp = self.adapter.request_json(
            "GET",
            "/api/frequency/status",
            params={"scheme": str(args.get("scheme") or "").strip(), "filename": str(args.get("filename") or "").strip(), "light": "1"},
            current_user=user,
        )
        return _compact_status_payload(resp, max_logs=15)

    def _tool_freq_time_curve(self, args: dict[str, Any], user: dict | None) -> dict[str, Any]:
        params = {
            "scheme": str(args.get("scheme") or "").strip(),
            "filename": str(args.get("filename") or "").strip(),
            "hour_index": str(args["hour_index"]) if args.get("hour_index") is not None else "",
            "month": str(args["month"]) if args.get("month") is not None else "",
            "day": str(args["day"]) if args.get("day") is not None else "",
            "hour": str(args["hour"]) if args.get("hour") is not None else "",
        }
        return self.adapter.request_json("GET", "/api/frequency/time-curve", params=params, current_user=user)

    def _tool_sensitivity_generate(self, args: dict[str, Any], user: dict | None) -> dict[str, Any]:
        p1 = str(args.get("parameter_key") or "").strip()
        p2 = str(args.get("parameter_key_2") or "").strip()
        vals1 = args.get("values") or []
        vals2 = args.get("values_2") or []
        if p2 and p2 == p1:
            raise ValueError("第二参数不能与第一参数相同")
        total = len(vals1) * (len(vals2) if p2 else 1)
        if total > 36:
            raise ValueError(f"当前组合共 {total} 个情景，超过单次上限 36 个，请精简扫描序列")
        body: dict[str, Any] = {
            "base_scheme": str(args.get("base_scheme") or "").strip(),
            "parameter_key": p1,
            "values": vals1,
            "prefix": str(args.get("prefix") or "").strip(),
            "auto_queue": bool(args.get("auto_queue", True)),
        }
        if p2:
            body["parameter_key_2"] = p2
            body["values_2"] = vals2
        return self.adapter.request_json("POST", "/api/sensitivity/generate", json_body=body, current_user=user)

    def _tool_sensitivity_manage(self, args: dict[str, Any], user: dict | None) -> dict[str, Any]:
        action = str(args.get("action") or "").strip()
        schemes = args.get("schemes")
        if not isinstance(schemes, list) or not schemes:
            raise ValueError("必须提供非空 schemes 列表")
        if action == "retry_failed":
            return self.adapter.request_json(
                "POST", "/api/sensitivity/retry-failed", json_body={"schemes": schemes}, current_user=user
            )
        if action == "cleanup":
            _require_confirm(args, f"批量清理删除 {len(schemes)} 个扫参情景方案")
            return self.adapter.request_json(
                "POST", "/api/sensitivity/cleanup", json_body={"schemes": schemes}, current_user=user
            )
        raise ValueError(f"不支持的扫参管理操作: {action}")

    def _tool_sensitivity_summary(self, args: dict[str, Any], user: dict | None) -> dict[str, Any]:
        schemes = args.get("schemes")
        if not isinstance(schemes, list) or not schemes:
            raise ValueError("必须提供非空 schemes 列表")
        joined = ",".join(str(s).strip() for s in schemes if str(s).strip())
        return self.adapter.request_json("GET", "/api/sensitivity/summary", params={"schemes": joined}, current_user=user)

    def _tool_compare_schemes(self, args: dict[str, Any], user: dict | None) -> dict[str, Any]:
        raw_items = args.get("items")
        if not isinstance(raw_items, list) or not raw_items:
            raise ValueError("必须提供非空 items 列表")
        clean_items = []
        for it in raw_items[:8]:
            if isinstance(it, dict) and str(it.get("scheme") or "").strip():
                clean_items.append(
                    {"scheme": str(it["scheme"]).strip(), "result": str(it.get("result") or "opt_results.xlsx").strip()}
                )
        resp = self.adapter.request_json(
            "GET",
            "/api/comparison/data",
            params={"items": json.dumps(clean_items, ensure_ascii=False), "mode": "summary"},
            current_user=user,
        )
        # 剔除可能较大的原始曲线数组，保留多方案对比表与可用曲线名清单
        if isinstance(resp.get("items"), list):
            for entry in resp["items"]:
                if isinstance(entry, dict) and isinstance(entry.get("curves"), dict):
                    entry["available_curves"] = {
                        grp: list(series.keys()) if isinstance(series, dict) else []
                        for grp, series in entry["curves"].items()
                    }
                    entry.pop("curves", None)
        return resp

    def _tool_report_insights(self, args: dict[str, Any], user: dict | None) -> dict[str, Any]:
        scheme = str(args.get("scheme") or "").strip()
        filename = str(args.get("filename") or "").strip()
        report = self.adapter.request_json(
            "GET", "/api/report/summary", params={"scheme": scheme, "filename": filename}, current_user=user
        )
        insights: dict[str, Any] | None = None
        if args.get("include_insights", True) and report.get("has_result", True):
            try:
                raw_ins = self.adapter.request_json(
                    "GET", "/api/analysis/insights", params={"scheme": scheme, "filename": filename}, current_user=user
                )
                # 裁剪 365×24 热力图矩阵（8760 浮点）保留诊断摘要、瀑布图、桑基与典型日名称
                if isinstance(raw_ins, dict):
                    insights = {k: v for k, v in raw_ins.items() if k != "heatmap"}
                    if isinstance(raw_ins.get("heatmap"), dict):
                        insights["heatmap_summary"] = {
                            "title": raw_ins["heatmap"].get("title", ""),
                            "unit": raw_ins["heatmap"].get("unit", ""),
                            "max_value": raw_ins["heatmap"].get("max_value"),
                        }
            except McpBackendError:
                insights = None
        return {"ok": True, "report": report, "insights": insights}

    # ---- bridge & incremental 工具实现体 ----

    def _tool_bridge_list_or_get(self, args: dict[str, Any], user: dict | None) -> dict[str, Any]:
        scheme = str(args.get("scheme") or "").strip()
        if not scheme:
            raise ValueError("必须指定 scheme")
        bundle_name = str(args.get("bundle_name") or "").strip()
        if not bundle_name:
            return self.adapter.request_json("GET", "/api/bridge/bundles", params={"scheme": scheme}, current_user=user)
        bundle = self.adapter.request_json(
            "GET",
            "/api/bridge/bundle",
            params={"scheme": scheme, "bundle": bundle_name},
            current_user=user,
        )
        sig_filter = str(args.get("signal_type") or "").strip().upper()
        limit = max(1, min(500, int(args.get("point_limit") or 120)))
        pts = list(bundle.get("point_table") or [])
        if sig_filter:
            pts = [p for p in pts if str(p.get("signal_type") or "").upper() == sig_filter]
        out: dict[str, Any] = {
            "ok": True,
            "scheme": scheme,
            "bundle_name": bundle_name,
            "summary": bundle.get("summary"),
            "station": (bundle.get("runtime_model") or {}).get("station"),
            "buses": (bundle.get("runtime_model") or {}).get("buses"),
            "devices": (bundle.get("runtime_model") or {}).get("devices"),
            "topology_nodes": (bundle.get("topology_graph") or {}).get("nodes"),
            "point_total_matched": len(pts),
            "point_table": pts[:limit],
            "point_truncated": len(pts) > limit,
        }
        if bool(args.get("include_svg", False)):
            out["topology_svg"] = bundle.get("topology_svg", "")
        return out

    def _tool_bridge_planning_to_operation(self, args: dict[str, Any], user: dict | None) -> dict[str, Any]:
        scheme = str(args.get("scheme") or "").strip()
        if not scheme:
            raise ValueError("必须指定 scheme")
        body: dict[str, Any] = {"scheme": scheme}
        for k in ("result_filename", "station_name", "bundle_name", "quantity_overrides"):
            if args.get(k) not in (None, ""):
                body[k] = args[k]
        res = self.adapter.request_json("POST", "/api/bridge/planning-to-operation", json_body=body, current_user=user)
        return {
            "ok": True,
            "scheme": res.get("scheme", scheme),
            "bundle_name": res.get("bundle_name"),
            "summary": res.get("summary"),
            "saved": res.get("saved"),
            "point_count": len(res.get("point_table") or []),
            "device_count": len((res.get("runtime_model") or {}).get("devices") or []),
        }

    def _tool_bridge_operation_to_planning(self, args: dict[str, Any], user: dict | None) -> dict[str, Any]:
        if bool(args.get("preview_only", False)):
            body = {
                "runtime_model": args.get("runtime_model"),
                "point_table_csv": args.get("point_table_csv") or "",
                "station_name": args.get("station_name") or "imported_station",
            }
            return self.adapter.request_json("POST", "/api/bridge/preview-import", json_body=body, current_user=user)
        target_scheme = str(args.get("target_scheme") or "").strip()
        if not target_scheme:
            raise ValueError("非预览模式下必须指定 target_scheme")
        body = {
            "target_scheme": target_scheme,
            "source_scheme": args.get("source_scheme") or "",
            "bundle_name": args.get("bundle_name") or "",
            "runtime_model": args.get("runtime_model"),
            "point_table_csv": args.get("point_table_csv") or "",
            "station_name": args.get("station_name") or target_scheme,
            "template_scheme": args.get("template_scheme") or "",
            "expansion_headroom": int(args.get("expansion_headroom") if args.get("expansion_headroom") is not None else 10),
            "overwrite": bool(args.get("overwrite", False)),
            "create_incremental_project": bool(args.get("create_incremental_project", True)),
        }
        return self.adapter.request_json("POST", "/api/bridge/operation-to-planning", json_body=body, current_user=user)

    def _tool_bridge_delete_bundle(self, args: dict[str, Any], user: dict | None) -> dict[str, Any]:
        scheme = str(args.get("scheme") or "").strip()
        bundle_name = str(args.get("bundle_name") or "").strip()
        if not scheme or not bundle_name:
            raise ValueError("必须指定 scheme 与 bundle_name")
        _require_confirm(args, f"删除运行模型包「{scheme}/{bundle_name}」")
        return self.adapter.request_json(
            "DELETE",
            "/api/bridge/bundle",
            params={"scheme": scheme, "bundle": bundle_name},
            current_user=user,
        )

    def _tool_incremental_get_or_list(self, args: dict[str, Any], user: dict | None) -> dict[str, Any]:
        scheme = str(args.get("scheme") or "").strip()
        if not scheme:
            raise ValueError("必须指定 scheme")
        mode = str(args.get("mode") or "list").strip()
        if mode == "list":
            return self.adapter.request_json("GET", "/api/incremental/projects", params={"scheme": scheme}, current_user=user)
        if mode == "baseline_devices":
            params = {"scheme": scheme}
            if args.get("result_filename"):
                params["result"] = str(args["result_filename"]).strip()
            return self.adapter.request_json("GET", "/api/incremental/baseline-devices", params=params, current_user=user)
        project_id = str(args.get("project_id") or "").strip()
        if not project_id:
            raise ValueError(f"mode={mode} 时必须指定 project_id")
        if mode == "job_status":
            return self.adapter.request_json(
                "GET",
                "/api/incremental/job-status",
                params={"scheme": scheme, "project_id": project_id},
                current_user=user,
            )
        return self.adapter.request_json(
            "GET",
            "/api/incremental/project",
            params={"scheme": scheme, "project_id": project_id},
            current_user=user,
        )

    def _tool_incremental_save_project(self, args: dict[str, Any], user: dict | None) -> dict[str, Any]:
        scheme = str(args.get("scheme") or "").strip()
        if not scheme:
            raise ValueError("必须指定 scheme")
        body: dict[str, Any] = {"base_scheme": scheme}
        if args.get("project_id"):
            body["id"] = str(args["project_id"]).strip()
        for k in ("name", "base_result", "devices", "scenario"):
            if args.get(k) is not None:
                body[k] = args[k]
        return self.adapter.request_json("POST", "/api/incremental/projects", json_body=body, current_user=user)

    def _tool_incremental_run(self, args: dict[str, Any], user: dict | None) -> dict[str, Any]:
        scheme = str(args.get("scheme") or "").strip()
        project_id = str(args.get("project_id") or "").strip()
        action = str(args.get("action") or "").strip()
        if not scheme or not project_id:
            raise ValueError("必须指定 scheme 与 project_id")
        body: dict[str, Any] = {
            "scheme": scheme,
            "project_id": project_id,
            "sync": bool(args.get("sync", False)),
        }
        if action == "baseline":
            body["force"] = bool(args.get("force", False))
            return self.adapter.request_json("POST", "/api/incremental/run-baseline", json_body=body, current_user=user)
        if action == "optimize":
            return self.adapter.request_json("POST", "/api/incremental/run-optimize", json_body=body, current_user=user)
        if action == "evaluate":
            eval_all = bool(args.get("all", False))
            if not eval_all and not str(args.get("variant_id") or "").strip():
                raise ValueError("action=evaluate 时请提供 variant_id 或设置 all=true")
            body["all"] = eval_all
            body["only_stale"] = bool(args.get("only_stale", True))
            if args.get("variant_id"):
                body["variant_id"] = str(args["variant_id"]).strip()
            return self.adapter.request_json("POST", "/api/incremental/run-evaluate", json_body=body, current_user=user)
        raise ValueError(f"不支持的增量执行动作: {action}")

    def _tool_incremental_upsert_variant(self, args: dict[str, Any], user: dict | None) -> dict[str, Any]:
        scheme = str(args.get("scheme") or "").strip()
        project_id = str(args.get("project_id") or "").strip()
        name = str(args.get("name") or "").strip()
        if not scheme or not project_id or not name:
            raise ValueError("必须指定 scheme、project_id 与 name")
        body: dict[str, Any] = {
            "scheme": scheme,
            "project_id": project_id,
            "name": name,
            "add_quantities": args.get("add_quantities") if isinstance(args.get("add_quantities"), dict) else {},
            "note": str(args.get("note") or ""),
        }
        if args.get("variant_id"):
            body["variant_id"] = str(args["variant_id"]).strip()
        return self.adapter.request_json("POST", "/api/incremental/variants", json_body=body, current_user=user)

    def _tool_incremental_export_variant(self, args: dict[str, Any], user: dict | None) -> dict[str, Any]:
        scheme = str(args.get("scheme") or "").strip()
        project_id = str(args.get("project_id") or "").strip()
        variant_id = str(args.get("variant_id") or "").strip()
        target = str(args.get("target") or "").strip()
        if not scheme or not project_id or not variant_id:
            raise ValueError("必须指定 scheme、project_id 与 variant_id")
        if target == "operation":
            body: dict[str, Any] = {"scheme": scheme, "project_id": project_id, "variant_id": variant_id}
            if args.get("bundle_name"):
                body["bundle_name"] = str(args["bundle_name"]).strip()
            res = self.adapter.request_json("POST", "/api/incremental/variant-to-operation", json_body=body, current_user=user)
            return {
                "ok": True,
                "scheme": res.get("scheme", scheme),
                "bundle_name": res.get("bundle_name"),
                "summary": res.get("summary"),
                "saved": res.get("saved"),
            }
        if target == "scheme":
            target_scheme = str(args.get("target_scheme") or "").strip()
            if not target_scheme:
                raise ValueError("target=scheme 时必须指定 target_scheme")
            return self.adapter.request_json(
                "POST",
                "/api/incremental/variant-to-scheme",
                json_body={
                    "scheme": scheme,
                    "project_id": project_id,
                    "variant_id": variant_id,
                    "target_scheme": target_scheme,
                    "overwrite": bool(args.get("overwrite", False)),
                },
                current_user=user,
            )
        raise ValueError(f"不支持的导出目标: {target}")

    def _tool_incremental_delete(self, args: dict[str, Any], user: dict | None) -> dict[str, Any]:
        scheme = str(args.get("scheme") or "").strip()
        project_id = str(args.get("project_id") or "").strip()
        variant_id = str(args.get("variant_id") or "").strip()
        if not scheme or not project_id:
            raise ValueError("必须指定 scheme 与 project_id")
        if variant_id:
            _require_confirm(args, f"删除增量方案「{scheme}/{project_id}/{variant_id}」")
            return self.adapter.request_json(
                "DELETE",
                "/api/incremental/variant",
                params={"scheme": scheme, "project_id": project_id, "variant_id": variant_id},
                current_user=user,
            )
        _require_confirm(args, f"删除增量规划项目「{scheme}/{project_id}」")
        return self.adapter.request_json(
            "DELETE",
            "/api/incremental/project",
            params={"scheme": scheme, "project_id": project_id},
            current_user=user,
        )

    # =========================================================================
    # MCP Resources & Prompts
    # =========================================================================

    def _register_all_resources(self) -> None:
        self._resources = [
            McpResourceSpec(
                uri="powerplan://schemes",
                name="规划方案清单",
                description="当前系统内全部可见规划方案及其归属、更新时间 JSON 清单。",
                mime_type="application/json",
            ),
            McpResourceSpec(
                uri="powerplan://manual/outline",
                name="软件说明书提纲与核心指标口径",
                description="系统 15 章使用指南提纲与 LCOE / 绿电占比 / LOLE / EENS / Nadir / RoCoF 工程指标口径速查。",
                mime_type="text/markdown",
            ),
            McpResourceSpec(
                uri="powerplan://scheme/{scheme}/overview",
                name="单个规划方案参数概览",
                description="指定规划方案的规划参数、8 类设备表、装机上限、校验告警与 8760h 时序摘要。",
                mime_type="application/json",
                is_template=True,
            ),
        ]

    def _read_resource(self, uri: str, user: dict | None) -> tuple[str, str]:
        if uri == "powerplan://schemes":
            data = self._tool_scheme_list({}, user)
            return "application/json", json.dumps(data, ensure_ascii=False, indent=2)
        if uri == "powerplan://manual/outline":
            md = (
                "# 考察站风-光-氢-储-柴联合规划系统 · 指标与操作速查\n\n"
                "## 核心业务流\n"
                "1. **建方案与备数据**：`powerplan_scheme_create_or_copy` → `powerplan_weather_geocode` → `powerplan_weather_fetch_history` → `powerplan_curve_generate_load`\n"
                "2. **预检与规划求解**：`powerplan_opt_precheck` → `powerplan_opt_control(action='start')` → `powerplan_opt_status`\n"
                "3. **安全校核**：`powerplan_weather_apply_extreme_scenario` / `powerplan_reliability_control` / `powerplan_freq_control`\n"
                "4. **比选与汇总**：`powerplan_sensitivity_generate` → `powerplan_compare_schemes` → `powerplan_report_insights`\n"
                "5. **规划↔运行模型互转**：`powerplan_bridge_planning_to_operation`（生成运行模型/拓扑SVG/四遥点表）↔ `powerplan_bridge_operation_to_planning`（逆向生成规划基础模型）\n"
                "6. **增量规划与三维对比**：`powerplan_incremental_save_project` → `powerplan_incremental_run(action='optimize')` → `powerplan_incremental_upsert_variant` → `powerplan_incremental_run(action='evaluate', all=true)` → `powerplan_incremental_get_or_list(mode='project')` → `powerplan_incremental_export_variant`\n\n"
                "## 关键指标口径\n"
                "- **LCOE（元/kWh）**：全生命周期折旧投资 + 运行运维 + 燃料成本 / 年供电量。\n"
                "- **绿电占比（%）**：实际消纳风光电量 / 全年总用电负荷。\n"
                "- **LOLE（h/年） / EENS（kWh/年）**：蒙特卡洛仿真年失负荷期望小时数与年期望缺供电量。\n"
                "- **Nadir（Hz） / RoCoF（Hz/s）**：功率突扰后频率最低点（常规底线 49.5 Hz）与最大频率变化率。\n"
            )
            return "text/markdown", md
        m = re.fullmatch(r"powerplan://scheme/([^/]+)/overview", uri)
        if m:
            scheme = urlparse(f"http://x/{m.group(1)}").path.lstrip("/")
            from urllib.parse import unquote

            data = self._tool_scheme_get({"scheme": unquote(scheme)}, user)
            return "application/json", json.dumps(data, ensure_ascii=False, indent=2)
        raise FileNotFoundError(f"未知 MCP 资源 URI: {uri}")

    def _register_all_prompts(self) -> None:
        self._prompts["workflow_new_station_plan"] = McpPromptSpec(
            name="workflow_new_station_plan",
            description="引导 AI 完成新建站点方案、拉取 NASA 历史气象、求解前预检、MILP 求解并输出选型建议。",
            arguments=[
                {"name": "station_name", "description": "站点名称或地名（如 南极秦岭站）", "required": True},
                {"name": "scheme_name", "description": "新建规划方案名称", "required": True},
                {"name": "year", "description": "历史气象年份（如 2023）", "required": False},
            ],
            builder=lambda a: [
                {
                    "role": "user",
                    "content": {
                        "type": "text",
                        "text": (
                            f"请为站点「{a.get('station_name', '南极秦岭站')}」新建规划方案「{a.get('scheme_name', 'new_station_plan')}」并完成初步联合规划：\n"
                            f"1. 调用 `powerplan_scheme_create_or_copy` 新建方案；\n"
                            f"2. 调用 `powerplan_weather_geocode` 查询站点坐标，并调用 `powerplan_weather_fetch_history`（年份 {a.get('year', 2023)}）直接写入方案；\n"
                            "3. 调用 `powerplan_opt_precheck` 检查参数可行性；\n"
                            "4. 若预检通过，调用 `powerplan_opt_control` 启动规划求解并跟进状态，完成后调用 `powerplan_report_insights` 输出经济性与装机建议。"
                        ),
                    },
                }
            ],
        )
        self._prompts["workflow_extreme_weather_audit"] = McpPromptSpec(
            name="workflow_extreme_weather_audit",
            description="引导 AI 对指定方案执行极端气象推演、供电可靠性评估与 8760h 频率安全校核。",
            arguments=[{"name": "scheme", "description": "基准规划方案名", "required": True}],
            builder=lambda a: [
                {
                    "role": "user",
                    "content": {
                        "type": "text",
                        "text": (
                            f"请对规划方案「{a.get('scheme', '')}」执行完整的极地安全校核：\n"
                            "1. 读取 `powerplan_scheme_get` 与 `powerplan_eval_list_results` 确认最新求解结果；\n"
                            "2. 调用 `powerplan_reliability_status` 与 `powerplan_freq_status` 检查当前 LOLE/EENS 与最低频率 Nadir；\n"
                            "3. 若发现最低频率跌破 49.5 Hz，调用 `powerplan_freq_time_curve` 调取最差小时的暂态波形并分析构网储能增配建议；\n"
                            "4. 如需验证暴风雪极端天气冲击，先向我确认工况参数后再调用 `powerplan_weather_apply_extreme_scenario`。"
                        ),
                    },
                }
            ],
        )
        self._prompts["workflow_sensitivity_tradeoff"] = McpPromptSpec(
            name="workflow_sensitivity_tradeoff",
            description="引导 AI 设计批量扫参矩阵、汇总龙卷风敏感性并对代表方案做横向比选。",
            arguments=[
                {"name": "base_scheme", "description": "基准规划方案名", "required": True},
                {"name": "parameter_key", "description": "扫描参数键（如 green_power_ratio_lower / diesel_price）", "required": False},
            ],
            builder=lambda a: [
                {
                    "role": "user",
                    "content": {
                        "type": "text",
                        "text": (
                            f"请基于基准方案「{a.get('base_scheme', '')}」围绕参数 `{a.get('parameter_key', 'green_power_ratio_lower')}` 开展敏感性比选：\n"
                            "1. 先检查基准方案参数与求解结果；\n"
                            "2. 提出合理的 3–5 档扫描序列，确认后调用 `powerplan_sensitivity_generate` 批量排队；\n"
                            "3. 全部算完后调用 `powerplan_sensitivity_summary` 和 `powerplan_compare_schemes` 找出度电成本与绿电占比的拐点并给出定稿建议。"
                        ),
                    },
                }
            ],
        )
        self._prompts["workflow_incremental_and_bridge"] = McpPromptSpec(
            name="workflow_incremental_and_bridge",
            description="引导 AI 完成“规划↔运行模型互转 → 增量规划优化 → 人工多方案安全/低碳/经济三维对比 → 扩建后运行模型交付”全闭环。",
            arguments=[
                {"name": "base_scheme", "description": "已有电力能源系统基准方案名", "required": True},
                {"name": "load_scale", "description": "负荷增长倍数（如 1.2）", "required": False},
            ],
            builder=lambda a: [
                {
                    "role": "user",
                    "content": {
                        "type": "text",
                        "text": (
                            f"请基于已有电力能源系统「{a.get('base_scheme', '')}」（负荷倍数 {a.get('load_scale', '1.0')}）开展规划↔运行闭环增量规划与三维对比：\n"
                            "1. 调用 `powerplan_bridge_planning_to_operation` 生成现状系统的运行模型、一次接线拓扑图与四遥点表；\n"
                            "2. 调用 `powerplan_incremental_save_project` 创建增量项目并配置扩建上下限与负荷增长工况；\n"
                            "3. 调用 `powerplan_incremental_run(action='optimize')` 求解增量规划最优解，再用 `powerplan_incremental_upsert_variant` 构造 2 组人工备选增量方案并调用 `powerplan_incremental_run(action='evaluate', all=true)` 智能评估；\n"
                            "4. 调用 `powerplan_incremental_get_or_list(mode='project')` 输出各方案相对现状系统在安全性、低碳性与经济性三大维度的 Δ/% 对比结论，并将推荐方案通过 `powerplan_incremental_export_variant` 导出为扩建后运行模型与正式规划方案。"
                        ),
                    },
                }
            ],
        )


def _jsonrpc_result(req_id: Any, result: Any) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _jsonrpc_error(req_id: Any, code: int, message: str, data: Any = None) -> dict[str, Any]:
    err: dict[str, Any] = {"code": int(code), "message": str(message)}
    if data is not None:
        err["data"] = data
    return {"jsonrpc": "2.0", "id": req_id, "error": err}


def _make_header_getter(headers: dict[str, str] | Any | None) -> Callable[[str], str]:
    if headers is None:
        return lambda _name: ""
    if hasattr(headers, "get"):
        lower_map = {str(k).lower(): str(v) for k, v in headers.items()} if isinstance(headers, dict) else None

        def _get(name: str) -> str:
            if lower_map is not None:
                return lower_map.get(name.lower(), "")
            return str(headers.get(name) or headers.get(name.lower()) or "")

        return _get
    return lambda _name: ""


# =========================================================================
# 进程内单例工厂（供 server.py 嵌入使用）
# =========================================================================

_EMBEDDED_MCP_LOCK = threading.Lock()
_EMBEDDED_MCP_INSTANCE: PowerPlanMcpServer | None = None


def get_embedded_mcp_server(server_module: Any) -> PowerPlanMcpServer:
    """获取绑定到 server.py 进程内的 MCP 服务单例。"""
    global _EMBEDDED_MCP_INSTANCE
    if _EMBEDDED_MCP_INSTANCE is not None:
        return _EMBEDDED_MCP_INSTANCE
    with _EMBEDDED_MCP_LOCK:
        if _EMBEDDED_MCP_INSTANCE is None:
            _EMBEDDED_MCP_INSTANCE = PowerPlanMcpServer(DirectServerAdapter(server_module))
        return _EMBEDDED_MCP_INSTANCE
