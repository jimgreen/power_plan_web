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
MAX_CONCURRENT_GLOBAL = max(64, int(os.environ.get("POWER_PLAN_AI_MAX_CONCURRENT") or 200))
MAX_CONCURRENT_PER_USER = max(2, int(os.environ.get("POWER_PLAN_AI_MAX_PER_USER") or 4))
MAX_COMMAND_LIST_LIMIT = 200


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
    """持久化每个用户的 AI 对话会话、指令历史、工具轨迹与待审批队列（多用户隔离 + SQLite WAL 并发安全）。"""

    def __init__(self, db_path: Path | None = None) -> None:
        self.db_path = Path(db_path or os.environ.get("POWER_PLAN_AI_SESSION_DB") or DEFAULT_SESSION_DB_PATH)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._write_lock = threading.Lock()
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 30000")
        conn.execute("PRAGMA foreign_keys = ON")
        return conn

    def _run_write(self, fn: Callable[[sqlite3.Connection], Any]) -> Any:
        """带短锁与 SQLite busy 退避重试的写事务执行器，支撑 50+ 并发用户稳定落盘。"""
        last_err: Exception | None = None
        for attempt in range(6):
            try:
                with self._write_lock:
                    with closing(self._connect()) as conn:
                        result = fn(conn)
                        conn.commit()
                        return result
            except sqlite3.OperationalError as exc:
                msg = str(exc).lower()
                if ("locked" in msg or "busy" in msg) and attempt < 5:
                    last_err = exc
                    time.sleep(0.02 * (attempt + 1))
                    continue
                raise
        if last_err is not None:
            raise last_err
        return None

    def _init_db(self) -> None:
        with self._write_lock:
            with closing(self._connect()) as conn:
                try:
                    conn.execute("PRAGMA journal_mode = WAL")
                    conn.execute("PRAGMA synchronous = NORMAL")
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
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS ai_commands (
                        id TEXT PRIMARY KEY,
                        session_id TEXT NOT NULL DEFAULT '',
                        username TEXT NOT NULL,
                        prompt TEXT NOT NULL DEFAULT '',
                        steers_json TEXT NOT NULL DEFAULT '[]',
                        status TEXT NOT NULL DEFAULT 'done',
                        model TEXT NOT NULL DEFAULT '',
                        scheme TEXT NOT NULL DEFAULT '',
                        page TEXT NOT NULL DEFAULT '',
                        reply TEXT NOT NULL DEFAULT '',
                        reasoning TEXT NOT NULL DEFAULT '',
                        tools_json TEXT NOT NULL DEFAULT '[]',
                        links_json TEXT NOT NULL DEFAULT '[]',
                        duration_ms INTEGER NOT NULL DEFAULT 0,
                        error_message TEXT NOT NULL DEFAULT '',
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    )
                    """
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_ai_commands_user_updated ON ai_commands(username, updated_at DESC)"
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_ai_commands_user_session ON ai_commands(username, session_id)"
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
        def _op(conn: sqlite3.Connection) -> str:
            existing = conn.execute("SELECT username, created_at FROM ai_sessions WHERE id = ?", (session_id,)).fetchone()
            if existing and str(existing["username"]) != clean_user:
                raise PermissionError("会话归属冲突，无权覆盖其他用户的会话")
            c_at = existing["created_at"] if existing else now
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
                WHERE ai_sessions.username = excluded.username
                """,
                (
                    session_id,
                    clean_user,
                    title[:80] or "新对话",
                    json.dumps(page_context or {}, ensure_ascii=False),
                    json.dumps(trimmed, ensure_ascii=False),
                    pending_str,
                    c_at,
                    now,
                ),
            )
            return c_at

        created_at = self._run_write(_op)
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
        return bool(
            self._run_write(
                lambda conn: conn.execute(
                    "DELETE FROM ai_sessions WHERE id = ? AND username = ?",
                    (session_id, clean_user),
                ).rowcount
                > 0
            )
        )

    @staticmethod
    def _row_to_command(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "session_id": row["session_id"],
            "username": row["username"],
            "prompt": row["prompt"],
            "steers": _safe_json_loads(row["steers_json"], []),
            "status": row["status"],
            "model": row["model"],
            "scheme": row["scheme"],
            "page": row["page"],
            "reply": row["reply"],
            "reasoning": row["reasoning"],
            "tools": _safe_json_loads(row["tools_json"], []),
            "links": _safe_json_loads(row["links_json"], []),
            "duration_ms": int(row["duration_ms"] or 0),
            "error_message": row["error_message"] or "",
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def list_commands(self, username: str, limit: int = MAX_COMMAND_LIST_LIMIT) -> list[dict[str, Any]]:
        clean_user = str(username or "local").strip() or "local"
        safe_limit = max(1, min(500, int(limit)))
        with closing(self._connect()) as conn:
            rows = conn.execute(
                """
                SELECT id, session_id, username, prompt, steers_json, status, model, scheme, page,
                       reply, reasoning, tools_json, links_json, duration_ms, error_message, created_at, updated_at
                FROM ai_commands
                WHERE username = ?
                ORDER BY created_at DESC, updated_at DESC
                LIMIT ?
                """,
                (clean_user, safe_limit),
            ).fetchall()
        return [self._row_to_command(r) for r in rows]

    def get_command(self, command_id: str, username: str) -> dict[str, Any] | None:
        clean_user = str(username or "local").strip() or "local"
        with closing(self._connect()) as conn:
            row = conn.execute(
                """
                SELECT id, session_id, username, prompt, steers_json, status, model, scheme, page,
                       reply, reasoning, tools_json, links_json, duration_ms, error_message, created_at, updated_at
                FROM ai_commands
                WHERE id = ? AND username = ?
                """,
                (command_id, clean_user),
            ).fetchone()
        return self._row_to_command(row) if row else None

    def upsert_command(
        self,
        *,
        command_id: str,
        session_id: str,
        username: str,
        prompt: str,
        steers: list[dict[str, Any]] | None = None,
        status: str = "working",
        model: str = "",
        scheme: str = "",
        page: str = "",
        reply: str = "",
        reasoning: str = "",
        tools: list[dict[str, Any]] | None = None,
        links: list[dict[str, Any]] | None = None,
        duration_ms: int = 0,
        error_message: str = "",
    ) -> dict[str, Any]:
        clean_user = str(username or "local").strip() or "local"
        now = _now_iso()
        steers_list = list(steers or [])
        tools_list = list(tools or [])
        links_list = list(links or [])
        def _op(conn: sqlite3.Connection) -> str:
            existing = conn.execute("SELECT username, created_at FROM ai_commands WHERE id = ?", (command_id,)).fetchone()
            if existing and str(existing["username"]) != clean_user:
                raise PermissionError("指令归属冲突，无权覆盖其他用户的指令")
            c_at = existing["created_at"] if existing else now
            conn.execute(
                """
                INSERT INTO ai_commands (
                    id, session_id, username, prompt, steers_json, status, model, scheme, page,
                    reply, reasoning, tools_json, links_json, duration_ms, error_message, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    session_id = excluded.session_id,
                    prompt = excluded.prompt,
                    steers_json = excluded.steers_json,
                    status = excluded.status,
                    model = excluded.model,
                    scheme = excluded.scheme,
                    page = excluded.page,
                    reply = excluded.reply,
                    reasoning = excluded.reasoning,
                    tools_json = excluded.tools_json,
                    links_json = excluded.links_json,
                    duration_ms = excluded.duration_ms,
                    error_message = excluded.error_message,
                    updated_at = excluded.updated_at
                WHERE ai_commands.username = excluded.username
                """,
                (
                    command_id,
                    str(session_id or ""),
                    clean_user,
                    str(prompt or ""),
                    json.dumps(steers_list, ensure_ascii=False),
                    str(status or "done"),
                    str(model or ""),
                    str(scheme or ""),
                    str(page or ""),
                    str(reply or ""),
                    str(reasoning or ""),
                    json.dumps(tools_list, ensure_ascii=False),
                    json.dumps(links_list, ensure_ascii=False),
                    max(0, int(duration_ms or 0)),
                    str(error_message or ""),
                    c_at,
                    now,
                ),
            )
            return c_at

        created_at = self._run_write(_op)
        return {
            "id": command_id,
            "session_id": str(session_id or ""),
            "username": clean_user,
            "prompt": str(prompt or ""),
            "steers": steers_list,
            "status": str(status or "done"),
            "model": str(model or ""),
            "scheme": str(scheme or ""),
            "page": str(page or ""),
            "reply": str(reply or ""),
            "reasoning": str(reasoning or ""),
            "tools": tools_list,
            "links": links_list,
            "duration_ms": max(0, int(duration_ms or 0)),
            "error_message": str(error_message or ""),
            "created_at": created_at,
            "updated_at": now,
        }

    def append_command_steer(self, command_id: str, username: str, steer: dict[str, Any]) -> list[dict[str, Any]]:
        """原子向指定用户的历史指令追加一条插入子指令（Steer）。"""
        clean_user = str(username or "local").strip() or "local"
        now = _now_iso()

        def _op(conn: sqlite3.Connection) -> list[dict[str, Any]]:
            row = conn.execute(
                "SELECT steers_json FROM ai_commands WHERE id = ? AND username = ?",
                (command_id, clean_user),
            ).fetchone()
            if not row:
                return []
            steers = _safe_json_loads(row["steers_json"], [])
            if not isinstance(steers, list):
                steers = []
            steer_id = str(steer.get("id") or "")
            replaced = False
            for idx, item in enumerate(steers):
                if isinstance(item, dict) and steer_id and str(item.get("id") or "") == steer_id:
                    steers[idx] = dict(steer)
                    replaced = True
                    break
            if not replaced:
                steers.append(dict(steer))
            conn.execute(
                "UPDATE ai_commands SET steers_json = ?, updated_at = ? WHERE id = ? AND username = ?",
                (json.dumps(steers, ensure_ascii=False), now, command_id, clean_user),
            )
            return steers

        return list(self._run_write(_op) or [])

    def delete_command(self, command_id: str, username: str) -> bool:
        clean_user = str(username or "local").strip() or "local"
        return bool(
            self._run_write(
                lambda conn: conn.execute(
                    "DELETE FROM ai_commands WHERE id = ? AND username = ?",
                    (command_id, clean_user),
                ).rowcount
                > 0
            )
        )

    def delete_commands_batch(
        self,
        command_ids: list[str],
        username: str,
        *,
        exclude_ids: set[str] | None = None,
    ) -> dict[str, int]:
        clean_user = str(username or "local").strip() or "local"
        excluded = set(exclude_ids or set())
        target_ids = [str(cid).strip() for cid in (command_ids or []) if str(cid).strip()]
        skipped = sum(1 for cid in target_ids if cid in excluded)
        deletable = [cid for cid in target_ids if cid not in excluded]
        if not deletable:
            return {"deleted": 0, "skipped_running": skipped}

        def _op(conn: sqlite3.Connection) -> int:
            deleted = 0
            for i in range(0, len(deletable), 100):
                chunk = deletable[i : i + 100]
                placeholders = ",".join("?" for _ in chunk)
                cur = conn.execute(
                    f"DELETE FROM ai_commands WHERE username = ? AND id IN ({placeholders})",
                    (clean_user, *chunk),
                )
                deleted += int(cur.rowcount or 0)
            return deleted

        return {"deleted": int(self._run_write(_op) or 0), "skipped_running": skipped}

    def clear_commands(self, username: str, *, exclude_ids: set[str] | None = None) -> dict[str, int]:
        clean_user = str(username or "local").strip() or "local"
        excluded = [str(cid).strip() for cid in (exclude_ids or set()) if str(cid).strip()]

        def _op(conn: sqlite3.Connection) -> int:
            if excluded:
                placeholders = ",".join("?" for _ in excluded)
                cur = conn.execute(
                    f"DELETE FROM ai_commands WHERE username = ? AND id NOT IN ({placeholders})",
                    (clean_user, *excluded),
                )
            else:
                cur = conn.execute("DELETE FROM ai_commands WHERE username = ?", (clean_user,))
            return int(cur.rowcount or 0)

        return {"deleted": int(self._run_write(_op) or 0), "skipped_running": len(excluded)}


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
    """结合 DeepSeek 推理/函数调用能力与 MCP 31 工具安全护栏的工程智能体执行框架（支持 10+ 用户独立并发运行）。"""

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
        # 多用户并发运行态表：仅在注册/查询/注销时极短持锁，绝不跨网络流或工具调用持锁
        self._runs_lock = threading.Lock()
        self._active_runs: dict[str, dict[str, Any]] = {}

    def _register_active_run(self, *, command_id: str, session_id: str, username: str) -> tuple[bool, str]:
        clean_user = str(username or "local").strip() or "local"
        with self._runs_lock:
            total_active = len(self._active_runs)
            if total_active >= MAX_CONCURRENT_GLOBAL:
                return False, f"当前全站 AI 并发会话已达上限（{MAX_CONCURRENT_GLOBAL}），请稍后重试"
            user_active = sum(1 for item in self._active_runs.values() if item["username"] == clean_user)
            if user_active >= MAX_CONCURRENT_PER_USER:
                return False, f"当前账号同时运行的 AI 任务已达上限（{MAX_CONCURRENT_PER_USER}），请等待前序任务完成或使用排队功能"
            self._active_runs[command_id] = {
                "command_id": command_id,
                "session_id": session_id,
                "username": clean_user,
                "steers": [],
                "lock": threading.Lock(),
                "started_at": time.monotonic(),
            }
            return True, ""

    def _unregister_active_run(self, command_id: str) -> None:
        if not command_id:
            return
        with self._runs_lock:
            self._active_runs.pop(command_id, None)

    def is_command_running(self, command_id: str, username: str | None = None) -> bool:
        with self._runs_lock:
            run = self._active_runs.get(command_id)
            if not run:
                return False
            if username is not None and run["username"] != (str(username).strip() or "local"):
                return False
            return True

    def running_command_ids_for_user(self, username: str) -> set[str]:
        clean_user = str(username or "local").strip() or "local"
        with self._runs_lock:
            return {cid for cid, run in self._active_runs.items() if run["username"] == clean_user}

    def get_concurrency_status(self, username: str) -> dict[str, Any]:
        clean_user = str(username or "local").strip() or "local"
        with self._runs_lock:
            active_global = len(self._active_runs)
            user_ids = [cid for cid, run in self._active_runs.items() if run["username"] == clean_user]
        return {
            "active_global": active_global,
            "active_user": len(user_ids),
            "max_global": MAX_CONCURRENT_GLOBAL,
            "max_per_user": MAX_CONCURRENT_PER_USER,
            "active_command_ids": user_ids,
        }

    def inject_steer(self, *, command_id: str, text: str, username: str) -> dict[str, Any]:
        """向当前用户正在执行的指令实时注入补充/修正子指令（严格校验用户归属，绝不跨用户冲突）。"""
        clean_user = str(username or "local").strip() or "local"
        clean_id = str(command_id or "").strip()
        clean_text = str(text or "").strip()
        if not clean_id:
            raise ValueError("缺少目标指令 ID")
        if not clean_text:
            raise ValueError("插入指令内容不能为空")
        with self._runs_lock:
            run = self._active_runs.get(clean_id)
            if not run:
                return {
                    "ok": True,
                    "injected": False,
                    "command_id": clean_id,
                    "message": "原任务已结束，将作为新指令发出",
                }
            if run["username"] != clean_user:
                raise PermissionError("无权向其他用户的运行中任务插入指令")
            run_lock = run["lock"]
        steer_item = {
            "id": f"st_{secrets.token_hex(5)}",
            "text": clean_text,
            "ts": _now_iso(),
            "status": "queued",
        }
        with run_lock:
            run["steers"].append(steer_item)
        self.session_store.append_command_steer(clean_id, clean_user, steer_item)
        return {
            "ok": True,
            "injected": True,
            "command_id": clean_id,
            "steer": steer_item,
        }

    def _pop_pending_steers(self, command_id: str) -> list[dict[str, Any]]:
        with self._runs_lock:
            run = self._active_runs.get(command_id)
            if not run:
                return []
            run_lock = run["lock"]
        with run_lock:
            if not run["steers"]:
                return []
            items = list(run["steers"])
            run["steers"].clear()
            return items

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
        page_context: dict[str, Any] | None = None,
        prompt_label: str = "",
    ) -> dict[str, Any]:
        """无 API Key 离线快捷诊断直通：仅允许执行 read_only 安全工具，并同步落盘为独立历史指令。"""
        meta = self._tool_meta(tool_name)
        if meta["risk_level"] != "read_only":
            raise ValueError("快捷直通仅支持只读工具，写操作与控机指令请通过 AI 对话审批执行")
        result = self._execute_tool(tool_name, arguments, current_user, auto_confirm=False)
        username = str((current_user or {}).get("username") or "local").strip() or "local"
        ctx = dict(page_context or {})
        scheme = str(ctx.get("scheme") or arguments.get("scheme") or "").strip()
        page = str(ctx.get("page") or "").strip()
        cmd_id = f"cmd_{secrets.token_hex(8)}"
        prompt_text = str(prompt_label or "").strip() or f"[快捷诊断] {meta['title']}"
        md_reply = _format_quick_tool_markdown(result, scheme=scheme)
        tool_record = _compact_tool_record(result, call_id=f"quick_{secrets.token_hex(4)}", arguments=arguments)
        cmd_record = self.session_store.upsert_command(
            command_id=cmd_id,
            session_id="",
            username=username,
            prompt=prompt_text,
            steers=[],
            status="done" if result.get("ok") else "error",
            model="local-quick",
            scheme=scheme,
            page=page,
            reply=md_reply,
            reasoning="",
            tools=[tool_record],
            links=list(result.get("links") or []),
            duration_ms=int(result.get("duration_ms") or 0),
            error_message="" if result.get("ok") else str(result.get("summary") or "执行失败"),
        )
        return {**result, "command": cmd_record}

    def stream_chat(
        self,
        *,
        message: str,
        session_id: str = "",
        page_context: dict[str, Any] | None = None,
        model_override: str = "",
        current_user: dict | None = None,
    ) -> Iterator[dict[str, Any]]:
        """执行一轮用户消息的 DeepSeek + Harness 流式编排（按用户隔离并支持实时 Steer 注入）。"""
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
        if session_id and existing is None:
            # 防止前端携带其他用户的 session_id 或已删除 ID，分配新的安全会话 ID
            sid = f"ai_{secrets.token_hex(8)}"
        history: list[dict[str, Any]] = list(existing["messages"]) if existing else []
        title = existing["title"] if existing else user_text[:28]
        model = str(model_override or cfg["model"] or DEFAULT_DEEPSEEK_MODEL).strip()
        command_id = f"cmd_{secrets.token_hex(8)}"

        ok_slot, slot_err = self._register_active_run(command_id=command_id, session_id=sid, username=username)
        if not ok_slot:
            yield {"type": "error", "code": "concurrency_limit", "message": slot_err}
            return

        started_at = time.monotonic()
        cmd_state: dict[str, Any] = {
            "command_id": command_id,
            "session_id": sid,
            "username": username,
            "prompt": user_text,
            "steers": [],
            "model": model,
            "scheme": str(ctx.get("scheme") or ""),
            "page": str(ctx.get("page") or ""),
            "reply_parts": [],
            "reasoning_parts": [],
            "tools": [],
            "links": [],
            "started_at": started_at,
            "finalized": False,
        }

        try:
            history.append({"role": "user", "content": user_text})
            self.session_store.upsert_session(
                session_id=sid,
                username=username,
                title=title,
                page_context=ctx,
                messages=history,
                pending_approval=None,
            )
            initial_cmd = self._persist_command_state(cmd_state, status="working")
            yield {"type": "session", "session_id": sid, "title": title, "command_id": command_id}
            yield {"type": "command_created", "command": initial_cmd}

            yield from self._run_harness_loop(
                session_id=sid,
                username=username,
                title=title,
                page_context=ctx,
                history=history,
                cfg={**cfg, "model": model},
                current_user=current_user,
                cmd_state=cmd_state,
            )
        except GeneratorExit:
            if not cmd_state["finalized"]:
                cmd_state["finalized"] = True
                self._persist_command_state(cmd_state, status="cancelled", error_message="已由用户中止")
            raise
        finally:
            self._unregister_active_run(command_id)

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
        command_id = str(pending.get("command_id") or "").strip() or f"cmd_{secrets.token_hex(8)}"
        existing_cmd = self.session_store.get_command(command_id, username)

        cmd_state: dict[str, Any] = {
            "command_id": command_id,
            "session_id": session_id,
            "username": username,
            "prompt": existing_cmd["prompt"] if existing_cmd else title,
            "steers": list(existing_cmd["steers"]) if existing_cmd else [],
            "model": model,
            "scheme": str(ctx.get("scheme") or (existing_cmd["scheme"] if existing_cmd else "")),
            "page": str(ctx.get("page") or (existing_cmd["page"] if existing_cmd else "")),
            "reply_parts": [existing_cmd["reply"]] if (existing_cmd and existing_cmd.get("reply")) else [],
            "reasoning_parts": [existing_cmd["reasoning"]] if (existing_cmd and existing_cmd.get("reasoning")) else [],
            "tools": list(existing_cmd["tools"]) if existing_cmd else [],
            "links": list(existing_cmd["links"]) if existing_cmd else [],
            "started_at": time.monotonic(),
            "base_duration_ms": int(existing_cmd["duration_ms"]) if existing_cmd else 0,
            "finalized": False,
        }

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
                tool_ev = {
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
                cmd_state["tools"].append(_compact_tool_record(tool_ev, call_id=cid, arguments=item.get("arguments") or {}))
                yield {"type": "tool_result", **tool_ev}
            cancel_msg = "已取消执行上述待审批操作，未对系统方案或后台任务做任何改动。"
            if cmd_state["reply_parts"]:
                cmd_state["reply_parts"].append("\n\n" + cancel_msg)
            else:
                cmd_state["reply_parts"].append(cancel_msg)
            history.append({"role": "assistant", "content": cancel_msg})
            self.session_store.upsert_session(
                session_id=session_id,
                username=username,
                title=title,
                page_context=ctx,
                messages=history,
                pending_approval=None,
            )
            final_cmd = self._persist_command_state(cmd_state, status="cancelled", error_message="审批已拒绝")
            yield {"type": "text_delta", "delta": cancel_msg}
            yield {"type": "done", "session_id": session_id, "command_id": command_id, "command": final_cmd, "steps": 0, "mutated": False}
            return

        ok_slot, slot_err = self._register_active_run(command_id=command_id, session_id=session_id, username=username)
        if not ok_slot:
            yield {"type": "error", "code": "concurrency_limit", "message": slot_err}
            return

        try:
            self._persist_command_state(cmd_state, status="working")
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
                cmd_state["tools"].append(_compact_tool_record(res, call_id=cid, arguments=targs))
                _merge_unique_links(cmd_state["links"], res.get("links") or [])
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
                cmd_state=cmd_state,
            )
        except GeneratorExit:
            if not cmd_state["finalized"]:
                cmd_state["finalized"] = True
                self._persist_command_state(cmd_state, status="cancelled", error_message="已由用户中止")
            raise
        finally:
            self._unregister_active_run(command_id)

    def _persist_command_state(
        self,
        cmd_state: dict[str, Any],
        *,
        status: str,
        error_message: str = "",
    ) -> dict[str, Any]:
        elapsed = int((time.monotonic() - float(cmd_state.get("started_at") or time.monotonic())) * 1000)
        total_ms = int(cmd_state.get("base_duration_ms") or 0) + max(0, elapsed)
        steers = list(cmd_state.get("steers") or [])
        if status in {"done", "error", "cancelled"}:
            for s in steers:
                if isinstance(s, dict) and s.get("status") in {"queued", "injected"}:
                    s["status"] = "done" if status == "done" else status
        return self.session_store.upsert_command(
            command_id=cmd_state["command_id"],
            session_id=cmd_state["session_id"],
            username=cmd_state["username"],
            prompt=cmd_state["prompt"],
            steers=steers,
            status=status,
            model=cmd_state["model"],
            scheme=cmd_state["scheme"],
            page=cmd_state["page"],
            reply="".join(cmd_state["reply_parts"]),
            reasoning="".join(cmd_state["reasoning_parts"]),
            tools=cmd_state["tools"],
            links=cmd_state["links"],
            duration_ms=total_ms,
            error_message=error_message,
        )

    def _consume_steers_into_history(
        self,
        cmd_state: dict[str, Any],
        history: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """消费当前运行指令队列中待处理的插入指令（Steer），追加到上下文并同步状态。"""
        command_id = str(cmd_state.get("command_id") or "")
        pending = self._pop_pending_steers(command_id)
        if not pending:
            return []
        applied: list[dict[str, Any]] = []
        existing_ids = {str(s.get("id") or "") for s in cmd_state["steers"] if isinstance(s, dict)}
        for item in pending:
            steer_obj = {**item, "status": "injected"}
            history.append({"role": "user", "content": f"[中途插入的补充/修正指令]\n{steer_obj['text']}"})
            if steer_obj["id"] in existing_ids:
                for idx, old in enumerate(cmd_state["steers"]):
                    if isinstance(old, dict) and str(old.get("id") or "") == steer_obj["id"]:
                        cmd_state["steers"][idx] = steer_obj
                        break
            else:
                cmd_state["steers"].append(steer_obj)
                existing_ids.add(steer_obj["id"])
            applied.append(steer_obj)
        self._persist_command_state(cmd_state, status="working")
        return applied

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
        cmd_state: dict[str, Any] | None = None,
    ) -> Iterator[dict[str, Any]]:
        tools = self.openai_tools_schema()
        system_prompt = self._build_system_prompt(page_context, current_user)
        any_mutated = initial_mutated
        usage_summary: dict[str, Any] = {}
        command_id = cmd_state["command_id"] if cmd_state else ""

        for step in range(1, MAX_HARNESS_STEPS + 1):
            if cmd_state:
                for st in self._consume_steers_into_history(cmd_state, history):
                    yield {"type": "steer_applied", "command_id": command_id, "steer": st}

            yield {"type": "step", "step": step, "max_steps": MAX_HARNESS_STEPS, "command_id": command_id}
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
                        if cmd_state:
                            cmd_state["reasoning_parts"].append(r_text)
                        yield {"type": "reasoning_delta", "delta": r_text}

                    c_piece = delta.get("content")
                    if c_piece:
                        c_text = str(c_piece)
                        content_parts.append(c_text)
                        if cmd_state:
                            cmd_state["reply_parts"].append(c_text)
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
                err_cmd = None
                if cmd_state:
                    cmd_state["finalized"] = True
                    err_cmd = self._persist_command_state(cmd_state, status="error", error_message=str(exc))
                yield {"type": "error", "code": "llm_error", "message": str(exc), "command_id": command_id, "command": err_cmd}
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

            # 无工具调用 → 检查是否有用户在流式生成期间新插入的补充指令；若有则继续下一轮响应
            if not ordered_calls:
                if cmd_state and step < MAX_HARNESS_STEPS:
                    late_steers = self._consume_steers_into_history(cmd_state, history)
                    if late_steers:
                        for st in late_steers:
                            yield {"type": "steer_applied", "command_id": command_id, "steer": st}
                        if full_content and cmd_state["reply_parts"]:
                            cmd_state["reply_parts"].append("\n\n---\n\n")
                            yield {"type": "text_delta", "delta": "\n\n---\n\n"}
                        continue

                self.session_store.upsert_session(
                    session_id=session_id,
                    username=username,
                    title=title,
                    page_context=page_context,
                    messages=history,
                    pending_approval=None,
                )
                final_cmd = None
                if cmd_state:
                    cmd_state["finalized"] = True
                    final_cmd = self._persist_command_state(cmd_state, status="done")
                yield {
                    "type": "done",
                    "session_id": session_id,
                    "command_id": command_id,
                    "command": final_cmd,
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
                if cmd_state:
                    cmd_state["tools"].append(_compact_tool_record(res, call_id=tc["id"], arguments=parsed_args))
                    _merge_unique_links(cmd_state["links"], res.get("links") or [])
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
                    "command_id": command_id,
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
                waiting_cmd = None
                if cmd_state:
                    cmd_state["finalized"] = True
                    waiting_cmd = self._persist_command_state(cmd_state, status="waiting_approval")
                yield {
                    "type": "approval_required",
                    "session_id": session_id,
                    "command_id": command_id,
                    "command": waiting_cmd,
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
            if cmd_state:
                self._persist_command_state(cmd_state, status="working")

        # 达到最大步数预算，温和收敛提示
        budget_msg = f"\n\n（已达到单轮最大工具调用步数上限 {MAX_HARNESS_STEPS} 步，请根据以上已采集信息继续指令。）"
        history.append({"role": "assistant", "content": budget_msg})
        if cmd_state:
            cmd_state["reply_parts"].append(budget_msg)
        self.session_store.upsert_session(
            session_id=session_id,
            username=username,
            title=title,
            page_context=page_context,
            messages=history,
            pending_approval=None,
        )
        final_cmd = None
        if cmd_state:
            cmd_state["finalized"] = True
            final_cmd = self._persist_command_state(cmd_state, status="done")
        yield {"type": "text_delta", "delta": budget_msg}
        yield {"type": "done", "session_id": session_id, "command_id": command_id, "command": final_cmd, "steps": MAX_HARNESS_STEPS, "mutated": any_mutated}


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


def _compact_tool_record(res: dict[str, Any], *, call_id: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """将单次工具调用压缩为可持久化审计对象，避免大体积 JSON 撑爆历史列表。"""
    raw_data = res.get("data")
    try:
        serialized = json.dumps(raw_data, ensure_ascii=False)
    except Exception:
        serialized = str(raw_data)
    if len(serialized) > 6000:
        data_preview: Any = {"_truncated": True, "preview": serialized[:6000] + "\n...（已截断）"}
    else:
        data_preview = raw_data
    return {
        "call_id": str(call_id or ""),
        "name": str(res.get("name") or ""),
        "title": str(res.get("title") or res.get("name") or ""),
        "module": str(res.get("module") or ""),
        "risk_level": str(res.get("risk_level") or "read_only"),
        "ok": bool(res.get("ok", False)),
        "rejected": bool(res.get("rejected", False)),
        "duration_ms": int(res.get("duration_ms") or 0),
        "summary": str(res.get("summary") or ""),
        "arguments": dict(arguments or {}),
        "data": data_preview,
        "links": list(res.get("links") or []),
    }


def _merge_unique_links(target: list[dict[str, str]], new_links: list[dict[str, str]]) -> None:
    seen = {str(item.get("href") or "") for item in target if isinstance(item, dict)}
    for lk in new_links:
        if not isinstance(lk, dict):
            continue
        href = str(lk.get("href") or "").strip()
        if href and href not in seen:
            target.append({"label": str(lk.get("label") or href), "href": href})
            seen.add(href)


def _format_quick_tool_markdown(result: dict[str, Any], *, scheme: str = "") -> str:
    """将本地只读快捷诊断工具结果格式化为清晰的结构化 Markdown 报告。"""
    title = str(result.get("title") or result.get("name") or "只读诊断")
    summary = str(result.get("summary") or "")
    ok = bool(result.get("ok", False))
    duration = int(result.get("duration_ms") or 0)
    data = result.get("data") if isinstance(result.get("data"), dict) else {}
    lines: list[str] = [
        f"## {title}",
        "",
        f"- **执行状态**：{'成功' if ok else '失败'}（耗时 `{duration} ms`）",
    ]
    if scheme:
        lines.append(f"- **目标方案**：`{scheme}`")
    if summary:
        lines.append(f"- **诊断结论**：{summary}")
    lines.append("")

    # 按常见工具提炼核心表格
    tname = str(result.get("name") or "")
    if tname == "powerplan_scheme_list" and isinstance(data.get("schemes"), list):
        schemes = data["schemes"]
        if schemes:
            lines.extend(["| 方案名称 | 说明 / 状态 |", "| --- | --- |"])
            for item in schemes[:30]:
                if isinstance(item, dict):
                    nm = str(item.get("name") or item.get("scheme") or "")
                    desc = str(item.get("description") or item.get("status") or item.get("updated_at") or "—")
                    lines.append(f"| `{nm}` | {desc} |")
                else:
                    lines.append(f"| `{item}` | — |")
            lines.append("")
    elif tname == "powerplan_opt_precheck":
        errs = data.get("errors") or []
        warns = data.get("warnings") or []
        if errs:
            lines.append("### 阻断错误")
            for e in errs:
                lines.append(f"- {e}")
            lines.append("")
        if warns:
            lines.append("### 告警提示")
            for w in warns:
                lines.append(f"- {w}")
            lines.append("")
        if not errs and not warns:
            lines.append("未检出阻断错误或参数告警，可直接发起规划求解。")
            lines.append("")
    elif tname == "powerplan_tasks_list" and isinstance(data.get("tasks"), list):
        tasks = data["tasks"]
        if tasks:
            lines.extend(["| 任务类型 | 方案 | 状态 | 进度 |", "| --- | --- | --- | --- |"])
            for tk in tasks[:25]:
                if isinstance(tk, dict):
                    lines.append(
                        f"| {tk.get('type') or tk.get('kind') or '—'} | `{tk.get('scheme') or '—'}` | {tk.get('status') or '—'} | {tk.get('progress', '—')} |"
                    )
            lines.append("")
    elif tname == "powerplan_system_status":
        ts = data.get("tasks_summary") if isinstance(data.get("tasks_summary"), dict) else {}
        if ts:
            lines.extend(
                [
                    "| 指标 | 数值 |",
                    "| --- | --- |",
                    f"| 运行中任务 | {ts.get('running', 0)} |",
                    f"| 排队中任务 | {ts.get('queued', 0)} |",
                    f"| 已完成任务 | {ts.get('done', ts.get('completed', 0))} |",
                    "",
                ]
            )

    raw_json = json.dumps(data, ensure_ascii=False, indent=2)
    if len(raw_json) > 4000:
        raw_json = raw_json[:4000] + "\n...（已截断）"
    lines.extend(["### 原始结构化输出", "```json", raw_json, "```"])
    return "\n".join(lines)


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
