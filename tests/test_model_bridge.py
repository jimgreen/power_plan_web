"""规划↔运行双向模型转化引擎（model_bridge.py）与 /api/bridge/* 接口单元测试。"""

from __future__ import annotations

import io
import json
from pathlib import Path
import tempfile
import unittest
import zipfile

import config
import model_bridge
import planning_store
import server


def _sample_scheme_payload(name: str = "bridge_demo") -> dict:
    payload = planning_store.default_payload(name)
    payload["diesel_generators"][0].update({"capacity": 120, "power_upper": 120, "power_lower": 20, "cost": 50, "quantity_lower": 2, "quantity_upper": 4})
    payload["wind_turbines"][0].update({"capacity": 60, "cost": 65, "quantity_lower": 1, "quantity_upper": 6, "is_grid_forming": 1})
    payload["photovoltaics"][0].update({"capacity": 50, "cost": 30, "quantity_lower": 2, "quantity_upper": 8})
    payload["storage_pcs"][0].update({"power_capacity": 80, "cost": 20, "quantity_lower": 1, "quantity_upper": 4, "is_grid_forming": 1})
    payload["storage_battery_packs"][0].update({"battery_capacity": 200, "cost": 35, "quantity_lower": 1, "quantity_upper": 6})
    return payload


class ModelBridgeTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.ws = Path(self._tmp.name) / "ws"
        self.ws.mkdir(parents=True)
        self.store = planning_store.PlanningStore(root=self.ws)
        self._orig_store = server.PLANNING_STORE
        server.PLANNING_STORE = self.store
        config.reset_runtime_config()

        self.store.create_scheme("demo_station")
        self.store.write_scheme("demo_station", _sample_scheme_payload("demo_station"))

    def tearDown(self) -> None:
        server.PLANNING_STORE = self._orig_store
        config.reset_runtime_config()
        self._tmp.cleanup()

    def test_planning_to_operation_and_roundtrip_back_to_planning(self) -> None:
        payload = self.store.read_scheme("demo_station")
        bundle = model_bridge.planning_to_operation(payload, scheme_name="demo_station", station_name="中山示例站")

        # 1. 检查运行模型：2柴发 + 1风机 + 2光伏 + 1PCS + 1电池 = 7台运行设备
        rm = bundle["runtime_model"]
        self.assertEqual(len(rm["devices"]), 7)
        self.assertEqual(len(rm["buses"]), 3)
        self.assertEqual(bundle["summary"]["device_instance_count"], 7)

        # 2. 检查四遥点表：覆盖 YC/YX/YK/YT 且点号唯一
        pts = bundle["point_table"]
        sig_types = {p["signal_type"] for p in pts}
        self.assertEqual(sig_types, {"YC", "YX", "YK", "YT"})
        point_ids = [p["point_id"] for p in pts]
        self.assertEqual(len(point_ids), len(set(point_ids)))

        # 3. 检查矢量拓扑图与 ZIP 导出
        self.assertIn("<svg", bundle["topology_svg"])
        self.assertIn("BUS_AC_01", bundle["topology_svg"])
        self.assertIn("topo-node", bundle["topology_svg"])
        zip_bytes = model_bridge.build_operation_bundle_zip(bundle)
        with zipfile.ZipFile(io.BytesIO(zip_bytes), "r") as zf:
            names = set(zf.namelist())
            self.assertTrue({"runtime_model.json", "topology_graph.json", "topology.svg", "point_table.csv", "point_table.json"}.issubset(names))

        # 4. 逆向转化：运行模型 -> 规划基础方案，验证存量台数 100% 精确还原
        created = model_bridge.create_planning_scheme_from_operation(
            self.store,
            bundle,
            target_scheme_name="demo_from_op",
            template_scheme="demo_station",
            expansion_headroom=8,
        )
        self.assertEqual(created["scheme"], "demo_from_op")
        eq = created["existing_quantities"]
        self.assertEqual(eq["diesel_generators:0"], 2)
        self.assertEqual(eq["wind_turbines:0"], 1)
        self.assertEqual(eq["photovoltaics:0"], 2)
        self.assertEqual(eq["storage_pcs:0"], 1)
        self.assertEqual(eq["storage_battery_packs:0"], 1)

        reloaded = self.store.read_scheme("demo_from_op")
        self.assertEqual(reloaded["diesel_generators"][0]["quantity_lower"], 2)
        self.assertEqual(reloaded["diesel_generators"][0]["quantity_upper"], 10)
        self.assertTrue((self.store.scheme_dir("demo_from_op") / "operation_source.json").exists())

    def test_point_table_csv_reverse_import(self) -> None:
        payload = self.store.read_scheme("demo_station")
        bundle = model_bridge.planning_to_operation(payload, scheme_name="demo_station")
        csv_text = model_bridge.point_table_to_csv(bundle["point_table"])
        parsed_rm = model_bridge.parse_point_table_csv_to_runtime_model(csv_text, station_name="csv_site")
        self.assertEqual(len(parsed_rm["devices"]), 7)
        converted = model_bridge.operation_to_planning(parsed_rm, target_scheme_name="from_csv")
        self.assertEqual(converted["existing_quantities"]["diesel_generators:0"], 2)

    def test_bridge_http_api_and_cli_args(self) -> None:
        # POST planning-to-operation
        st, _h, body = server.handle_bridge_api_path(
            "/api/bridge/planning-to-operation",
            "POST",
            json.dumps({"scheme": "demo_station", "bundle_name": "op_v1"}).encode("utf-8"),
        )
        self.assertEqual(st, 200)
        res = json.loads(body.decode("utf-8"))
        self.assertEqual(res["bundle_name"], "op_v1")

        # GET bundles list & export formats
        st, _h, body = server.handle_bridge_api_path("/api/bridge/bundles", "GET", query="scheme=demo_station")
        self.assertEqual(st, 200)
        self.assertEqual(len(json.loads(body.decode("utf-8"))["bundles"]), 1)

        for fmt in ("json", "svg", "csv", "zip"):
            st, _h, data = server.handle_bridge_api_path(
                "/api/bridge/export",
                "GET",
                query=f"scheme=demo_station&bundle=op_v1&format={fmt}",
            )
            self.assertEqual(st, 200)
            self.assertGreater(len(data), 32)

        # POST operation-to-planning + 自动创建增量规划项目
        st, _h, body = server.handle_bridge_api_path(
            "/api/bridge/operation-to-planning",
            "POST",
            json.dumps(
                {
                    "source_scheme": "demo_station",
                    "bundle_name": "op_v1",
                    "target_scheme": "api_from_op",
                    "template_scheme": "demo_station",
                    "create_incremental_project": True,
                }
            ).encode("utf-8"),
        )
        self.assertEqual(st, 200)
        res2 = json.loads(body.decode("utf-8"))
        self.assertTrue(res2["ok"])
        self.assertIsNotNone(res2["incremental_project"])

        # CLI --workspace / --scene 参数覆盖验证
        args = model_bridge.build_arg_parser().parse_args(["-w", str(self.ws), "-s", "demo_station"])
        ws_out, sc_out = config.apply_cli_args(args)
        self.assertEqual(ws_out, self.ws.resolve())
        self.assertEqual(sc_out, "demo_station")

    def test_template_download_and_preview_import_api(self) -> None:
        st, _h, json_bytes = server.handle_bridge_api_path("/api/bridge/template", "GET", query="format=json")
        self.assertEqual(st, 200)
        sample_rm = json.loads(json_bytes.decode("utf-8"))
        self.assertGreater(len(sample_rm["devices"]), 0)

        st, _h, csv_bytes = server.handle_bridge_api_path("/api/bridge/template", "GET", query="format=csv")
        self.assertEqual(st, 200)
        self.assertIn("point_id", csv_bytes.decode("utf-8"))

        st, _h, preview_bytes = server.handle_bridge_api_path(
            "/api/bridge/preview-import",
            "POST",
            json.dumps({"runtime_model": sample_rm, "station_name": "preview_site"}).encode("utf-8"),
        )
        self.assertEqual(st, 200)
        preview = json.loads(preview_bytes.decode("utf-8"))
        self.assertTrue(preview["ok"])
        self.assertGreater(preview["conversion_report"]["total_existing_units"], 0)


if __name__ == "__main__":
    unittest.main()
