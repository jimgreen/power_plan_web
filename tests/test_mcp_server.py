import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

WEB_ROOT = Path(__file__).resolve().parents[1]
if str(WEB_ROOT) not in sys.path:
    sys.path.insert(0, str(WEB_ROOT))

os.environ["POWER_PLAN_DISABLE_VENV_BOOTSTRAP"] = "1"

import mcp_service
import planning_store
import server


class PowerPlanMcpTest(unittest.TestCase):
    def setUp(self) -> None:
        self.admin_user = {"id": 0, "username": "local", "role": "admin"}

    def _post_mcp(self, payload: dict | list, *, headers: dict[str, str] | None = None, user: dict | None = None):
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        return server.handle_mcp_http_request(
            "POST",
            raw,
            headers=headers or {"Content-Type": "application/json", "Accept": "application/json"},
            current_user=self.admin_user if user is None else user,
        )

    def test_streamable_http_handshake_tools_list_and_risk_annotations(self) -> None:
        # 1. GET 元信息发现
        status_get, _, body_get = server.handle_mcp_http_request("GET", b"", current_user=self.admin_user)
        self.assertEqual(status_get, 200)
        info = json.loads(body_get.decode("utf-8"))
        self.assertTrue(info["ok"])
        self.assertEqual(info["transport"], "streamable-http")
        self.assertIn("/mcp", info["endpoints"])
        self.assertIn("/api/mcp", info["endpoints"])
        self.assertGreaterEqual(info["tool_count"], 30)

        # 2. initialize 握手与 Mcp-Session-Id 创建
        status_init, headers_init, body_init = self._post_mcp(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-03-26",
                    "capabilities": {},
                    "clientInfo": {"name": "unit-test", "version": "1.0"},
                },
            }
        )
        self.assertEqual(status_init, 200)
        sid = headers_init.get("Mcp-Session-Id", "")
        self.assertTrue(len(sid) >= 16)
        init_res = json.loads(body_init.decode("utf-8"))
        self.assertEqual(init_res["result"]["protocolVersion"], "2025-03-26")
        self.assertEqual(init_res["result"]["serverInfo"]["name"], "power-plan-mcp")

        # 3. notifications/initialized 返回 202 Accepted 空体
        status_notif, _, body_notif = self._post_mcp(
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            headers={"Mcp-Session-Id": sid},
        )
        self.assertEqual(status_notif, 202)
        self.assertEqual(body_notif, b"")

        # 4. tools/list 校验全部工具带模块前缀与清晰风险标注
        status_list, _, body_list = self._post_mcp(
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            headers={"Mcp-Session-Id": sid},
        )
        self.assertEqual(status_list, 200)
        tools = json.loads(body_list.decode("utf-8"))["result"]["tools"]
        self.assertEqual(len(tools), 31)

        allowed_modules = {
            "system",
            "tasks",
            "scheme",
            "weather",
            "curve",
            "opt",
            "eval",
            "reliability",
            "freq",
            "sensitivity",
            "compare",
            "report",
        }
        names = set()
        for tool in tools:
            name = tool["name"]
            names.add(name)
            parts = name.split("_")
            self.assertEqual(parts[0], "powerplan", f"工具名缺少统一前缀: {name}")
            self.assertIn(parts[1], allowed_modules, f"工具名模块前缀非法: {name}")
            ann = tool.get("annotations") or {}
            meta = tool.get("_meta") or {}
            self.assertIn("readOnlyHint", ann)
            self.assertIn("destructiveHint", ann)
            self.assertIn(meta.get("risk_level"), {"read_only", "write", "control", "destructive"})
            if meta["risk_level"] == "destructive":
                self.assertTrue(ann["destructiveHint"])
                self.assertIn("[高危写/删除]", tool["description"])
                self.assertIn("confirm=true", tool["description"])
            elif meta["risk_level"] == "control":
                self.assertIn("[控机/计算任务]", tool["description"])
            elif meta["risk_level"] == "read_only":
                self.assertTrue(ann["readOnlyHint"])
                self.assertIn("[只读]", tool["description"])

        # 5. Accept: text/event-stream 单事件 SSE 封装
        status_sse, headers_sse, body_sse = self._post_mcp(
            {"jsonrpc": "2.0", "id": 3, "method": "ping"},
            headers={"Mcp-Session-Id": sid, "Accept": "text/event-stream"},
        )
        self.assertEqual(status_sse, 200)
        self.assertIn("text/event-stream", headers_sse.get("Content-Type", ""))
        self.assertIn("event: message", body_sse.decode("utf-8"))

        # 6. DELETE 注销会话
        status_del, _, body_del = server.handle_mcp_http_request(
            "DELETE", b"", headers={"Mcp-Session-Id": sid}, current_user=self.admin_user
        )
        self.assertEqual(status_del, 200)
        self.assertTrue(json.loads(body_del.decode("utf-8"))["session_deleted"])

    def test_scheme_lifecycle_patch_timeseries_guard_and_resources(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            temp_store = planning_store.PlanningStore(root=Path(tmp) / "schemes")
            with patch.object(server, "PLANNING_STORE", temp_store):
                def call_tool(name: str, arguments: dict) -> dict:
                    st, _, raw = self._post_mcp(
                        {"jsonrpc": "2.0", "id": 10, "method": "tools/call", "params": {"name": name, "arguments": arguments}}
                    )
                    self.assertEqual(st, 200)
                    return json.loads(raw.decode("utf-8"))["result"]

                # 1. 新建方案
                res_create = call_tool("powerplan_scheme_create_or_copy", {"name": "mcp_demo"})
                self.assertFalse(res_create["isError"])
                self.assertEqual(res_create["structuredContent"]["scheme"], "mcp_demo")

                # 2. 局部更新规划参数（不丢失时序与其余设备表）
                res_upd = call_tool(
                    "powerplan_scheme_update_parameters",
                    {"scheme": "mcp_demo", "planning_parameters_patch": {"diesel_price": 12.5}},
                )
                self.assertFalse(res_upd["isError"])

                # 3. 读取详情：不含 8760 明细数组但含摘要统计
                res_get = call_tool("powerplan_scheme_get", {"scheme": "mcp_demo"})
                self.assertFalse(res_get["isError"])
                detail = res_get["structuredContent"]
                self.assertNotIn("time_series", detail)
                self.assertEqual(detail["time_series_summary"]["row_count"], 8760)
                pp = detail["planning_parameters"]
                pp_row = pp[0] if isinstance(pp, list) else pp
                self.assertEqual(float(pp_row["diesel_price"]), 12.5)

                # 4. 分页读取 8760 时序
                res_ts = call_tool("powerplan_scheme_time_series", {"scheme": "mcp_demo", "start_hour": 10, "limit": 12})
                self.assertFalse(res_ts["isError"])
                self.assertEqual(res_ts["structuredContent"]["returned_count"], 12)

                # 5. 预检
                res_pre = call_tool("powerplan_opt_precheck", {"scheme": "mcp_demo"})
                self.assertFalse(res_pre["isError"])
                self.assertIn("ok", res_pre["structuredContent"])

                # 6. 极端气象派生（不入队）
                res_wx = call_tool(
                    "powerplan_weather_apply_extreme_scenario",
                    {"base_scheme": "mcp_demo", "scenario_tag": "blizzard", "temp_offset_c": -20, "auto_queue": False},
                )
                self.assertFalse(res_wx["isError"])
                self.assertEqual(res_wx["structuredContent"]["scheme"], "mcp_demo_blizzard")

                # 7. 批量扫参：拦截双参重选、拦截超 36 组合、正常生成与清理保护
                res_bad_dup = call_tool(
                    "powerplan_sensitivity_generate",
                    {
                        "base_scheme": "mcp_demo",
                        "parameter_key": "load_scale",
                        "values": [0.9, 1.1],
                        "parameter_key_2": "load_scale",
                        "values_2": [1.0],
                        "auto_queue": False,
                    },
                )
                self.assertTrue(res_bad_dup["isError"])

                res_sens = call_tool(
                    "powerplan_sensitivity_generate",
                    {
                        "base_scheme": "mcp_demo",
                        "parameter_key": "load_scale",
                        "values": [0.9, 1.1],
                        "prefix": "mcp_sw",
                        "auto_queue": False,
                    },
                )
                self.assertFalse(res_sens["isError"])
                created_names = [it["scheme"] for it in res_sens["structuredContent"]["items"]]
                self.assertEqual(len(created_names), 2)

                # 清理缺少 confirm=true 必须拦截
                res_clean_deny = call_tool(
                    "powerplan_sensitivity_manage",
                    {"action": "cleanup", "schemes": created_names},
                )
                self.assertTrue(res_clean_deny["isError"])
                self.assertIn("confirm=true", res_clean_deny["structuredContent"]["error"])

                # 显式 confirm=true 成功清理
                res_clean_ok = call_tool(
                    "powerplan_sensitivity_manage",
                    {"action": "cleanup", "schemes": created_names, "confirm": True},
                )
                self.assertFalse(res_clean_ok["isError"])

                # 8. Resources & Prompts
                st_rl, _, raw_rl = self._post_mcp({"jsonrpc": "2.0", "id": 20, "method": "resources/list"})
                self.assertEqual(st_rl, 200)
                self.assertGreaterEqual(len(json.loads(raw_rl.decode("utf-8"))["result"]["resources"]), 2)

                st_rr, _, raw_rr = self._post_mcp(
                    {"jsonrpc": "2.0", "id": 21, "method": "resources/read", "params": {"uri": "powerplan://scheme/mcp_demo/overview"}}
                )
                self.assertEqual(st_rr, 200)
                overview_text = json.loads(raw_rr.decode("utf-8"))["result"]["contents"][0]["text"]
                self.assertIn("mcp_demo", overview_text)

                st_pl, _, raw_pl = self._post_mcp({"jsonrpc": "2.0", "id": 22, "method": "prompts/list"})
                self.assertEqual(st_pl, 200)
                self.assertEqual(len(json.loads(raw_pl.decode("utf-8"))["result"]["prompts"]), 3)

                st_pg, _, raw_pg = self._post_mcp(
                    {
                        "jsonrpc": "2.0",
                        "id": 23,
                        "method": "prompts/get",
                        "params": {"name": "workflow_new_station_plan", "arguments": {"station_name": "秦岭站", "scheme_name": "ql_2026"}},
                    }
                )
                self.assertEqual(st_pg, 200)
                self.assertIn("powerplan_opt_precheck", json.dumps(json.loads(raw_pg.decode("utf-8")), ensure_ascii=False))

                # 9. 删除方案必须 confirm=true
                res_del_deny = call_tool("powerplan_scheme_manage", {"action": "delete", "scheme": "mcp_demo"})
                self.assertTrue(res_del_deny["isError"])
                res_del_ok = call_tool("powerplan_scheme_manage", {"action": "delete", "scheme": "mcp_demo", "confirm": True})
                self.assertFalse(res_del_ok["isError"])

    def test_mcp_bearer_token_authentication(self) -> None:
        with patch.dict(os.environ, {"POWER_PLAN_MCP_TOKEN": "token-abc-123", "POWER_PLAN_LOCAL_AUTH_BYPASS": "0"}):
            # 正确 Bearer Token 通过
            ok_user = server._mcp_authenticated_user_from_headers({"Authorization": "Bearer token-abc-123"})
            self.assertIsNotNone(ok_user)
            self.assertEqual(ok_user["role"], "admin")
            # 错误 Bearer Token 拒绝
            bad_user = server._mcp_authenticated_user_from_headers({"Authorization": "Bearer wrong-token"})
            self.assertIsNone(bad_user)
            # 无凭据进入 handle_mcp_http_request 返回 401
            st_unauth, _, _ = server.handle_mcp_http_request("POST", b"{}", current_user=None)
            self.assertEqual(st_unauth, 401)

    def test_standalone_stdio_protocol_handshake(self) -> None:
        requests_text = (
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "stdio-test", "version": "1.0"}},
                }
            )
            + "\n"
            + json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
            + "\n"
        )
        proc = subprocess.run(
            [sys.executable, str(WEB_ROOT / "mcp_server.py"), "--transport", "stdio", "--mode", "direct"],
            input=requests_text,
            text=True,
            capture_output=True,
            timeout=30,
            encoding="utf-8",
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        lines = [line for line in proc.stdout.splitlines() if line.strip()]
        self.assertEqual(len(lines), 2)
        first = json.loads(lines[0])
        second = json.loads(lines[1])
        self.assertEqual(first["id"], 1)
        self.assertEqual(first["result"]["serverInfo"]["name"], "power-plan-mcp")
        self.assertEqual(second["id"], 2)
        self.assertEqual(len(second["result"]["tools"]), 31)

    def test_http_daemon_flag_and_stdio_never_daemonizes(self) -> None:
        import mcp_server

        # 1. streamable-http 模式支持 --daemon / --background 后台脱离，daemonized=True 时直接退出
        called: list[tuple[tuple, dict]] = []

        def fake_daemonize(*args, **kwargs):
            called.append((args, kwargs))
            return True, [t for t in (kwargs.get("argv") or []) if t not in {"--daemon", "--background", "--foreground"}]

        with patch.object(mcp_server, "_load_web_daemon_helper", return_value=fake_daemonize), \
             patch.object(mcp_server, "build_mcp_server") as mock_build:
            mcp_server.main(["--transport", "streamable-http", "--host", "127.0.0.1", "--port", "8867", "--daemon"])
            self.assertEqual(len(called), 1)
            self.assertEqual(called[0][0][0], "power_plan_mcp")
            self.assertEqual(Path(called[0][1]["script"]).resolve(), Path(mcp_server.__file__).resolve())
            self.assertIn("--daemon", called[0][1]["argv"])
            mock_build.assert_not_called()

        # 2. streamable-http 模式传 --foreground 时留前台继续启动
        called.clear()

        def fake_foreground(*args, **kwargs):
            called.append((args, kwargs))
            return False, [t for t in (kwargs.get("argv") or []) if t != "--foreground"]

        fake_srv = object()
        with patch.object(mcp_server, "_load_web_daemon_helper", return_value=fake_foreground), \
             patch.object(mcp_server, "build_mcp_server", return_value=(fake_srv, "direct")) as mock_build, \
             patch.object(mcp_server, "run_streamable_http") as mock_run_http:
            mcp_server.main(["--transport", "streamable-http", "--host", "127.0.0.1", "--port", "0", "--foreground"])
            self.assertEqual(len(called), 1)
            self.assertIn("--foreground", called[0][1]["argv"])
            mock_build.assert_called_once()
            mock_run_http.assert_called_once()

        # 3. stdio 模式即使显式传入 --daemon 或 SCADA_DAEMON=1，也严禁调用 daemon 助手
        with patch.dict(os.environ, {"SCADA_DAEMON": "1"}), \
             patch.object(mcp_server, "_load_web_daemon_helper") as mock_loader, \
             patch.object(mcp_server, "build_mcp_server", return_value=(mcp_service.PowerPlanMcpServer(mcp_service.DirectServerAdapter(server)), "direct")), \
             patch.object(mcp_server, "run_stdio") as mock_run_stdio:
            mcp_server.main(["--transport", "stdio", "--daemon", "--mode", "direct"])
            mock_loader.assert_not_called()
            mock_run_stdio.assert_called_once()

        # 4. 真实子进程验证：stdio + --daemon + SCADA_DAEMON=1 绝不转后台，标准 JSON-RPC 握手正常
        requests_text = json.dumps({"jsonrpc": "2.0", "id": 7, "method": "ping"}) + "\n"
        env = dict(os.environ)
        env["SCADA_DAEMON"] = "1"
        proc = subprocess.run(
            [sys.executable, str(WEB_ROOT / "mcp_server.py"), "--transport", "stdio", "--daemon", "--mode", "direct"],
            input=requests_text,
            text=True,
            capture_output=True,
            timeout=30,
            encoding="utf-8",
            env=env,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        resp = json.loads(proc.stdout.strip().splitlines()[0])
        self.assertEqual(resp["id"], 7)
        self.assertEqual(resp["result"], {})

        # 5. 启动脚本默认包含 --daemon 且支持 --foreground 留前台
        bat_text = (WEB_ROOT / "start_mcp.bat").read_text(encoding="utf-8")
        sh_text = (WEB_ROOT / "start_mcp.sh").read_text(encoding="utf-8")
        self.assertIn("--daemon", bat_text)
        self.assertIn("--foreground", bat_text)
        self.assertIn("--daemon", sh_text)
        self.assertIn("--foreground", sh_text)


if __name__ == "__main__":
    unittest.main()
