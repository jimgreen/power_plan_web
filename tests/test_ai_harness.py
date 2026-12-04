import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

WEB_ROOT = Path(__file__).resolve().parents[1]
if str(WEB_ROOT) not in sys.path:
    sys.path.insert(0, str(WEB_ROOT))

os.environ["POWER_PLAN_DISABLE_VENV_BOOTSTRAP"] = "1"

import ai_harness
import mcp_service
import planning_store
import server


class _FakeDeepSeekClient:
    """可编程模拟 DeepSeek 流式响应，用于验证多步工具调用与审批门控。"""

    def __init__(self, turns: list[list[dict]]) -> None:
        self._turns = list(turns)
        self.calls: list[dict] = []

    def test_connection(self, *, api_key: str, base_url: str, model: str) -> dict:
        if not api_key:
            raise ValueError("尚未配置 DeepSeek API Key")
        return {"ok": True, "model": model, "latency_ms": 12, "reply": "OK"}

    def stream_chat(self, **kwargs):
        self.calls.append(kwargs)
        if not self._turns:
            yield {"choices": [{"delta": {"content": "已完成。"}}]}
            return
        chunks = self._turns.pop(0)
        for ch in chunks:
            yield ch


class PowerPlanAiHarnessTest(unittest.TestCase):
    def setUp(self) -> None:
        self.admin_user = {"id": 0, "username": "local", "role": "admin"}
        self.normal_user = {"id": 2, "username": "alice", "role": "user"}

    def test_config_masks_api_key_and_enforces_admin_write(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_store = ai_harness.AiConfigStore(Path(tmp) / "cfg.json")
            sess_store = ai_harness.AiSessionStore(Path(tmp) / "sess.sqlite3")
            harness = ai_harness.PowerPlanAiHarness(
                lambda: mcp_service.get_embedded_mcp_server(server),
                config_store=cfg_store,
                session_store=sess_store,
                llm_client=_FakeDeepSeekClient([]),
            )
            with patch.object(ai_harness, "_EMBEDDED_HARNESS", harness), patch.dict(os.environ, {"DEEPSEEK_API_KEY": ""}):
                # 普通用户禁止改全局配置
                st_forbid, _, _ = server.handle_ai_api_path(
                    "/api/ai/config",
                    "PUT",
                    json.dumps({"api_key": "sk-1234567890abcdef"}).encode("utf-8"),
                    current_user=self.normal_user,
                )
                self.assertEqual(st_forbid, 403)

                # 管理员保存配置后对外绝不回传明文 Key
                st_ok, _, body_ok = server.handle_ai_api_path(
                    "/api/ai/config",
                    "PUT",
                    json.dumps(
                        {
                            "api_key": "sk-testsecret12345678",
                            "model": "deepseek-reasoner",
                            "approval_policy": "write_and_control",
                        }
                    ).encode("utf-8"),
                    current_user=self.admin_user,
                )
                self.assertEqual(st_ok, 200)
                text_ok = body_ok.decode("utf-8")
                self.assertNotIn("sk-testsecret12345678", text_ok)
                parsed = json.loads(text_ok)["config"]
                self.assertTrue(parsed["has_api_key"])
                self.assertTrue(parsed["api_key_masked"].startswith("sk-t"))
                self.assertTrue(parsed["api_key_masked"].endswith("5678"))
                self.assertEqual(parsed["model"], "deepseek-reasoner")

    def test_quick_tool_allows_read_only_and_blocks_write(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            temp_store = planning_store.PlanningStore(root=Path(tmp) / "schemes")
            temp_store.create_scheme("demo_q", owner_username="local")
            harness = ai_harness.PowerPlanAiHarness(
                lambda: mcp_service.get_embedded_mcp_server(server),
                config_store=ai_harness.AiConfigStore(Path(tmp) / "cfg.json"),
                session_store=ai_harness.AiSessionStore(Path(tmp) / "sess.sqlite3"),
            )
            with patch.object(server, "PLANNING_STORE", temp_store), patch.object(ai_harness, "_EMBEDDED_HARNESS", harness):
                # 只读预检无需 API Key 即可成功执行
                st_ok, _, raw_ok = server.handle_ai_api_path(
                    "/api/ai/quick-tool",
                    "POST",
                    json.dumps({"name": "powerplan_opt_precheck", "arguments": {"scheme": "demo_q"}}).encode("utf-8"),
                    current_user=self.admin_user,
                )
                self.assertEqual(st_ok, 200)
                self.assertTrue(json.loads(raw_ok.decode("utf-8"))["result"]["ok"])

                # 写/删除工具禁止通过 quick-tool 绕过审批
                st_bad, _, _ = server.handle_ai_api_path(
                    "/api/ai/quick-tool",
                    "POST",
                    json.dumps({"name": "powerplan_scheme_manage", "arguments": {"action": "delete", "scheme": "demo_q", "confirm": True}}).encode("utf-8"),
                    current_user=self.admin_user,
                )
                self.assertEqual(st_bad, 400)

    def test_multi_step_react_and_human_approval_gate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            temp_store = planning_store.PlanningStore(root=Path(tmp) / "schemes")
            temp_store.create_scheme("station_a", owner_username="local")
            cfg_store = ai_harness.AiConfigStore(Path(tmp) / "cfg.json")
            cfg_store.update_config({"api_key": "sk-mockkey1234567890", "approval_policy": "write_and_control"})
            sess_store = ai_harness.AiSessionStore(Path(tmp) / "sess.sqlite3")

            fake_llm = _FakeDeepSeekClient(
                turns=[
                    # 第 1 步：模型先深度思考并调用只读工具 powerplan_opt_precheck
                    [
                        {"choices": [{"delta": {"reasoning_content": "先对 station_a 做预检"}}]},
                        {
                            "choices": [
                                {
                                    "delta": {
                                        "tool_calls": [
                                            {
                                                "index": 0,
                                                "id": "call_read_1",
                                                "function": {"name": "powerplan_opt_precheck", "arguments": '{"scheme": "station_a"}'},
                                            }
                                        ]
                                    }
                                }
                            ]
                        },
                    ],
                    # 第 2 步：模型请求修改柴油单价（写操作，必须被 Harness 拦截并暂停审批）
                    [
                        {"choices": [{"delta": {"content": "预检已完成，准备把柴油单价更新为 10.5 元。"}}]},
                        {
                            "choices": [
                                {
                                    "delta": {
                                        "tool_calls": [
                                            {
                                                "index": 0,
                                                "id": "call_write_1",
                                                "function": {
                                                    "name": "powerplan_scheme_update_parameters",
                                                    "arguments": '{"scheme": "station_a", "planning_parameters_patch": {"diesel_price": 10.5}}',
                                                },
                                            }
                                        ]
                                    }
                                }
                            ]
                        },
                    ],
                    # 第 3 步（用户批准后续跑）：模型总结执行结果
                    [
                        {"choices": [{"delta": {"content": "已成功将 station_a 柴油单价更新为 10.5 元/kg。"}}]},
                    ],
                ]
            )
            harness = ai_harness.PowerPlanAiHarness(
                lambda: mcp_service.get_embedded_mcp_server(server),
                config_store=cfg_store,
                session_store=sess_store,
                llm_client=fake_llm,
            )

            with patch.object(server, "PLANNING_STORE", temp_store):
                # 发起对话
                events = list(
                    harness.stream_chat(
                        message="预检 station_a 并把柴油单价改成 10.5",
                        page_context={"page": "planning.html", "scheme": "station_a"},
                        current_user=self.admin_user,
                    )
                )
                types = [e["type"] for e in events]
                self.assertIn("reasoning_delta", types)
                self.assertIn("tool_start", types)
                self.assertIn("tool_result", types)
                self.assertIn("approval_required", types)

                # 审批前原方案的 diesel_price 绝不能被提前改写
                before_pp = temp_store.read_scheme_overview("station_a")["planning_parameters"]
                before_row = before_pp[0] if isinstance(before_pp, list) else before_pp
                self.assertNotEqual(float(before_row["diesel_price"]), 10.5)

                apr_evt = next(e for e in events if e["type"] == "approval_required")
                sid = apr_evt["session_id"]
                apr_id = apr_evt["approval_id"]

                # 用户点击批准执行
                resume_events = list(
                    harness.stream_resolve_approval(
                        session_id=sid,
                        approval_id=apr_id,
                        approve=True,
                        current_user=self.admin_user,
                    )
                )
                resume_types = [e["type"] for e in resume_events]
                self.assertIn("tool_result", resume_types)
                self.assertIn("done", resume_types)
                done_evt = next(e for e in resume_events if e["type"] == "done")
                self.assertTrue(done_evt["mutated"])

                # 校验参数确已落盘更新
                after_pp = temp_store.read_scheme_overview("station_a")["planning_parameters"]
                after_row = after_pp[0] if isinstance(after_pp, list) else after_pp
                self.assertEqual(float(after_row["diesel_price"]), 10.5)

                # 校验会话持久化可读且可列出
                sessions = sess_store.list_sessions("local")
                self.assertEqual(len(sessions), 1)
                self.assertEqual(sessions[0]["id"], sid)

    def test_frontend_ai_assistant_assets_wired_to_all_business_pages(self) -> None:
        business_pages = [
            "index.html",
            "scada.html",
            "planning.html",
            "optimize.html",
            "evaluation.html",
            "reliability.html",
            "frequency.html",
            "comparison.html",
            "tasks.html",
            "users.html",
            "sensitivity.html",
            "report.html",
            "manual.html",
        ]
        for page in business_pages:
            html = (WEB_ROOT / page).read_text(encoding="utf-8")
            self.assertIn("assets/ai-assistant.css", html, f"{page} 缺少 ai-assistant.css")
            self.assertIn("assets/ai-assistant.js", html, f"{page} 缺少 ai-assistant.js")

        # 登录与注册页不应加载 AI 助手
        for pub in ("login.html", "register.html"):
            html = (WEB_ROOT / pub).read_text(encoding="utf-8")
            self.assertNotIn("assets/ai-assistant.js", html)

    def test_commands_history_crud_batch_delete_and_running_protection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            temp_store = planning_store.PlanningStore(root=Path(tmp) / "schemes")
            temp_store.create_scheme("demo_hist", owner_username="local")
            harness = ai_harness.PowerPlanAiHarness(
                lambda: mcp_service.get_embedded_mcp_server(server),
                config_store=ai_harness.AiConfigStore(Path(tmp) / "cfg.json"),
                session_store=ai_harness.AiSessionStore(Path(tmp) / "sess.sqlite3"),
            )
            with patch.object(server, "PLANNING_STORE", temp_store), patch.object(ai_harness, "_EMBEDDED_HARNESS", harness):
                # 连续执行 3 次快捷诊断，均自动落盘为历史指令
                ids = []
                for idx in range(3):
                    st, _, raw = server.handle_ai_api_path(
                        "/api/ai/quick-tool",
                        "POST",
                        json.dumps({"name": "powerplan_scheme_list", "prompt": f"诊断第 {idx + 1} 次"}).encode("utf-8"),
                        current_user=self.admin_user,
                    )
                    self.assertEqual(st, 200)
                    cmd = json.loads(raw.decode("utf-8"))["command"]
                    ids.append(cmd["id"])

                # 列出历史指令（仅本用户可见）
                st_list, _, raw_list = server.handle_ai_api_path("/api/ai/commands", "GET", b"", current_user=self.admin_user)
                self.assertEqual(st_list, 200)
                cmds = json.loads(raw_list.decode("utf-8"))["commands"]
                self.assertEqual(len(cmds), 3)

                # 其他用户（alice）看不到 local 的历史，也无法单删 local 的指令
                st_alice, _, raw_alice = server.handle_ai_api_path("/api/ai/commands", "GET", b"", current_user=self.normal_user)
                self.assertEqual(st_alice, 200)
                self.assertEqual(len(json.loads(raw_alice.decode("utf-8"))["commands"]), 0)
                st_alice_del, _, raw_alice_del = server.handle_ai_api_path(
                    f"/api/ai/commands/{ids[0]}", "DELETE", b"", current_user=self.normal_user
                )
                self.assertEqual(st_alice_del, 200)
                self.assertFalse(json.loads(raw_alice_del.decode("utf-8"))["deleted"])

                # 模拟 ids[0] 正在运行中 → 拒绝删除返回 409
                ok_reg, _ = harness._register_active_run(command_id=ids[0], session_id="s1", username="local")
                self.assertTrue(ok_reg)
                try:
                    st_conflict, _, _ = server.handle_ai_api_path(
                        f"/api/ai/commands/{ids[0]}", "DELETE", b"", current_user=self.admin_user
                    )
                    self.assertEqual(st_conflict, 409)

                    # 批量清空时自动保护运行中任务，其余 2 条被清空
                    st_clear, _, raw_clear = server.handle_ai_api_path(
                        "/api/ai/commands/delete-batch",
                        "POST",
                        json.dumps({"clear_all": True}).encode("utf-8"),
                        current_user=self.admin_user,
                    )
                    self.assertEqual(st_clear, 200)
                    clear_data = json.loads(raw_clear.decode("utf-8"))
                    self.assertEqual(clear_data["deleted"], 2)
                    self.assertEqual(clear_data["skipped_running"], 1)
                finally:
                    harness._unregister_active_run(ids[0])

                # 释放运行态后即可正常删除最后 1 条
                st_del, _, raw_del = server.handle_ai_api_path(
                    f"/api/ai/commands/{ids[0]}", "DELETE", b"", current_user=self.admin_user
                )
                self.assertEqual(st_del, 200)
                self.assertTrue(json.loads(raw_del.decode("utf-8"))["deleted"])

    def test_live_steer_injection_mid_run(self) -> None:
        """验证运行中通过 /api/ai/steer 实时注入补充指令，并在 ReAct 检查点被消费落盘。"""
        import threading

        class _SteerAwareClient:
            def __init__(self) -> None:
                self.first_turn_started = threading.Event()
                self.allow_finish_first = threading.Event()
                self.seen_messages: list[list[dict]] = []

            def stream_chat(self, *, messages, **kwargs):
                self.seen_messages.append(list(messages))
                if len(self.seen_messages) == 1:
                    self.first_turn_started.set()
                    self.allow_finish_first.wait(timeout=3.0)
                    yield {"choices": [{"delta": {"content": "初版答复。"}}]}
                else:
                    yield {"choices": [{"delta": {"content": "已按插入要求补充对比表。"}}]}

        with tempfile.TemporaryDirectory() as tmp:
            cfg_store = ai_harness.AiConfigStore(Path(tmp) / "cfg.json")
            cfg_store.update_config({"api_key": "sk-mocksteer12345678"})
            sess_store = ai_harness.AiSessionStore(Path(tmp) / "sess.sqlite3")
            llm = _SteerAwareClient()
            harness = ai_harness.PowerPlanAiHarness(
                lambda: mcp_service.get_embedded_mcp_server(server),
                config_store=cfg_store,
                session_store=sess_store,
                llm_client=llm,
            )

            collected: list[dict] = []
            cmd_id_holder: dict[str, str] = {}

            def _worker() -> None:
                for evt in harness.stream_chat(message="分析当前方案", current_user=self.admin_user):
                    collected.append(evt)
                    if evt.get("type") == "command_created":
                        cmd_id_holder["id"] = evt["command"]["id"]

            t = threading.Thread(target=_worker)
            t.start()
            self.assertTrue(llm.first_turn_started.wait(timeout=3.0))

            # 等到 command_id 发出后实时注入一条补充指令
            with patch.object(ai_harness, "_EMBEDDED_HARNESS", harness):
                st_steer, _, raw_steer = server.handle_ai_api_path(
                    "/api/ai/steer",
                    "POST",
                    json.dumps({"command_id": cmd_id_holder["id"], "text": "顺便补充 Markdown 对比表"}).encode("utf-8"),
                    current_user=self.admin_user,
                )
                self.assertEqual(st_steer, 200)
                self.assertTrue(json.loads(raw_steer.decode("utf-8"))["injected"])

                # 跨用户（alice）尝试向 local 的运行中任务插队 → 必须返回 403 拒绝
                st_forbid, _, _ = server.handle_ai_api_path(
                    "/api/ai/steer",
                    "POST",
                    json.dumps({"command_id": cmd_id_holder["id"], "text": "恶意注入"}).encode("utf-8"),
                    current_user=self.normal_user,
                )
                self.assertEqual(st_forbid, 403)

            llm.allow_finish_first.set()
            t.join(timeout=5.0)
            self.assertFalse(t.is_alive())

            evt_types = [e["type"] for e in collected]
            self.assertIn("steer_applied", evt_types)
            self.assertIn("done", evt_types)
            self.assertEqual(len(llm.seen_messages), 2)
            # 第二轮 LLM 上下文中必须包含中途插入的补充指令
            self.assertTrue(any("顺便补充 Markdown 对比表" in str(m.get("content", "")) for m in llm.seen_messages[1]))

            saved = sess_store.get_command(cmd_id_holder["id"], "local")
            self.assertIsNotNone(saved)
            self.assertEqual(saved["status"], "done")
            self.assertEqual(len(saved["steers"]), 1)
            self.assertEqual(saved["steers"][0]["text"], "顺便补充 Markdown 对比表")
            self.assertIn("初版答复", saved["reply"])
            self.assertIn("补充对比表", saved["reply"])

    def test_sixty_concurrent_users_isolated_no_conflict(self) -> None:
        """压力验证：60 名独立用户同时并发流式对话 + 中途实时插队 + 历史隔离，全程零冲突。"""
        import time
        from concurrent.futures import ThreadPoolExecutor

        class _ConcurrentUserEchoClient:
            def stream_chat(self, *, messages, **kwargs):
                # 模拟真实异步网络延迟，让 60 个用户充分交错重叠执行
                time.sleep(0.03)
                user_msgs = [str(m.get("content") or "") for m in messages if m.get("role") == "user"]
                last_msg = user_msgs[-1] if user_msgs else ""
                yield {"choices": [{"delta": {"content": f"ECHO[{last_msg}]"}}]}

        with tempfile.TemporaryDirectory() as tmp:
            cfg_store = ai_harness.AiConfigStore(Path(tmp) / "cfg.json")
            cfg_store.update_config({"api_key": "sk-mock60users123456"})
            sess_store = ai_harness.AiSessionStore(Path(tmp) / "sess.sqlite3")
            harness = ai_harness.PowerPlanAiHarness(
                lambda: mcp_service.get_embedded_mcp_server(server),
                config_store=cfg_store,
                session_store=sess_store,
                llm_client=_ConcurrentUserEchoClient(),
            )

            user_count = 60

            def _run_one_user(uid: int) -> tuple[str, str, str]:
                uname = f"engineer_{uid:02d}"
                user_obj = {"id": uid + 10, "username": uname, "role": "user"}
                prompt = f"方案分析_{uname}"
                steer_text = f"补充校核_{uname}"
                cmd_id = ""
                done_cmd = None
                injected = False
                for evt in harness.stream_chat(message=prompt, current_user=user_obj):
                    if evt.get("type") == "command_created":
                        cmd_id = evt["command"]["id"]
                    elif evt.get("type") == "step" and not injected and cmd_id:
                        res = harness.inject_steer(command_id=cmd_id, text=steer_text, username=uname)
                        injected = bool(res.get("injected"))
                    elif evt.get("type") == "done":
                        done_cmd = evt.get("command")
                assert cmd_id, f"{uname} 未生成 command_id"
                assert done_cmd is not None and done_cmd["status"] == "done", f"{uname} 未正常结束"
                assert prompt in done_cmd["reply"], f"{uname} 答复丢失主指令"
                assert steer_text in done_cmd["reply"], f"{uname} 未消费插队指令"
                # 仅能看到自己的历史记录
                own_list = sess_store.list_commands(uname)
                assert len(own_list) == 1 and own_list[0]["id"] == cmd_id, f"{uname} 历史隔离失败"
                return uname, cmd_id, done_cmd["reply"]

            with ThreadPoolExecutor(max_workers=user_count) as pool:
                results = list(pool.map(_run_one_user, range(user_count)))

            self.assertEqual(len(results), user_count)
            # 验证全部并发结束后无残留活跃槽位
            self.assertEqual(harness.get_concurrency_status("engineer_00")["active_global"], 0)

            # 跨用户隔离抽查：engineer_00 不能查看、覆盖或删除 engineer_59 的指令
            cmd_59 = results[59][1]
            self.assertIsNone(sess_store.get_command(cmd_59, "engineer_00"))
            self.assertFalse(sess_store.delete_command(cmd_59, "engineer_00"))
            with self.assertRaises(PermissionError):
                sess_store.upsert_command(
                    command_id=cmd_59,
                    session_id="",
                    username="engineer_00",
                    prompt="越权覆盖尝试",
                )


if __name__ == "__main__":
    unittest.main()
