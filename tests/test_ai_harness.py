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


if __name__ == "__main__":
    unittest.main()
