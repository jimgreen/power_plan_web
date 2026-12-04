#!/usr/bin/env python3
"""Power Plan Web · DeepSeek + Agent Harness 核心引擎。

提供面向电力规划工程场景的实用化 AI 智能体执行框架（Agent Harness）：
1. DeepSeek OpenAI-Compatible 原生流式客户端（兼容 deepseek-chat / deepseek-reasoner 及自定义兼容端点）；
2. 自动桥接 mcp_service 全部 31 个带模块前缀与风险分级的业务工具为 Function Calling；
3. 多步 ReAct 工具编排循环（步数预算、结果摘要截断、耗时统计与可审计轨迹）；
4. 分级人工审批门控（Human-in-the-Loop）：只读自动放行，写/控机/高危删除暂停等待前端显式批准；
5. 本地 SQLite（WAL）多轮会话与待审批任务持久化；
6. 配置安全隔离（API Key 仅后端落盘，对外永不回传明文）与无 Key 本地只读快捷工具直通。
"""

from __future__ import annotations

import json
import os
import secrets
import sqlite3
import ssl
import tempfile
import threading
import time
from contextlib import closing
from pathlib import Path
from typing import Any, Callable, Iterator
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

try:
    import certifi
except ImportError:  # pragma: no cover
    certifi = None  # type: ignore[assignment]

import mcp_service

WEB_ROOT = Path(__file__).resolve().parent
DEFAULT_CONFIG_PATH = WEB_ROOT / ".ai_assistant_config.json"
DEFAULT_SESSION_DB_PATH = WEB_ROOT / "power_plan_ai_sessions.sqlite3"

DEFAULT_DEEPSEEK_BASE_URL = "https://api.deepseek.com"
DEFAULT_DEEPSEEK_MODEL = "deepseek-chat"
SUPPORTED_MODELS = (
    {"id": "deepseek-chat", "label": "DeepSeek Chat (推荐 · 工具编排快)"},
    {"id": "deepseek-reasoner", "label": "DeepSeek Reasoner (深度推理)"},
)
APPROVAL_POLICIES = ("write_and_control", "destructive_only")
MAX_HARNESS_STEPS = 8
MAX_TOOL_RESULT_CHARS = 12000
MAX_HISTORY_MESSAGES = 36


def _now_iso() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())


def _build_ssl_context() -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    if certifi is not None:
        try:
            ctx.load_verify_locations(cafile=certifi.where())
        except Exception:
            pass
    return ctx


def _mask_api_key(key: str) -> str:
    clean = str(key or "").strip()
    if not clean:
        return ""
    if len(clean) <= 8:
        return "*" * len(clean)
    return f"{clean[:4]}{'*' * max(4, min(12, len(clean) - 8))}{clean[-4:]}"


def _normalize_base_url(url: str) -> str:
    clean = str(url or "").strip().rstrip("/")
    if not clean:
        return DEFAULT_DEEPSEEK_BASE_URL
    if clean.endswith("/chat/completions"):
        clean = clean[: -len("/chat/completions")]
    return clean


def _chat_completions_url(base_url: str) -> str:
    norm = _normalize_base_url(base_url)
    if norm.endswith("/v1"):
        return f"{norm}/chat/completions"
    return f"{norm}/chat/completions"


# =========================================================================
# 本地安全配置存储（API Key 永不回传前端明文）
# =========================================================================


class AiConfigStore:
    """线程安全的本地 AI 配置管理器（支持环境变量 + 本地配置文件）。"""

    def __init__(self, config_path: Path | None = None) -> None:
        self.config_path = Path(config_path or os.environ.get("POWER_PLAN_AI_CONFIG") or DEFAULT_CONFIG_PATH)
        self._lock = threading.Lock()

    def _read_file_unlocked(self) -> dict[str, Any]:
        if not self.config_path.exists():
            return {}
        try:
            data = json.loads(self.config_path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def get_effective_config(self) -> dict[str, Any]:
        with self._lock:
            stored = self._read_file_unlocked()
        file_key = str(stored.get("api_key") or "").strip()
        env_key = str(os.environ.get("DEEPSEEK_API_KEY") or "").strip()
        api_key = file_key or env_key
        key_source = "config" if file_key else ("env" if env_key else "none")
        base_url = _normalize_base_url(
            str(stored.get("base_url") or os.environ.get("DEEPSEEK_BASE_URL") or DEFAULT_DEEPSEEK_BASE_URL)
        )
        model = str(stored.get("model") or os.environ.get("DEEPSEEK_MODEL") or DEFAULT_DEEPSEEK_MODEL).strip() or DEFAULT_DEEPSEEK_MODEL
        approval_policy = str(stored.get("approval_policy") or "write_and_control").strip()
        if approval_policy not in APPROVAL_POLICIES:
            approval_policy = "write_and_control"
        try:
            temperature = float(stored.get("temperature", 0.2))
        except (TypeError, ValueError):
            temperature = 0.2
        temperature = max(0.0, min(1.5, temperature))
        return {
            "api_key": api_key,
            "key_source": key_source,
            "base_url": base_url,
            "model": model,
            "approval_policy": approval_policy,
            "temperature": temperature,
        }

    def get_public_config(self) -> dict[str, Any]:
        cfg = self.get_effective_config()
        return {
            "has_api_key": bool(cfg["api_key"]),
            "api_key_masked": _mask_api_key(cfg["api_key"]),
            "key_source": cfg["key_source"],
            "base_url": cfg["base_url"],
            "model": cfg["model"],
            "approval_policy": cfg["approval_policy"],
            "temperature": cfg["temperature"],
            "supported_models": list(SUPPORTED_MODELS),
        }

    def update_config(self, patch: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(patch, dict):
            raise ValueError("配置必须为 JSON 对象")
        with self._lock:
            stored = self._read_file_unlocked()
            if "api_key" in patch:
                raw_key = str(patch.get("api_key") or "").strip()
                if patch.get("clear_api_key"):
                    stored.pop("api_key", None)
                elif raw_key and "*" not in raw_key:
                    stored["api_key"] = raw_key
            elif patch.get("clear_api_key"):
                stored.pop("api_key", None)
            if "base_url" in patch:
                url = _normalize_base_url(str(patch.get("base_url") or ""))
                if not (url.startswith("https://") or url.startswith("http://")):
                    raise ValueError("Base URL 必须以 http:// 或 https:// 开头")
                stored["base_url"] = url
            if "model" in patch:
                model = str(patch.get("model") or "").strip()
                if not model or len(model) > 80:
                    raise ValueError("模型名称不合法")
                stored["model"] = model
            if "approval_policy" in patch:
                pol = str(patch.get("approval_policy") or "").strip()
                if pol not in APPROVAL_POLICIES:
                    raise ValueError(f"审批策略必须为 {APPROVAL_POLICIES} 之一")
                stored["approval_policy"] = pol
            if "temperature" in patch:
                try:
                    t = float(patch["temperature"])
                except (TypeError, ValueError) as exc:
                    raise ValueError("temperature 必须为数值") from exc
                stored["temperature"] = max(0.0, min(1.5, t))

            self.config_path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(prefix=".ai_cfg.", suffix=".tmp", dir=str(self.config_path.parent))
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fp:
                    json.dump(stored, fp, ensure_ascii=False, indent=2)
                os.replace(tmp_name, self.config_path)
            except Exception:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
                raise
        return self.get_public_config()


# =========================================================================
# SQLite 会话与审批状态持久化（WAL 并发安全）
# =========================================================================


class AiSessionStore:
    """持久化每个用户的 AI 对话会话、工具轨迹与待审批队列。"""

    def __init__(self, db_path: Path | None = None) -> None:
        self.db_path = Path(db_path or os.environ.get("POWER_PLAN_AI_SESSION_DB") or DEFAULT_SESSION_DB_PATH)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 5000")
        conn.execute("PRAGMA foreign_keys = ON")
        return conn

    def _init_db(self) -> None:
        with self._lock:
            with closing(self._connect()) as conn:
                try:
                    conn.execute("PRAGMA journal_mode = WAL")
                except sqlite3.Error:
                    pass
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS ai_sessions (
                        id TEXT PRIMARY KEY,
                        username TEXT NOT NULL,
                        title TEXT NOT NULL,
                        page_context TEXT NOT NULL DEFAULT '{}',
                        messages_json TEXT NOT NULL DEFAULT '[]',
                        pending_approval_json TEXT NOT NULL DEFAULT '',
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    )
                    """
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_ai_sessions_user_updated ON ai_sessions(username, updated_at DESC)"
                )
                conn.commit()

    def list_sessions(self, username: str, limit: int = 30) -> list[dict[str, Any]]:
        clean_user = str(username or "local").strip() or "local"
        with closing(self._connect()) as conn:
            rows = conn.execute(
                """
                SELECT id, title, page_context, pending_approval_json, created_at, updated_at, messages_json
                FROM ai_sessions
                WHERE username = ?
                ORDER BY updated_at DESC
                LIMIT ?
                """,
                (clean_user, max(1, min(100, int(limit)))),
            ).fetchall()
        result: list[dict[str, Any]] = []
        for row in rows:
            try:
                msgs = json.loads(row["messages_json"] or "[]")
            except Exception:
                msgs = []
            result.append(
                {
                    "id": row["id"],
                    "title": row["title"],
                    "message_count": len(msgs),
                    "has_pending_approval": bool(row["pending_approval_json"]),
                    "created_at": row["created_at"],
                    "updated_at": row["updated_at"],
                }
            )
        return result

    def get_session(self, session_id: str, username: str) -> dict[str, Any] | None:
        clean_user = str(username or "local").strip() or "local"
        with closing(self._connect()) as conn:
            row = conn.execute(
                """
                SELECT id, username, title, page_context, messages_json, pending_approval_json, created_at, updated_at
                FROM ai_sessions
                WHERE id = ? AND username = ?
                """,
                (session_id, clean_user),
            ).fetchone()
        if not row:
            return None
        return {
            "id": row["id"],
            "username": row["username"],
            "title": row["title"],
            "page_context": _safe_json_loads(row["page_context"], {}),
            "messages": _safe_json_loads(row["messages_json"], []),
            "pending_approval": _safe_json_loads(row["pending_approval_json"], None) if row["pending_approval_json"] else None,
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def upsert_session(
        self,
        *,
        session_id: str,
        username: str,
        title: str,
        page_context: dict[str, Any],
        messages: list[dict[str, Any]],
        pending_approval: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        clean_user = str(username or "local").strip() or "local"
        now = _now_iso()
        trimmed = messages[-MAX_HISTORY_MESSAGES:] if len(messages) > MAX_HISTORY_MESSAGES else messages
        pending_str = json.dumps(pending_approval, ensure_ascii=False) if pending_approval else ""
        with self._lock:
            with closing(self._connect()) as conn:
                existing = conn.execute("SELECT created_at FROM ai_sessions WHERE id = ?", (session_id,)).fetchone()
                created_at = existing["created_at"] if existing else now
                conn.execute(
                    """
                    INSERT INTO ai_sessions (id, username, title, page_context, messages_json, pending_approval_json, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET
                        title = excluded.title,
                        page_context = excluded.page_context,
                        messages_json = excluded.messages_json,
                        pending_approval_json = excluded.pending_approval_json,
                        updated_at = excluded.updated_at
                    """,
                    (
                        session_id,
                        clean_user,
                        title[:80] or "新对话",
                        json.dumps(page_context or {}, ensure_ascii=False),
                        json.dumps(trimmed, ensure_ascii=False),
                        pending_str,
                        created_at,
                        now,
                    ),
                )
                conn.commit()
        return {
            "id": session_id,
            "username": clean_user,
            "title": title[:80] or "新对话",
            "page_context": page_context or {},
            "messages": trimmed,
            "pending_approval": pending_approval,
            "created_at": created_at,
            "updated_at": now,
        }

    def delete_session(self, session_id: str, username: str) -> bool:
        clean_user = str(username or "local").strip() or "local"
        with self._lock:
            with closing(self._connect()) as conn:
                cur = conn.execute("DELETE FROM ai_sessions WHERE id = ? AND username = ?", (session_id, clean_user))
                conn.commit()
                return cur.rowcount > 0


def _safe_json_loads(raw: str | None, default: Any) -> Any:
    if not raw:
        return default
    try:
        return json.loads(raw)
    except Exception:
        return default


# =========================================================================
# DeepSeek OpenAI-Compatible 流式客户端
# =========================================================================


class DeepSeekStreamClient:
    """基于 Python 标准库 + certifi 的 DeepSeek 流式对话客户端（支持工具调用与推理链）。"""

    def __init__(self, *, timeout: float = 120.0) -> None:
        self.timeout = float(timeout)
        self._ssl_ctx = _build_ssl_context()

    def test_connection(self, *, api_key: str, base_url: str, model: str) -> dict[str, Any]:
        if not api_key:
            raise ValueError("尚未配置 DeepSeek API Key")
        url = _chat_completions_url(base_url)
        body = json.dumps(
            {
                "model": model,
                "messages": [{"role": "user", "content": "回复 OK"}],
                "max_tokens": 16,
                "stream": False,
            },
            ensure_ascii=False,
        ).encode("utf-8")
        req = Request(
            url,
            data=body,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {api_key}",
                "Accept": "application/json",
            },
            method="POST",
        )
        t0 = time.monotonic()
        try:
            with urlopen(req, timeout=20.0, context=self._ssl_ctx) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                data = json.loads(raw)
        except HTTPError as exc:
            detail = _extract_http_error_detail(exc)
            raise RuntimeError(f"DeepSeek 接口返回 HTTP {exc.code}：{detail}") from exc
        except URLError as exc:
            raise RuntimeError(f"无法连接 DeepSeek 接口（{url}）：{exc.reason}") from exc
        elapsed_ms = int((time.monotonic() - t0) * 1000)
        reply = ""
        choices = data.get("choices") or []
        if choices and isinstance(choices[0], dict):
            msg = choices[0].get("message") or {}
            reply = str(msg.get("content") or msg.get("reasoning_content") or "").strip()[:80]
        return {"ok": True, "model": data.get("model") or model, "latency_ms": elapsed_ms, "reply": reply}

    def stream_chat(
        self,
        *,
        api_key: str,
        base_url: str,
        model: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        temperature: float = 0.2,
    ) -> Iterator[dict[str, Any]]:
        """流式调用 DeepSeek Chat Completions，逐条 yield 归一化 chunk 事件。"""
        url = _chat_completions_url(base_url)
        payload: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "stream": True,
        }
        # deepseek-reasoner 不建议传 temperature（或忽略），chat 传可控低温度提升工具参数准确度
        if "reasoner" not in model.lower():
            payload["temperature"] = temperature
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"

        req = Request(
            url,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {api_key}",
                "Accept": "text/event-stream",
            },
            method="POST",
        )
        try:
            with urlopen(req, timeout=self.timeout, context=self._ssl_ctx) as resp:
                for raw_line in resp:
                    line = raw_line.decode("utf-8", errors="replace").strip()
                    if not line or line.startswith(":"):
                        continue
                    if not line.startswith("data:"):
                        continue
                    data_str = line[5:].strip()
                    if data_str == "[DONE]":
                        break
                    try:
                        chunk = json.loads(data_str)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(chunk, dict):
                        yield chunk
        except HTTPError as exc:
            detail = _extract_http_error_detail(exc)
            raise RuntimeError(f"DeepSeek 接口请求失败（HTTP {exc.code}）：{detail}") from exc
        except URLError as exc:
            raise RuntimeError(f"无法连接 DeepSeek 接口（{url}）：{exc.reason}") from exc


def _extract_http_error_detail(exc: HTTPError) -> str:
    try:
        raw = exc.read().decode("utf-8", errors="replace")
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            err = parsed.get("error")
            if isinstance(err, dict):
                return str(err.get("message") or err.get("code") or raw[:300])
            return str(parsed.get("message") or raw[:300])
        return raw[:300]
    except Exception:
        return str(exc.reason or "")


# =========================================================================
# Agent Harness 编排与执行引擎
# =========================================================================


class PowerPlanAiHarness:
    """结合 DeepSeek 推理/函数调用能力与 MCP 31 工具安全护栏的工程智能体执行框架。"""

    def __init__(
        self,
        mcp_server_provider: Callable[[], mcp_service.PowerPlanMcpServer],
        *,
        config_store: AiConfigStore | None = None,
        session_store: AiSessionStore | None = None,
        llm_client: DeepSeekStreamClient | None = None,
    ) -> None:
        self._get_mcp = mcp_server_provider
        self.config_store = config_store or AiConfigStore()
        self.session_store = session_store or AiSessionStore()
        self.llm_client = llm_client or DeepSeekStreamClient()

    def openai_tools_schema(self) -> list[dict[str, Any]]:
        """将 MCP 31 个工具自动映射为 DeepSeek/OpenAI Function Calling 工具定义。"""
        mcp_srv = self._get_mcp()
        tools: list[dict[str, Any]] = []
        for spec in mcp_srv._tools.values():
            mcp_dict = spec.to_mcp_dict()
            tools.append(
                {
                    "type": "function",
                    "function": {
                        "name": mcp_dict["name"],
                        "description": mcp_dict["description"],
                        "parameters": mcp_dict["inputSchema"],
                    },
                }
            )
        return tools

    def _tool_meta(self, tool_name: str) -> dict[str, Any]:
        mcp_srv = self._get_mcp()
        spec = mcp_srv._tools.get(tool_name)
        if not spec:
            return {"title": tool_name, "module": "unknown", "risk_level": "write", "requires_confirm": False}
        return {
            "title": spec.title,
            "module": spec.module,
            "risk_level": spec.risk_level,
            "requires_confirm": spec.requires_confirm,
        }

    def _requires_approval(self, tool_name: str, policy: str) -> bool:
        meta = self._tool_meta(tool_name)
        risk = meta["risk_level"]
        if risk == "read_only":
            return False
        if policy == "destructive_only":
            return risk == "destructive"
        # 默认 write_and_control：写操作、控机计算、高危删除均需人工审批
        return risk in {"write", "control", "destructive"}

    def _build_system_prompt(self, page_context: dict[str, Any], current_user: dict | None) -> str:
        page = str(page_context.get("page") or "index.html")
        scheme = str(page_context.get("scheme") or "")
        result_file = str(page_context.get("result_file") or "")
        lang = str(page_context.get("language") or "zh-CN")
        username = str((current_user or {}).get("username") or "local")
        lang_hint = {"zh-CN": "简体中文", "en-US": "English", "ru-RU": "Русский"}.get(lang, "简体中文")

        ctx_lines = [
            f"- 当前页面：{page}",
            f"- 当前选中方案：{scheme or '（未选中，如需请先调 powerplan_scheme_list 查看）'}",
            f"- 当前结果文件：{result_file or '（默认 opt_results.xlsx）'}",
            f"- 当前操作账号：{username}",
            f"- 回复语言：{lang_hint}",
        ]
        return (
            "你是「考察站风-光-氢-储-柴联合规划系统」的内置工程 AI 规划助手（基于 DeepSeek + Agent Harness）。\n"
            "你的目标是帮助电力规划工程师真实完成分析、建模、预检、求解调度、安全校核与方案比选。\n\n"
            "## 当前工作区上下文\n"
            + "\n".join(ctx_lines)
            + "\n\n## 工作准则（必须遵守）\n"
            "1. **用真实数据说话，严禁编造指标**：回答关于方案参数、度电成本(LCOE)、绿电占比、LOLE/EENS、频率 Nadir/RoCoF、后台任务的问题前，必须先调用只读工具获取真实数据。\n"
            "2. **先查后改、先预检后求解**：修改参数前先读原方案；准备启动 MILP 规划求解前，优先调用 `powerplan_opt_precheck` 检查可行性并汇报风险。\n"
            "3. **修改方案尽量用局部 Patch**：修改参数优先使用 `powerplan_scheme_update_parameters`，只传要变更的字段，避免破坏其他配置。\n"
            "4. **尊重人工审批护栏**：写操作、启停计算任务与删除操作会由 Harness 弹窗交由用户确认。发起前请在回复中清晰说明修改理由与预期影响。\n"
            "5. **表达严谨紧凑**：用简洁工程语言输出结论，善用 Markdown 表格对比关键指标（带单位），给出明确可执行的下一步建议。"
        )

    def _execute_tool(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        current_user: dict | None,
        *,
        auto_confirm: bool = False,
    ) -> dict[str, Any]:
        mcp_srv = self._get_mcp()
        spec = mcp_srv._tools.get(tool_name)
        meta = self._tool_meta(tool_name)
        if spec is None:
            return {
                "ok": False,
                "name": tool_name,
                "title": tool_name,
                "module": "unknown",
                "risk_level": "unknown",
                "duration_ms": 0,
                "summary": f"未知工具: {tool_name}",
                "data": {"ok": False, "error": f"未知工具: {tool_name}"},
                "links": [],
                "mutated": False,
            }
        call_args = dict(arguments or {})
        if auto_confirm and spec.requires_confirm:
            call_args["confirm"] = True
        t0 = time.monotonic()
        try:
            output = spec.handler(call_args, current_user)
            structured = output if isinstance(output, dict) else {"result": output}
            ok = bool(structured.get("ok", True))
            summary = _summarize_tool_output(tool_name, structured)
            links = _extract_action_links(tool_name, call_args, structured)
            mutated = spec.risk_level in {"write", "control", "destructive"} and ok
        except Exception as exc:
            structured = {"ok": False, "error": str(exc)}
            ok = False
            summary = f"失败：{exc}"
            links = []
            mutated = False
        duration_ms = int((time.monotonic() - t0) * 1000)
        return {
            "ok": ok,
            "name": tool_name,
            "title": meta["title"],
            "module": meta["module"],
            "risk_level": meta["risk_level"],
            "duration_ms": duration_ms,
            "summary": summary,
            "data": structured,
            "links": links,
            "mutated": mutated,
        }

    def run_quick_tool(
        self,
        *,
        tool_name: str,
        arguments: dict[str, Any],
        current_user: dict | None,
    ) -> dict[str, Any]:
        """无 API Key 离线快捷诊断直通：仅允许执行 read_only 安全工具。"""
        meta = self._tool_meta(tool_name)
        if meta["risk_level"] != "read_only":
            raise ValueError("快捷直通仅支持只读工具，写操作与控机指令请通过 AI 对话审批执行")
        return self._execute_tool(tool_name, arguments, current_user, auto_confirm=False)

    def stream_chat(
        self,
        *,
        message: str,
        session_id: str = "",
        page_context: dict[str, Any] | None = None,
        model_override: str = "",
        current_user: dict | None = None,
    ) -> Iterator[dict[str, Any]]:
        """执行一轮用户消息的 DeepSeek + Harness 流式编排。"""
        user_text = str(message or "").strip()
        if not user_text:
            yield {"type": "error", "code": "empty_message", "message": "请输入要咨询或执行的指令"}
            return

        cfg = self.config_store.get_effective_config()
        if not cfg["api_key"]:
            yield {
                "type": "error",
                "code": "missing_api_key",
                "message": "尚未配置 DeepSeek API Key，请点击右上角「设置」填入 Key（或配置环境变量 DEEPSEEK_API_KEY）。未配置 Key 时也可直接使用上方「快捷只读诊断」按钮。",
            }
            return

        username = str((current_user or {}).get("username") or "local").strip() or "local"
        ctx = dict(page_context or {})
        sid = str(session_id or "").strip() or f"ai_{secrets.token_hex(8)}"
        existing = self.session_store.get_session(sid, username)
        history: list[dict[str, Any]] = list(existing["messages"]) if existing else []
        title = existing["title"] if existing else user_text[:28]

        history.append({"role": "user", "content": user_text})
        self.session_store.upsert_session(
            session_id=sid,
            username=username,
            title=title,
            page_context=ctx,
            messages=history,
            pending_approval=None,
        )
        yield {"type": "session", "session_id": sid, "title": title}

        model = str(model_override or cfg["model"] or DEFAULT_DEEPSEEK_MODEL).strip()
        yield from self._run_harness_loop(
            session_id=sid,
            username=username,
            title=title,
            page_context=ctx,
            history=history,
            cfg={**cfg, "model": model},
            current_user=current_user,
        )

    def stream_resolve_approval(
        self,
        *,
        session_id: str,
        approval_id: str,
        approve: bool,
        page_context: dict[str, Any] | None = None,
        current_user: dict | None = None,
    ) -> Iterator[dict[str, Any]]:
        """处理用户对高危/写/控机工具的批准或拒绝，并在批准后流式续跑 Harness 循环。"""
        username = str((current_user or {}).get("username") or "local").strip() or "local"
        sess = self.session_store.get_session(session_id, username)
        if not sess:
            yield {"type": "error", "code": "session_not_found", "message": "会话不存在或已过期"}
            return
        pending = sess.get("pending_approval")
        if not isinstance(pending, dict) or str(pending.get("approval_id") or "") != str(approval_id or ""):
            yield {"type": "error", "code": "approval_not_found", "message": "该审批请求已处理或已失效"}
            return

        history: list[dict[str, Any]] = list(sess.get("messages") or [])
        ctx = dict(page_context or sess.get("page_context") or {})
        title = str(sess.get("title") or "新对话")
        calls = pending.get("calls") or []
        model = str(pending.get("model") or self.config_store.get_effective_config()["model"])
        cfg = {**self.config_store.get_effective_config(), "model": model}

        if not approve:
            for item in calls:
                cid = str(item.get("call_id") or "")
                tname = str(item.get("name") or "")
                rejected_payload = {"ok": False, "rejected_by_user": True, "message": "用户拒绝执行此操作"}
                history.append(
                    {
                        "role": "tool",
                        "tool_call_id": cid,
                        "name": tname,
                        "content": json.dumps(rejected_payload, ensure_ascii=False),
                    }
                )
                yield {
                    "type": "tool_result",
                    "call_id": cid,
                    "name": tname,
                    "title": item.get("title") or tname,
                    "module": item.get("module") or "",
                    "risk_level": item.get("risk_level") or "write",
                    "ok": False,
                    "rejected": True,
                    "duration_ms": 0,
                    "summary": "已由用户拒绝执行",
                    "data": rejected_payload,
                    "links": [],
                    "mutated": False,
                }
            cancel_msg = "已取消执行上述待审批操作，未对系统方案或后台任务做任何改动。"
            history.append({"role": "assistant", "content": cancel_msg})
            self.session_store.upsert_session(
                session_id=session_id,
                username=username,
                title=title,
                page_context=ctx,
                messages=history,
                pending_approval=None,
            )
            yield {"type": "text_delta", "delta": cancel_msg}
            yield {"type": "done", "session_id": session_id, "steps": 0, "mutated": False}
            return

        # 批准执行：顺序运行待审批工具并续跑 DeepSeek 总结
        any_mutated = False
        for item in calls:
            cid = str(item.get("call_id") or "")
            tname = str(item.get("name") or "")
            targs = item.get("arguments") if isinstance(item.get("arguments"), dict) else {}
            yield {
                "type": "tool_start",
                "call_id": cid,
                "name": tname,
                "title": item.get("title") or tname,
                "module": item.get("module") or "",
                "risk_level": item.get("risk_level") or "write",
                "arguments": targs,
            }
            res = self._execute_tool(tname, targs, current_user, auto_confirm=True)
            if res["mutated"]:
                any_mutated = True
            history.append(
                {
                    "role": "tool",
                    "tool_call_id": cid,
                    "name": tname,
                    "content": _truncate_tool_json(res["data"]),
                }
            )
            yield {"type": "tool_result", "call_id": cid, **res}

        self.session_store.upsert_session(
            session_id=session_id,
            username=username,
            title=title,
            page_context=ctx,
            messages=history,
            pending_approval=None,
        )
        yield from self._run_harness_loop(
            session_id=session_id,
            username=username,
            title=title,
            page_context=ctx,
            history=history,
            cfg=cfg,
            current_user=current_user,
            initial_mutated=any_mutated,
        )

    def _run_harness_loop(
        self,
        *,
        session_id: str,
        username: str,
        title: str,
        page_context: dict[str, Any],
        history: list[dict[str, Any]],
        cfg: dict[str, Any],
        current_user: dict | None,
        initial_mutated: bool = False,
    ) -> Iterator[dict[str, Any]]:
        tools = self.openai_tools_schema()
        system_prompt = self._build_system_prompt(page_context, current_user)
        any_mutated = initial_mutated
        usage_summary: dict[str, Any] = {}

        for step in range(1, MAX_HARNESS_STEPS + 1):
            yield {"type": "step", "step": step, "max_steps": MAX_HARNESS_STEPS}
            llm_messages = [{"role": "system", "content": system_prompt}, *_sanitize_messages_for_llm(history)]

            content_parts: list[str] = []
            reasoning_parts: list[str] = []
            tool_calls_map: dict[int, dict[str, Any]] = {}

            try:
                for chunk in self.llm_client.stream_chat(
                    api_key=cfg["api_key"],
                    base_url=cfg["base_url"],
                    model=cfg["model"],
                    messages=llm_messages,
                    tools=tools,
                    temperature=cfg["temperature"],
                ):
                    if isinstance(chunk.get("usage"), dict):
                        usage_summary = chunk["usage"]
                    choices = chunk.get("choices") or []
                    if not choices or not isinstance(choices[0], dict):
                        continue
                    delta = choices[0].get("delta") or {}
                    if not isinstance(delta, dict):
                        continue

                    r_piece = delta.get("reasoning_content")
                    if r_piece:
                        r_text = str(r_piece)
                        reasoning_parts.append(r_text)
                        yield {"type": "reasoning_delta", "delta": r_text}

                    c_piece = delta.get("content")
                    if c_piece:
                        c_text = str(c_piece)
                        content_parts.append(c_text)
                        yield {"type": "text_delta", "delta": c_text}

                    tc_deltas = delta.get("tool_calls")
                    if isinstance(tc_deltas, list):
                        for tc in tc_deltas:
                            if not isinstance(tc, dict):
                                continue
                            idx = int(tc.get("index", 0))
                            slot = tool_calls_map.setdefault(
                                idx,
                                {"id": "", "type": "function", "function": {"name": "", "arguments": ""}},
                            )
                            if tc.get("id"):
                                slot["id"] = str(tc["id"])
                            fn = tc.get("function")
                            if isinstance(fn, dict):
                                if fn.get("name"):
                                    slot["function"]["name"] += str(fn["name"])
                                if fn.get("arguments"):
                                    slot["function"]["arguments"] += str(fn["arguments"])
            except Exception as exc:
                self.session_store.upsert_session(
                    session_id=session_id,
                    username=username,
                    title=title,
                    page_context=page_context,
                    messages=history,
                    pending_approval=None,
                )
                yield {"type": "error", "code": "llm_error", "message": str(exc)}
                return

            full_content = "".join(content_parts)
            full_reasoning = "".join(reasoning_parts)
            ordered_calls = [tool_calls_map[k] for k in sorted(tool_calls_map)]
            for idx, tc in enumerate(ordered_calls):
                if not tc["id"]:
                    tc["id"] = f"call_{step}_{idx}_{secrets.token_hex(4)}"

            assistant_msg: dict[str, Any] = {"role": "assistant", "content": full_content}
            if full_reasoning:
                assistant_msg["reasoning_content"] = full_reasoning
            if ordered_calls:
                assistant_msg["tool_calls"] = ordered_calls
            history.append(assistant_msg)

            # 无工具调用 → 本轮推理完成
            if not ordered_calls:
                self.session_store.upsert_session(
                    session_id=session_id,
                    username=username,
                    title=title,
                    page_context=page_context,
                    messages=history,
                    pending_approval=None,
                )
                yield {
                    "type": "done",
                    "session_id": session_id,
                    "steps": step,
                    "usage": usage_summary,
                    "mutated": any_mutated,
                }
                return

            # 拆解本轮工具调用：区分自动放行（只读）与需要人工审批（写/控机/高危删除）
            auto_calls: list[tuple[dict[str, Any], dict[str, Any]]] = []
            gated_calls: list[dict[str, Any]] = []
            for tc in ordered_calls:
                tname = str(tc["function"]["name"]).strip()
                raw_arg_str = str(tc["function"]["arguments"] or "{}").strip() or "{}"
                try:
                    parsed_args = json.loads(raw_arg_str)
                    if not isinstance(parsed_args, dict):
                        parsed_args = {}
                except json.JSONDecodeError:
                    parsed_args = {}
                meta = self._tool_meta(tname)
                if self._requires_approval(tname, cfg["approval_policy"]):
                    gated_calls.append(
                        {
                            "call_id": tc["id"],
                            "name": tname,
                            "title": meta["title"],
                            "module": meta["module"],
                            "risk_level": meta["risk_level"],
                            "requires_confirm": meta["requires_confirm"],
                            "arguments": parsed_args,
                        }
                    )
                else:
                    auto_calls.append((tc, parsed_args))

            # 先执行所有只读工具
            for tc, parsed_args in auto_calls:
                tname = str(tc["function"]["name"]).strip()
                meta = self._tool_meta(tname)
                yield {
                    "type": "tool_start",
                    "call_id": tc["id"],
                    "name": tname,
                    "title": meta["title"],
                    "module": meta["module"],
                    "risk_level": meta["risk_level"],
                    "arguments": parsed_args,
                }
                res = self._execute_tool(tname, parsed_args, current_user, auto_confirm=False)
                if res["mutated"]:
                    any_mutated = True
                history.append(
                    {
                        "role": "tool",
                        "tool_call_id": tc["id"],
                        "name": tname,
                        "content": _truncate_tool_json(res["data"]),
                    }
                )
                yield {"type": "tool_result", "call_id": tc["id"], **res}

            # 若存在需人工审批的工具，持久化待审批状态并立即暂停交由前端审批卡确认
            if gated_calls:
                approval_id = f"apr_{secrets.token_hex(6)}"
                pending_obj = {
                    "approval_id": approval_id,
                    "model": cfg["model"],
                    "created_at": _now_iso(),
                    "calls": gated_calls,
                }
                self.session_store.upsert_session(
                    session_id=session_id,
                    username=username,
                    title=title,
                    page_context=page_context,
                    messages=history,
                    pending_approval=pending_obj,
                )
                yield {
                    "type": "approval_required",
                    "session_id": session_id,
                    "approval_id": approval_id,
                    "calls": gated_calls,
                }
                return

            # 持久化中间进展，继续下一步 ReAct 循环
            self.session_store.upsert_session(
                session_id=session_id,
                username=username,
                title=title,
                page_context=page_context,
                messages=history,
                pending_approval=None,
            )

        # 达到最大步数预算，温和收敛提示
        budget_msg = f"\n\n（已达到单轮最大工具调用步数上限 {MAX_HARNESS_STEPS} 步，请根据以上已采集信息继续指令。）"
        history.append({"role": "assistant", "content": budget_msg})
        self.session_store.upsert_session(
            session_id=session_id,
            username=username,
            title=title,
            page_context=page_context,
            messages=history,
            pending_approval=None,
        )
        yield {"type": "text_delta", "delta": budget_msg}
        yield {"type": "done", "session_id": session_id, "steps": MAX_HARNESS_STEPS, "mutated": any_mutated}


def _sanitize_messages_for_llm(history: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """将持久化消息列表转换为符合 DeepSeek/OpenAI API 要求的消息格式，同时避免截断后出现孤立 tool 消息。"""
    trimmed = history[-MAX_HISTORY_MESSAGES:]
    # 丢弃开头孤立的 role="tool" 消息，防止 API 400 校验报错
    while trimmed and trimmed[0].get("role") == "tool":
        trimmed = trimmed[1:]
    cleaned: list[dict[str, Any]] = []
    for msg in trimmed:
        role = msg.get("role")
        if role == "user":
            cleaned.append({"role": "user", "content": str(msg.get("content") or "")})
        elif role == "assistant":
            item: dict[str, Any] = {"role": "assistant", "content": str(msg.get("content") or "")}
            if msg.get("reasoning_content"):
                item["reasoning_content"] = str(msg["reasoning_content"])
            if isinstance(msg.get("tool_calls"), list) and msg["tool_calls"]:
                item["tool_calls"] = msg["tool_calls"]
            cleaned.append(item)
        elif role == "tool":
            cleaned.append(
                {
                    "role": "tool",
                    "tool_call_id": str(msg.get("tool_call_id") or ""),
                    "content": str(msg.get("content") or "{}"),
                }
            )
    return cleaned


def _truncate_tool_json(data: Any) -> str:
    text = json.dumps(data, ensure_ascii=False)
    if len(text) <= MAX_TOOL_RESULT_CHARS:
        return text
    return text[:MAX_TOOL_RESULT_CHARS] + f"\n...（输出过长已截断，原始长度 {len(text)} 字符）"


def _summarize_tool_output(tool_name: str, data: dict[str, Any]) -> str:
    if not data.get("ok", True) and data.get("error"):
        return f"错误：{data['error']}"
    if tool_name == "powerplan_scheme_list":
        return f"共 {data.get('count', 0)} 个方案"
    if tool_name == "powerplan_opt_precheck":
        errs = data.get("errors") or []
        warns = data.get("warnings") or []
        return "预检通过" if not errs else f"发现 {len(errs)} 项阻断错误、{len(warns)} 项告警"
    if tool_name == "powerplan_system_status":
        ts = data.get("tasks_summary") or {}
        return f"运行中 {ts.get('running', 0)} / 排队 {ts.get('queued', 0)}"
    if tool_name == "powerplan_tasks_list":
        return f"共 {data.get('count', 0)} 项任务"
    if tool_name == "powerplan_sensitivity_generate":
        return str(data.get("message") or f"已生成 {len(data.get('items') or [])} 个情景")
    if data.get("message"):
        return str(data["message"])[:90]
    if data.get("status") and isinstance(data["status"], str):
        return f"状态：{data['status']}"
    return "执行成功"


def _extract_action_links(tool_name: str, args: dict[str, Any], data: dict[str, Any]) -> list[dict[str, str]]:
    """根据工具执行结果提取前端可一键跳转的业务页面链接。"""
    if not data.get("ok", True):
        return []
    links: list[dict[str, str]] = []
    scheme = str(data.get("scheme") or args.get("scheme") or args.get("name") or "").strip()
    q_scheme = quote(scheme, safe="") if scheme else ""
    if tool_name in {"powerplan_scheme_create_or_copy", "powerplan_scheme_update_parameters", "powerplan_weather_fetch_history", "powerplan_curve_generate_load"} and scheme:
        links.append({"label": f"查看方案参数 ({scheme})", "href": f"planning.html?scheme={q_scheme}"})
    elif tool_name == "powerplan_weather_apply_extreme_scenario" and scheme:
        links.append({"label": f"打开工况方案 ({scheme})", "href": f"planning.html?scheme={q_scheme}"})
        if data.get("queued"):
            links.append({"label": "查看任务队列", "href": "tasks.html"})
    elif tool_name == "powerplan_opt_control" and scheme:
        links.append({"label": f"前往规划求解 ({scheme})", "href": f"optimize.html?scheme={q_scheme}"})
    elif tool_name == "powerplan_eval_control" and scheme:
        links.append({"label": f"前往方案评估 ({scheme})", "href": f"evaluation.html?scheme={q_scheme}"})
    elif tool_name == "powerplan_reliability_control" and scheme:
        links.append({"label": f"前往供电可靠性 ({scheme})", "href": f"reliability.html?scheme={q_scheme}"})
    elif tool_name == "powerplan_freq_control" and scheme:
        links.append({"label": f"前往频率计算 ({scheme})", "href": f"frequency.html?scheme={q_scheme}"})
    elif tool_name == "powerplan_sensitivity_generate":
        links.append({"label": "前往批量扫参", "href": "sensitivity.html"})
        links.append({"label": "查看任务队列", "href": "tasks.html"})
    elif tool_name == "powerplan_report_insights" and scheme:
        links.append({"label": f"打开综合简报 ({scheme})", "href": f"report.html?scheme={q_scheme}"})
    return links


# =========================================================================
# 进程内单例工厂（供 server.py 使用）
# =========================================================================

_EMBEDDED_HARNESS_LOCK = threading.Lock()
_EMBEDDED_HARNESS: PowerPlanAiHarness | None = None


def get_embedded_ai_harness(server_module: Any) -> PowerPlanAiHarness:
    global _EMBEDDED_HARNESS
    if _EMBEDDED_HARNESS is not None:
        return _EMBEDDED_HARNESS
    with _EMBEDDED_HARNESS_LOCK:
        if _EMBEDDED_HARNESS is None:
            _EMBEDDED_HARNESS = PowerPlanAiHarness(lambda: mcp_service.get_embedded_mcp_server(server_module))
        return _EMBEDDED_HARNESS
