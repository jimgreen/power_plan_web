#!/usr/bin/env python3
"""Power Plan 独立 MCP 服务入口。

支持两种运行方式：
1. Streamable HTTP（推荐，默认）：暴露 POST /mcp 与 POST /api/mcp（同时支持 GET/DELETE/OPTIONS）。
   注：主 Web 服务 server.py（默认 8866 端口）已原生内置 /mcp 与 /api/mcp 端点；
   如需独立端口运行或通过代理模式连接远端 Web，可运行本脚本。
2. stdio：标准输入/输出 JSON-RPC 2.0 传输（兼容仅支持 stdio 的桌面 AI 客户端）。

示例：
    python mcp_server.py --transport streamable-http --host 127.0.0.1 --port 8867
    python mcp_server.py --transport stdio --mode auto --api-url http://127.0.0.1:8866
"""

from __future__ import annotations

import argparse
import hmac
import importlib.util
import json
import os
import socket
import subprocess
import sys
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

WEB_ROOT = Path(__file__).resolve().parent
if str(WEB_ROOT) not in sys.path:
    sys.path.insert(0, str(WEB_ROOT))

import config  # noqa: E402
import mcp_service  # noqa: E402

MCP_HTTP_PATHS = frozenset({"/mcp", "/api/mcp"})
MAX_MCP_BODY_BYTES = 16 * 1024 * 1024


def _default_web_api_url() -> str:
    """动态解析默认 Web API 地址：环境变量 POWER_PLAN_API_URL > config.HOST + config.PORTS['web']。"""
    env_url = os.environ.get("POWER_PLAN_API_URL", "").strip()
    if env_url:
        return env_url
    web_host = config.get_host()
    connect_host = "127.0.0.1" if web_host in {"0.0.0.0", "::", "localhost"} else web_host
    if ":" in connect_host and not connect_host.startswith("["):
        connect_host = f"[{connect_host}]"
    return f"http://{connect_host}:{config.get_port('web')}"


def _resolve_mcp_host(host: str | None = None) -> str:
    """解析 MCP 服务监听主机：显式参数 > POWER_PLAN_MCP_HOST > config.get_host()。"""
    if host is not None and str(host).strip():
        return config.get_host(host)
    env_mcp_host = os.environ.get("POWER_PLAN_MCP_HOST", "").strip()
    if env_mcp_host:
        return config.get_host(env_mcp_host)
    return config.get_host()


def build_mcp_server(
    *,
    mode: str = "auto",
    api_url: str | None = None,
    username: str = "",
    password: str = "",
    bearer_token: str = "",
    workspace: str | Path | None = None,
    runtime: str | None = None,
    scene: str | None = None,
) -> tuple[mcp_service.PowerPlanMcpServer, str]:
    """依据 mode 构建 MCP 服务实例并返回实际选用的后端模式（http / direct）。"""
    resolved_workspace, resolved_scene = config.apply_runtime_config(
        workspace=workspace,
        runtime=runtime,
        scene=scene,
    )
    effective_api_url = (api_url or "").strip() or _default_web_api_url()
    clean_mode = (mode or "auto").strip().lower()
    if clean_mode not in {"auto", "http", "direct"}:
        raise ValueError(f"不支持的运行模式: {mode}，可选 auto / http / direct")

    if clean_mode in {"auto", "http"}:
        http_adapter = mcp_service.HttpServerAdapter(
            effective_api_url,
            username=username,
            password=password,
            bearer_token=bearer_token,
        )
        if clean_mode == "http" or http_adapter.is_healthy(timeout=1.5):
            return mcp_service.PowerPlanMcpServer(http_adapter), "http"

    # 离线或显式指定 direct 模式时，进程内直连 server.py 业务引擎
    os.environ.setdefault("POWER_PLAN_DISABLE_VENV_BOOTSTRAP", "1")
    import server  # noqa: E402

    server.configure_runtime(workspace=resolved_workspace, runtime=runtime, scene=resolved_scene)
    return mcp_service.PowerPlanMcpServer(mcp_service.DirectServerAdapter(server)), "direct"


def run_stdio(mcp_srv: mcp_service.PowerPlanMcpServer) -> None:
    """运行标准 MCP stdio（每行一条 JSON-RPC 2.0 消息，绝不向 stdout 打印无关日志）。"""
    session_id = ""
    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except json.JSONDecodeError as exc:
            err = mcp_service._jsonrpc_error(None, -32700, f"Parse error: {exc}")
            sys.stdout.write(json.dumps(err, ensure_ascii=False) + "\n")
            sys.stdout.flush()
            continue

        resp_payload, session_id, _proto = mcp_srv.handle_jsonrpc_message(
            message,
            current_user=mcp_service.DEFAULT_LOCAL_ADMIN,
            session_id=session_id,
        )
        if resp_payload is not None:
            sys.stdout.write(json.dumps(resp_payload, ensure_ascii=False) + "\n")
            sys.stdout.flush()


def run_streamable_http(
    mcp_srv: mcp_service.PowerPlanMcpServer,
    *,
    host: str | None = None,
    port: int | None = None,
    require_token: str = "",
) -> None:
    """独立启动 Streamable HTTP 服务，暴露 /mcp 与 /api/mcp。"""
    expected_token = require_token.strip()
    effective_host = _resolve_mcp_host(host)
    effective_port = 0 if port == 0 else config.get_port("mcp", override=port)

    class StandaloneMcpHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = "PowerPlanMCP/1.0"
        disable_nagle_algorithm = True

        def _authorized(self) -> bool:
            if not expected_token:
                return True
            auth = str(self.headers.get("Authorization") or "").strip()
            if not auth.lower().startswith("bearer "):
                return False
            supplied = auth[7:].strip()
            return bool(supplied) and hmac.compare_digest(supplied, expected_token)

        def _send_reply(self, status: int, headers: dict[str, str], body: bytes) -> None:
            self.send_response(int(status))
            for k, v in headers.items():
                self.send_header(k, v)
            if int(status) not in (int(HTTPStatus.NO_CONTENT), int(HTTPStatus.NOT_MODIFIED)):
                self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if body and int(status) not in (int(HTTPStatus.NO_CONTENT), int(HTTPStatus.NOT_MODIFIED)):
                self.wfile.write(body)

        def _send_unauthorized(self) -> None:
            payload = json.dumps({"error": "unauthorized", "message": "缺少或无效的 Bearer 令牌"}, ensure_ascii=False).encode("utf-8")
            self._send_reply(int(HTTPStatus.UNAUTHORIZED), {"Content-Type": "application/json; charset=utf-8"}, payload)

        def do_OPTIONS(self) -> None:
            if urlparse(self.path).path in MCP_HTTP_PATHS:
                self._send_reply(int(HTTPStatus.NO_CONTENT), {"Allow": "GET, POST, DELETE, OPTIONS"}, b"")
                return
            self._send_reply(int(HTTPStatus.NOT_FOUND), {"Content-Type": "text/plain; charset=utf-8"}, b"Not Found")

        def do_GET(self) -> None:
            if urlparse(self.path).path not in MCP_HTTP_PATHS:
                self._send_reply(int(HTTPStatus.NOT_FOUND), {"Content-Type": "text/plain; charset=utf-8"}, b"Not Found")
                return
            if not self._authorized():
                self._send_unauthorized()
                return
            status, headers, body = mcp_srv.handle_http_get(headers=self.headers)
            self._send_reply(status, headers, body)

        def do_DELETE(self) -> None:
            if urlparse(self.path).path not in MCP_HTTP_PATHS:
                self._send_reply(int(HTTPStatus.NOT_FOUND), {"Content-Type": "text/plain; charset=utf-8"}, b"Not Found")
                return
            if not self._authorized():
                self._send_unauthorized()
                return
            status, headers, body = mcp_srv.handle_http_delete(headers=self.headers)
            self._send_reply(status, headers, body)

        def do_POST(self) -> None:
            if urlparse(self.path).path not in MCP_HTTP_PATHS:
                self.close_connection = True
                self._send_reply(int(HTTPStatus.NOT_FOUND), {"Content-Type": "text/plain; charset=utf-8"}, b"Not Found")
                return
            if not self._authorized():
                self.close_connection = True
                self._send_unauthorized()
                return
            try:
                length = int(str(self.headers.get("Content-Length") or "0").strip())
            except ValueError:
                length = -1
            if length < 0 or length > MAX_MCP_BODY_BYTES:
                self.close_connection = True
                err = json.dumps({"error": "bad_request", "message": "非法的 Content-Length 或请求体过大"}, ensure_ascii=False).encode("utf-8")
                self._send_reply(int(HTTPStatus.BAD_REQUEST if length < 0 else HTTPStatus.REQUEST_ENTITY_TOO_LARGE), {"Content-Type": "application/json; charset=utf-8"}, err)
                return
            body = self.rfile.read(length) if length else b""
            status, headers, resp_body = mcp_srv.handle_http_post(
                body,
                headers=self.headers,
                current_user=mcp_service.DEFAULT_LOCAL_ADMIN,
            )
            self._send_reply(status, headers, resp_body)

        def log_message(self, format: str, *args: object) -> None:
            return

    class McpThreadingHTTPServer(ThreadingHTTPServer):
        daemon_threads = True
        allow_reuse_address = True
        request_queue_size = 256

    class McpThreadingHTTPServerV6(McpThreadingHTTPServer):
        address_family = socket.AF_INET6

        def server_bind(self) -> None:
            try:
                self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
            except OSError:
                pass
            super().server_bind()

    bind_host = "127.0.0.1" if str(effective_host).strip().lower() == "localhost" else effective_host
    httpd = McpThreadingHTTPServer((bind_host, effective_port), StandaloneMcpHandler)
    actual_port = int(httpd.server_address[1])
    v6_httpd: McpThreadingHTTPServerV6 | None = None
    if bind_host in {"127.0.0.1", "0.0.0.0"}:
        v6_host = "::1" if bind_host == "127.0.0.1" else "::"
        try:
            v6_httpd = McpThreadingHTTPServerV6((v6_host, actual_port), StandaloneMcpHandler)
            threading.Thread(target=v6_httpd.serve_forever, name="mcp-ipv6-loopback", daemon=True).start()
        except OSError:
            v6_httpd = None

    sys.stderr.write(
        f"[PowerPlan MCP] Streamable HTTP listening on http://{bind_host}:{actual_port}/mcp (alias /api/mcp, dual-stack={'on' if v6_httpd else 'off'}), "
        f"tools={mcp_srv.tool_count()}\n"
    )
    sys.stderr.flush()
    try:
        httpd.serve_forever()
    finally:
        if v6_httpd is not None:
            try:
                v6_httpd.shutdown()
                v6_httpd.server_close()
            except Exception:
                pass


def _load_web_daemon_helper():
    """优先动态加载工作区父级公共模块 D:\\codex\\web_daemon.py，缺失时回退到内置独立实现。"""
    for shared_path in (WEB_ROOT.parent / "web_daemon.py", WEB_ROOT / "web_daemon.py"):
        if shared_path.is_file():
            try:
                mod_key = "_codex_shared_web_daemon"
                mod = sys.modules.get(mod_key)
                cached = getattr(mod, "__file__", None) if mod is not None else None
                if mod is None or not cached or Path(cached).resolve() != shared_path.resolve():
                    spec = importlib.util.spec_from_file_location(mod_key, str(shared_path))
                    if spec is not None and spec.loader is not None:
                        loaded = importlib.util.module_from_spec(spec)
                        sys.modules[mod_key] = loaded
                        spec.loader.exec_module(loaded)
                        mod = loaded
                fn = getattr(mod, "maybe_daemonize", None)
                if callable(fn):
                    return fn
            except Exception:
                pass

    daemon_child_env = "_SCADA_WEB_DAEMON_CHILD"

    def _env_truthy(name: str) -> bool:
        return os.environ.get(name, "").strip().lower() in {"1", "true", "yes", "on"}

    def _in_test_runner() -> bool:
        if os.environ.get("PYTEST_CURRENT_TEST"):
            return True
        if "unittest" in sys.modules:
            main_mod = sys.modules.get("__main__")
            main_file = str(getattr(main_mod, "__file__", "") or "").lower()
            if "unittest" in main_file or "pytest" in main_file:
                return True
        return False

    def _is_interactive_console() -> bool:
        if _in_test_runner():
            return False
        try:
            return bool(
                sys.stdin is not None and hasattr(sys.stdin, "isatty") and sys.stdin.isatty()
                and sys.stdout is not None and hasattr(sys.stdout, "isatty") and sys.stdout.isatty()
            )
        except Exception:
            return False

    def _fallback_maybe_daemonize(
        service_name: str,
        *,
        module: str | None = None,
        script: str | os.PathLike[str] | None = None,
        argv: list[str] | None = None,
        cwd: str | os.PathLike[str] | None = None,
        log_dir: str | os.PathLike[str] | None = None,
        url_hint: str = "",
        extra_env: dict[str, str] | None = None,
        wait_seconds: float = 0.8,
    ) -> tuple[bool, list[str]]:
        raw = list(sys.argv[1:] if argv is None else argv)
        cleaned: list[str] = []
        explicit_daemon = False
        explicit_foreground = False
        for token in raw:
            if token in {"--daemon", "--background"}:
                explicit_daemon = True
            elif token == "--foreground":
                explicit_foreground = True
            else:
                cleaned.append(token)
        if any(flag in cleaned for flag in ("-h", "--help", "--version")):
            return False, cleaned
        if os.environ.get(daemon_child_env) == "1":
            return False, cleaned
        if explicit_foreground or _env_truthy("SCADA_FOREGROUND"):
            return False, cleaned
        if not (explicit_daemon or _env_truthy("SCADA_DAEMON") or _is_interactive_console()):
            return False, cleaned

        work_dir = Path(cwd).resolve() if cwd is not None else WEB_ROOT
        target_log_dir = Path(log_dir).resolve() if log_dir is not None else (work_dir / "logs")
        target_log_dir.mkdir(parents=True, exist_ok=True)
        stdout_path = target_log_dir / f"{service_name}.stdout.log"
        stderr_path = target_log_dir / f"{service_name}.stderr.log"
        pid_path = target_log_dir / f"{service_name}.pid"

        if module:
            cmd = [sys.executable, "-X", "utf8", "-B", "-m", module, *cleaned]
        else:
            target_script = Path(script).resolve() if script is not None else Path(__file__).resolve()
            cmd = [sys.executable, "-X", "utf8", "-B", str(target_script), *cleaned]

        child_env = dict(os.environ)
        child_env[daemon_child_env] = "1"
        child_env["PYTHONIOENCODING"] = "utf-8"
        if extra_env:
            child_env.update({str(k): str(v) for k, v in extra_env.items()})

        if os.name == "nt":
            flags = (
                getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
                | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
                | getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
            )
            popen_kwargs: dict[str, object] = {"creationflags": flags, "close_fds": True}
        else:
            popen_kwargs = {"start_new_session": True, "close_fds": True}

        with open(stdout_path, "ab") as out_fp, open(stderr_path, "ab") as err_fp:
            proc = subprocess.Popen(
                cmd,
                cwd=str(work_dir),
                env=child_env,
                stdin=subprocess.DEVNULL,
                stdout=out_fp,
                stderr=err_fp,
                **popen_kwargs,
            )

        deadline = time.monotonic() + max(0.2, float(wait_seconds))
        while time.monotonic() < deadline:
            rc = proc.poll()
            if rc is not None:
                raise SystemExit(rc if rc != 0 else 1)
            time.sleep(0.05)

        try:
            pid_path.write_text(f"{proc.pid}\n", encoding="utf-8")
        except OSError:
            pass
        hint = f" | 地址: {url_hint}" if url_hint else ""
        print(
            f"[后台运行] {service_name} 已脱离终端启动 (PID={proc.pid}){hint} | 日志: {stdout_path}",
            flush=True,
        )
        return True, cleaned

    return _fallback_maybe_daemonize


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Power Plan MCP Server (Streamable HTTP / stdio)")
    parser.add_argument(
        "--transport",
        choices=("streamable-http", "stdio"),
        default=os.environ.get("POWER_PLAN_MCP_TRANSPORT", "streamable-http"),
        help="传输协议（默认 streamable-http，也支持 stdio）",
    )
    parser.add_argument(
        "--host",
        default=None,
        help="MCP 服务监听主机地址（未指定时默认读取 POWER_PLAN_MCP_HOST / config.HOST）",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=None,
        help="MCP 服务监听端口（未指定时默认读取 POWER_PLAN_MCP_PORT / config.PORTS['mcp']；传 0 表示绑定随机空闲端口）",
    )
    parser.add_argument(
        "--mode",
        choices=("auto", "http", "direct"),
        default=os.environ.get("POWER_PLAN_MCP_MODE", "auto"),
        help="后端联动模式：auto（优先连运行中的 Web 服务，离线回退进程内）| http | direct",
    )
    parser.add_argument(
        "--api-url",
        default=None,
        help="主 Web 服务 API 地址（未指定时读取 POWER_PLAN_API_URL 或基于 config.HOST 与 config.PORTS['web'] 自动拼接）",
    )
    parser.add_argument("--username", default=os.environ.get("POWER_PLAN_USERNAME", ""))
    parser.add_argument("--password", default=os.environ.get("POWER_PLAN_PASSWORD", ""))
    parser.add_argument("--token", default=os.environ.get("POWER_PLAN_MCP_TOKEN", ""))
    parser.add_argument(
        "--daemon",
        "--background",
        dest="daemon",
        action="store_true",
        help="仅非 stdio 传输模式有效：强制转入后台脱离终端运行",
    )
    parser.add_argument(
        "--foreground",
        dest="foreground",
        action="store_true",
        help="强制留在前台运行（便于控制台调试）",
    )
    config.add_workspace_scene_arguments(parser)
    return parser


def main(argv: list[str] | None = None) -> None:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    args = build_arg_parser().parse_args(raw_argv)
    effective_host = (
        args.host
        if (args.host is not None and str(args.host).strip())
        else (os.environ.get("POWER_PLAN_MCP_HOST", "").strip() or None)
    )

    # 仅在非 stdio（如 streamable-http / sse）模式下允许转后台；stdio 模式严禁脱离控制台
    if args.transport != "stdio":
        resolved_host = _resolve_mcp_host(effective_host)
        resolved_port = 0 if args.port == 0 else config.get_port("mcp", override=args.port)
        url_hint = f"http://{resolved_host}:{resolved_port}/mcp" if resolved_port else f"http://{resolved_host}/mcp"
        maybe_daemonize = _load_web_daemon_helper()
        daemonized, _cleaned_argv = maybe_daemonize(
            "power_plan_mcp",
            script=Path(__file__).resolve(),
            argv=raw_argv,
            cwd=WEB_ROOT,
            log_dir=WEB_ROOT / "logs",
            url_hint=url_hint,
        )
        if daemonized:
            return

    workspace, scene = config.apply_runtime_config(
        workspace=args.workspace,
        runtime=args.runtime,
        scene=args.scene,
        host=effective_host,
        port=args.port,
        service="mcp",
    )

    mcp_srv, actual_mode = build_mcp_server(
        mode=args.mode,
        api_url=args.api_url,
        username=args.username,
        password=args.password,
        bearer_token=args.token,
        workspace=workspace,
        runtime=args.runtime,
        scene=scene,
    )
    if args.transport == "stdio":
        sys.stderr.write(
            f"[PowerPlan MCP] stdio ready (backend={actual_mode}, workspace={workspace}, scene={scene}, tools={mcp_srv.tool_count()})\n"
        )
        sys.stderr.flush()
        run_stdio(mcp_srv)
    else:
        run_streamable_http(mcp_srv, host=effective_host, port=args.port, require_token=args.token)


if __name__ == "__main__":
    main()
