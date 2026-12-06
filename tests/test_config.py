"""config.py 及各 CLI 入口参数覆盖行为的单元测试。"""

from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import tempfile
import unittest

from openpyxl import Workbook

import config
import estimate
import import_csv_to_mysql
import mcp_server
import plan_optimizer
import planning_store
import reliability
import server


def _load_module_from_path(name: str, path: Path):
    """按路径加载脚本模块用于测试其 CLI 参数解析器。"""
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class ConfigModuleTests(unittest.TestCase):
    """验证 config.py 的默认配置读取、路径解析与优先级规则。"""

    def setUp(self) -> None:
        self._orig_env_ws = os.environ.pop("POWER_PLAN_WORKSPACE", None)
        self._orig_env_sc = os.environ.pop("POWER_PLAN_SCENE", None)
        self._orig_store = server.PLANNING_STORE
        config.reset_runtime_config()

    def tearDown(self) -> None:
        config.reset_runtime_config()
        if self._orig_env_ws is None:
            os.environ.pop("POWER_PLAN_WORKSPACE", None)
        else:
            os.environ["POWER_PLAN_WORKSPACE"] = self._orig_env_ws
        if self._orig_env_sc is None:
            os.environ.pop("POWER_PLAN_SCENE", None)
        else:
            os.environ["POWER_PLAN_SCENE"] = self._orig_env_sc
        server.PLANNING_STORE = self._orig_store

    def test_defaults_read_from_config_module(self) -> None:
        self.assertEqual(config.get_workspace(), Path(config.WORKSPACE).resolve())
        self.assertEqual(config.get_scene(), config.SCENE)
        self.assertEqual(
            config.resolve_scene_dir(),
            (Path(config.WORKSPACE).resolve() / config.SCENE).resolve(),
        )
        self.assertEqual(
            config.resolve_scene_workbook(),
            (Path(config.WORKSPACE).resolve() / config.SCENE / "parameters.xlsx").resolve(),
        )
        self.assertEqual(
            config.as_dict(),
            {"workspace": str(Path(config.WORKSPACE).resolve()), "scene": config.SCENE},
        )

    def test_override_priority_chain(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            base = Path(tmp_dir)
            env_ws = base / "env_ws"
            cli_ws = base / "cli_ws"
            explicit_ws = base / "explicit_ws"

            # 1. 环境变量覆盖 config.py 静态默认值
            os.environ["POWER_PLAN_WORKSPACE"] = str(env_ws)
            os.environ["POWER_PLAN_SCENE"] = "env_scene"
            self.assertEqual(config.get_workspace(), env_ws.resolve())
            self.assertEqual(config.get_scene(), "env_scene")

            # 2. CLI 运行时覆盖高于环境变量
            config.apply_runtime_config(workspace=cli_ws, scene="cli_scene")
            self.assertEqual(config.get_workspace(), cli_ws.resolve())
            self.assertEqual(config.get_scene(), "cli_scene")

            # 3. 显式传参高于一切
            self.assertEqual(config.get_workspace(explicit_ws), explicit_ws.resolve())
            self.assertEqual(config.get_scene("explicit_scene"), "explicit_scene")

            # 4. 传入 None / 空字符串时保留既有优先级
            config.apply_runtime_config(workspace=None, scene="")
            self.assertEqual(config.get_workspace(), cli_ws.resolve())
            self.assertEqual(config.get_scene(), "cli_scene")

            # 5. 重置后回落环境变量，再移除环境变量则回落 config.py 默认值
            config.reset_runtime_config()
            self.assertEqual(config.get_workspace(), env_ws.resolve())
            self.assertEqual(config.get_scene(), "env_scene")

            os.environ.pop("POWER_PLAN_WORKSPACE", None)
            os.environ.pop("POWER_PLAN_SCENE", None)
            self.assertEqual(config.get_workspace(), Path(config.WORKSPACE).resolve())
            self.assertEqual(config.get_scene(), config.SCENE)

    def test_planning_store_follows_config_workspace_dynamically(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            custom_ws = Path(tmp_dir) / "custom_schemes"
            config.apply_runtime_config(workspace=custom_ws, scene="demo_scene")
            store = planning_store.PlanningStore()
            self.assertEqual(store.root, custom_ws.resolve())

            explicit_ws = Path(tmp_dir) / "explicit_schemes"
            explicit_store = planning_store.PlanningStore(root=explicit_ws)
            self.assertEqual(explicit_store.root, explicit_ws)

    def test_server_configure_runtime_updates_store_and_api(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            custom_ws = Path(tmp_dir) / "srv_ws"
            custom_ws.mkdir(parents=True, exist_ok=True)
            resolved_ws, resolved_scene = server.configure_runtime(workspace=custom_ws, scene="station_x")
            self.assertEqual(resolved_ws, custom_ws.resolve())
            self.assertEqual(resolved_scene, "station_x")
            self.assertEqual(server.PLANNING_STORE.root, custom_ws.resolve())

            status, _headers, body = server.handle_planning_api_path("/api/planning/schemes", "GET", b"")
            self.assertEqual(status, 200)
            payload = json.loads(body.decode("utf-8"))
            self.assertEqual(payload["workspace"], str(custom_ws.resolve()))
            self.assertEqual(payload["scene"], "station_x")


class EntrypointCliArgumentTests(unittest.TestCase):
    """验证所有入口程序均支持 --workspace/-w 与 --scene/-s，且未指定时回落 config.py。"""

    def setUp(self) -> None:
        self._orig_env_ws = os.environ.pop("POWER_PLAN_WORKSPACE", None)
        self._orig_env_sc = os.environ.pop("POWER_PLAN_SCENE", None)
        config.reset_runtime_config()

    def tearDown(self) -> None:
        config.reset_runtime_config()
        if self._orig_env_ws is None:
            os.environ.pop("POWER_PLAN_WORKSPACE", None)
        else:
            os.environ["POWER_PLAN_WORKSPACE"] = self._orig_env_ws
        if self._orig_env_sc is None:
            os.environ.pop("POWER_PLAN_SCENE", None)
        else:
            os.environ["POWER_PLAN_SCENE"] = self._orig_env_sc

    def test_all_entrypoints_default_and_override(self) -> None:
        manual_exports = _load_module_from_path(
            "build_manual_exports_test",
            config.PROJECT_ROOT / "scripts" / "build_manual_exports.py",
        )
        formula_assets = _load_module_from_path(
            "generate_formula_doc_assets_test",
            config.PROJECT_ROOT / "tools" / "generate_formula_doc_assets.py",
        )

        modules = [
            server,
            mcp_server,
            estimate,
            plan_optimizer,
            reliability,
            import_csv_to_mysql,
            manual_exports,
            formula_assets,
        ]

        with tempfile.TemporaryDirectory() as tmp_dir:
            custom_ws = (Path(tmp_dir) / "ws_override").resolve()
            for mod in modules:
                with self.subTest(module=mod.__name__):
                    # 1. 不带参数：回落到 config.py 默认值
                    config.reset_runtime_config()
                    args_default = mod.build_arg_parser().parse_args([])
                    ws_default, sc_default = config.apply_cli_args(args_default)
                    self.assertEqual(ws_default, Path(config.WORKSPACE).resolve())
                    self.assertEqual(sc_default, config.SCENE)

                    # 2. 长参数 --workspace / --scene 覆盖
                    config.reset_runtime_config()
                    args_long = mod.build_arg_parser().parse_args(
                        ["--workspace", str(custom_ws), "--scene", "scene_long"]
                    )
                    ws_long, sc_long = config.apply_cli_args(args_long)
                    self.assertEqual(ws_long, custom_ws)
                    self.assertEqual(sc_long, "scene_long")

                    # 3. 短参数 -w / -s 覆盖
                    config.reset_runtime_config()
                    args_short = mod.build_arg_parser().parse_args(
                        ["-w", str(custom_ws), "-s", "scene_short"]
                    )
                    ws_short, sc_short = config.apply_cli_args(args_short)
                    self.assertEqual(ws_short, custom_ws)
                    self.assertEqual(sc_short, "scene_short")

    def test_estimate_resolves_paths_for_both_new_and_legacy_cli(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            ws = Path(tmp_dir) / "ws"
            scene_dir = ws / "demo_scene"
            scene_dir.mkdir(parents=True)

            # A. 仅传 --workspace / --scene（未传位置参数）
            args = estimate.build_arg_parser().parse_args(["--workspace", str(ws), "--scene", "demo_scene"])
            wb, res_path, out_path, resolved_ws, resolved_sc = estimate.resolve_cli_paths(args)
            self.assertEqual(resolved_ws, ws.resolve())
            self.assertEqual(resolved_sc, "demo_scene")
            self.assertEqual(wb, (scene_dir / "parameters.xlsx").resolve())
            self.assertEqual(res_path, (scene_dir / "opt_results.xlsx").resolve())
            self.assertEqual(out_path, (scene_dir / "estimate_result.json").resolve())

            # 若场景目录下存在 planning_result.json，则优先读取它
            json_res = scene_dir / "planning_result.json"
            json_res.write_text("[]", encoding="utf-8")
            _, res_path_json, _, _, _ = estimate.resolve_cli_paths(args)
            self.assertEqual(res_path_json, json_res.resolve())

            # B. 兼容旧版 3 个位置参数用法
            legacy_wb = ws / "legacy_params.xlsx"
            legacy_res = ws / "legacy_result.json"
            legacy_out = ws / "legacy_out.json"
            args_legacy = estimate.build_arg_parser().parse_args([str(legacy_wb), str(legacy_res), str(legacy_out)])
            wb2, res2, out2, _, _ = estimate.resolve_cli_paths(args_legacy)
            self.assertEqual(wb2, legacy_wb)
            self.assertEqual(res2, legacy_res)
            self.assertEqual(out2, legacy_out)

    def test_estimate_load_planning_result_rows_supports_json_and_xlsx(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)

            # JSON 列表格式
            list_json = root / "list.json"
            sample_rows = [{"设备类型": "风机", "设备名称": "W1", "配置数量": 2}]
            list_json.write_text(json.dumps(sample_rows, ensure_ascii=False), encoding="utf-8")
            self.assertEqual(estimate._load_planning_result_rows(list_json), sample_rows)

            # JSON 字典包装格式
            dict_json = root / "dict.json"
            dict_json.write_text(
                json.dumps({"planning_result_rows": sample_rows}, ensure_ascii=False),
                encoding="utf-8",
            )
            self.assertEqual(estimate._load_planning_result_rows(dict_json), sample_rows)

            # XLSX 工作簿格式
            xlsx_path = root / "opt_results.xlsx"
            wb = Workbook()
            ws = wb.active
            ws.title = "规划结果"
            ws.append(["设备类型", "设备名称", "配置数量"])
            ws.append(["风机", "W1", 2])
            wb.save(xlsx_path)
            wb.close()
            self.assertEqual(estimate._load_planning_result_rows(xlsx_path), sample_rows)


if __name__ == "__main__":
    unittest.main()
