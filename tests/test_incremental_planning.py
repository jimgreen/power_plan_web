"""增量规划与多方案三维对比分析引擎（incremental_planning.py）及 /api/incremental/* 单元测试。"""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

import config
import incremental_planning
import planning_store
import server


def _make_fast_microgrid_payload(name: str = "inc_demo") -> dict:
    """构造一个物理可解、便于 24h 快速 MILP 验证的现状纯柴发微网方案。"""
    payload = planning_store.default_payload(name)
    # 构造平滑有风有光的 24h 典型日曲线（其余时段保持同样规律）
    for idx, row in enumerate(payload["time_series"]):
        h = idx % 24
        row["load"] = 100.0 + (30.0 if 8 <= h <= 20 else 0.0)
        row["wind_speed"] = 9.5 if h % 2 == 0 else 8.0
        row["solar_irradiance"] = 750.0 if 9 <= h <= 16 else 0.0
        row["temperature"] = -10.0

    # 现状系统：2 台 100kW 柴发，0 台风光储氢；允许低价扩建风光储以显著省油减碳
    payload["diesel_generators"] = [
        {
            "name": "柴发1",
            "cost": 40.0,
            "capacity": 100.0,
            "power_upper": 100.0,
            "power_lower": 10.0,
            "fuel_rate": 0.30,
            "inertia_constant_h": 3.5,
            "primary_frequency_coefficient_k": 0.4,
            "damping_coefficient_d": 0.01,
            "governor_time_constant_t": 0.6,
            "quantity_lower": 2,
            "quantity_upper": 4,
            "design_life_years": 15.0,
        }
    ]
    payload["wind_turbines"] = [
        {
            "name": "风机1",
            "cost": 2.0,
            "capacity": 50.0,
            "cut_in_wind_speed": 3.0,
            "rated_wind_speed": 11.0,
            "cut_out_wind_speed": 25.0,
            "is_grid_forming": 0,
            "quantity_lower": 0,
            "quantity_upper": 4,
            "design_life_years": 20.0,
        }
    ]
    payload["photovoltaics"] = [
        {
            "name": "光伏1",
            "cost": 1.5,
            "capacity": 50.0,
            "quantity_lower": 0,
            "quantity_upper": 4,
            "design_life_years": 20.0,
        }
    ]
    payload["storage_pcs"] = [
        {
            "name": "储能PCS1",
            "cost": 1.0,
            "power_capacity": 50.0,
            "storage_charge_efficiency": 0.95,
            "storage_discharge_efficiency": 0.95,
            "is_grid_forming": 1,
            "storage_equivalent_inertia_constant_h": 2.5,
            "storage_equivalent_primary_frequency_coefficient_k": 0.5,
            "storage_equivalent_damping_coefficient_d": 0.05,
            "quantity_lower": 0,
            "quantity_upper": 3,
            "design_life_years": 15.0,
        }
    ]
    payload["storage_battery_packs"] = [
        {
            "name": "储能电池组1",
            "cost": 1.5,
            "battery_capacity": 100.0,
            "soc_upper": 0.9,
            "soc_lower": 0.1,
            "self_discharge_rate": 0.005,
            "quantity_lower": 0,
            "quantity_upper": 3,
            "design_life_years": 10.0,
        }
    ]
    payload["hydrogen_electrolyzers"][0].update({"quantity_lower": 0, "quantity_upper": 0})
    payload["hydrogen_tanks"][0].update({"quantity_lower": 0, "quantity_upper": 0})
    payload["fuel_cells"][0].update({"quantity_lower": 0, "quantity_upper": 0})

    pp = payload["planning_parameters"][0]
    pp["diesel_price"] = 1.2  # 万元/吨
    pp["green_power_ratio_lower"] = 0.0
    pp["preferred_solver"] = "scipy"
    pp["modeling_interface"] = "native"
    pp["post_disturbance_power_balance_enabled"] = 0
    pp["frequency_security_constraint_enabled"] = 0
    return payload


class IncrementalPlanningTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.ws = Path(self._tmp.name) / "ws"
        self.ws.mkdir(parents=True)
        self.store = planning_store.PlanningStore(root=self.ws)
        self._orig_store = server.PLANNING_STORE
        server.PLANNING_STORE = self.store
        config.reset_runtime_config()

        self.store.create_scheme("existing_station")
        self.store.write_scheme("existing_station", _make_fast_microgrid_payload("existing_station"))

    def tearDown(self) -> None:
        server.PLANNING_STORE = self._orig_store
        config.reset_runtime_config()
        self._tmp.cleanup()

    def test_incremental_optimization_and_manual_variants_3d_comparison(self) -> None:
        base_info = incremental_planning.extract_baseline_devices(self.store, "existing_station")
        # 存量应识别出 2 台柴发
        dg = next(d for d in base_info["devices"] if d["id"] == "diesel_generators:0")
        self.assertEqual(dg["existing_qty"], 2)

        # 限定少量扩建上限与 24h 快速仿真窗口，开启可靠性校核（5 年蒙特卡洛）
        devices = base_info["devices"]
        for d in devices:
            if d["key"] in {"hydrogen_electrolyzers", "hydrogen_tanks", "fuel_cells"}:
                d["add_upper"] = 0
            else:
                d["add_upper"] = 2

        scenario = {
            **base_info["scenario"],
            "load_scale": 1.0,
            "green_power_ratio_lower_pct": 0.0,
            "diesel_price": 1.2,
            "carbon_factor_t_per_ton": 3.15,
            "run_reliability": True,
            "reliability_years": 5,
            "horizon_hours": 24,
        }
        proj = incremental_planning.save_project(
            self.store,
            "existing_station",
            {
                "id": "p_test",
                "name": "扩容测试项目",
                "base_scheme": "existing_station",
                "devices": devices,
                "scenario": scenario,
            },
        )

        # 1. 运行增量优化（自动先补算现状系统基准）
        opt_snap = incremental_planning.run_project_optimization(self.store, "existing_station", proj["id"])
        self.assertEqual(opt_snap["status"], "completed")
        self.assertIn("incremental_capex", opt_snap["metrics"])
        self.assertIsNotNone(opt_snap["metrics"]["reliability_pct"])

        # 2. 新建两个人工修改的增量方案并评估
        v1 = incremental_planning.upsert_variant(
            self.store,
            "existing_station",
            proj["id"],
            variant_id="man_wind",
            name="人工方案A-增配风机",
            add_quantities={"wind_turbines:0": 2},
        )
        v2 = incremental_planning.upsert_variant(
            self.store,
            "existing_station",
            proj["id"],
            variant_id="man_hybrid",
            name="人工方案B-风光储协同",
            add_quantities={"wind_turbines:0": 2, "photovoltaics:0": 1, "storage_pcs:0": 1, "storage_battery_packs:0": 1},
        )
        incremental_planning.run_project_variant_eval(self.store, "existing_station", proj["id"], v1["id"])
        incremental_planning.run_project_variant_eval(self.store, "existing_station", proj["id"], v2["id"])

        # 3. 校验三维分析结果（安全性 / 低碳性 / 经济性）与相对现状 Δ/%
        view = incremental_planning.load_full_project_view(self.store, "existing_station", proj["id"])
        analysis = view["analysis"]
        self.assertTrue(analysis["has_baseline"])
        self.assertEqual(analysis["evaluated_count"], 3)
        col_ids = [c["id"] for c in analysis["columns"]]
        self.assertEqual(col_ids, ["baseline", "optimal", "man_wind", "man_hybrid"])

        # 验证低碳性：增配风机/风光储后，CO2 排放必须明显下降且减排量 > 0
        co2_row = next(r for r in analysis["dimension_tables"]["low_carbon"] if r["key"] == "annual_co2_tons")
        base_co2 = co2_row["cells"]["baseline"]["value"]
        wind_co2 = co2_row["cells"]["man_wind"]["value"]
        self.assertLess(wind_co2, base_co2)
        self.assertTrue(co2_row["cells"]["man_wind"]["better"])
        self.assertLess(co2_row["cells"]["man_wind"]["delta"], 0)

        # 验证经济性：新增一次性投资精确等于 2 * 2.0 = 4.0 万元
        capex_row = next(r for r in analysis["dimension_tables"]["economy"] if r["key"] == "incremental_capex")
        self.assertAlmostEqual(capex_row["cells"]["man_wind"]["value"], 4.0, places=3)
        self.assertAlmostEqual(capex_row["cells"]["man_hybrid"]["value"], 2 * 2.0 + 1.5 + 1.0 + 1.5, places=3)

        # 验证三维综合评分与 CSV 导出
        for col in analysis["columns"]:
            self.assertIsNotNone(col["scores"])
            for k in ("safety", "low_carbon", "economy", "overall"):
                self.assertGreaterEqual(col["scores"][k], 0.0)
                self.assertLessEqual(col["scores"][k], 100.0)

        csv_text = incremental_planning.analysis_to_csv(analysis)
        self.assertIn("安全性", csv_text)
        self.assertIn("低碳性", csv_text)
        self.assertIn("经济性", csv_text)
        self.assertIn("人工方案B-风光储协同", csv_text)

    def test_incremental_http_api_and_cli_args(self) -> None:
        # 检查 incremental.html 页面白名单
        self.assertIn("incremental.html", server.ALLOWED_ROOT_HTML_PAGES)

        # POST 创建增量项目
        st, _h, body = server.handle_incremental_api_path(
            "/api/incremental/projects",
            "POST",
            json.dumps(
                {
                    "id": "api_inc",
                    "name": "API测试项目",
                    "base_scheme": "existing_station",
                    "scenario": {"horizon_hours": 24, "run_reliability": False},
                }
            ).encode("utf-8"),
        )
        self.assertEqual(st, 200)
        self.assertTrue(json.loads(body.decode("utf-8"))["ok"])

        # POST 同步运行现状基准
        st, _h, body = server.handle_incremental_api_path(
            "/api/incremental/run-baseline",
            "POST",
            json.dumps({"scheme": "existing_station", "project_id": "api_inc", "sync": True}).encode("utf-8"),
        )
        self.assertEqual(st, 200)
        self.assertTrue(json.loads(body.decode("utf-8"))["analysis"]["has_baseline"])

        # POST 新建人工方案并同步评估
        st, _h, _b = server.handle_incremental_api_path(
            "/api/incremental/variants",
            "POST",
            json.dumps(
                {
                    "scheme": "existing_station",
                    "project_id": "api_inc",
                    "variant_id": "v_pv",
                    "name": "加光伏1台",
                    "add_quantities": {"photovoltaics:0": 1},
                }
            ).encode("utf-8"),
        )
        self.assertEqual(st, 200)

        st, _h, body = server.handle_incremental_api_path(
            "/api/incremental/run-evaluate",
            "POST",
            json.dumps({"scheme": "existing_station", "project_id": "api_inc", "variant_id": "v_pv", "sync": True}).encode("utf-8"),
        )
        self.assertEqual(st, 200)
        data = json.loads(body.decode("utf-8"))
        self.assertEqual(data["analysis"]["evaluated_count"], 1)

        # GET 导出 CSV
        st, _h, csv_bytes = server.handle_incremental_api_path(
            "/api/incremental/export-csv",
            "GET",
            query="scheme=existing_station&project_id=api_inc",
        )
        self.assertEqual(st, 200)
        self.assertIn("加光伏1台", csv_bytes.decode("utf-8"))

        # CLI --workspace / --scene 参数验证
        args = incremental_planning.build_arg_parser().parse_args(["-w", str(self.ws), "-s", "existing_station"])
        ws_out, sc_out = config.apply_cli_args(args)
        self.assertEqual(ws_out, self.ws.resolve())
        self.assertEqual(sc_out, "existing_station")

    def test_cvxpy_fallback_smart_batch_and_variant_closed_loop(self) -> None:
        # 1. 故意把基准方案 modeling_interface 设为 cvxpy，验证无 cvxpy 环境可自动降级 native 顺利求解
        payload = self.store.read_scheme("existing_station")
        payload["planning_parameters"][0]["modeling_interface"] = "cvxpy"
        self.store.write_scheme("existing_station", payload)

        st, _h, body = server.handle_incremental_api_path(
            "/api/incremental/projects",
            "POST",
            json.dumps(
                {
                    "id": "p_opt_loop",
                    "name": "闭环效率验证",
                    "base_scheme": "existing_station",
                    "scenario": {"horizon_hours": 24, "run_reliability": False},
                }
            ).encode("utf-8"),
        )
        self.assertEqual(st, 200)
        proj_resp = json.loads(body.decode("utf-8"))
        self.assertGreaterEqual(len(proj_resp.get("presets") or []), 3)

        # 新建两个人工方案
        server.handle_incremental_api_path(
            "/api/incremental/variants",
            "POST",
            json.dumps(
                {
                    "scheme": "existing_station",
                    "project_id": "p_opt_loop",
                    "variant_id": "v1",
                    "name": "扩风机1台",
                    "add_quantities": {"wind_turbines:0": 1},
                }
            ).encode("utf-8"),
        )
        server.handle_incremental_api_path(
            "/api/incremental/variants",
            "POST",
            json.dumps(
                {
                    "scheme": "existing_station",
                    "project_id": "p_opt_loop",
                    "variant_id": "v2",
                    "name": "扩光伏2台",
                    "add_quantities": {"photovoltaics:0": 2},
                }
            ).encode("utf-8"),
        )

        # 2. 首次智能批量评估：应评估全部 2 个待算方案
        st, _h, body = server.handle_incremental_api_path(
            "/api/incremental/run-evaluate",
            "POST",
            json.dumps(
                {"scheme": "existing_station", "project_id": "p_opt_loop", "all": True, "only_stale": True, "sync": True}
            ).encode("utf-8"),
        )
        self.assertEqual(st, 200)
        r1 = json.loads(body.decode("utf-8"))
        self.assertEqual(len(r1["evaluated_variants"]), 2)
        self.assertEqual(len(r1["skipped_variants"]), 0)

        # 3. 再次智能批量评估（未修改）：应全部跳过，0 重复计算！
        st, _h, body = server.handle_incremental_api_path(
            "/api/incremental/run-evaluate",
            "POST",
            json.dumps(
                {"scheme": "existing_station", "project_id": "p_opt_loop", "all": True, "only_stale": True, "sync": True}
            ).encode("utf-8"),
        )
        self.assertEqual(st, 200)
        r2 = json.loads(body.decode("utf-8"))
        self.assertEqual(len(r2["evaluated_variants"]), 0)
        self.assertEqual(len(r2["skipped_variants"]), 2)

        # 4. 增量方案一键导出为扩建后运行模型/图形/点表（含新增角标 +2）
        st, _h, body = server.handle_incremental_api_path(
            "/api/incremental/variant-to-operation",
            "POST",
            json.dumps(
                {"scheme": "existing_station", "project_id": "p_opt_loop", "variant_id": "v2"}
            ).encode("utf-8"),
        )
        self.assertEqual(st, 200)
        op_res = json.loads(body.decode("utf-8"))
        self.assertTrue(op_res["ok"])
        self.assertIn("(+2)", op_res["topology_svg"])
        self.assertIn("topo-node-expanded", op_res["topology_svg"])

        # 5. 增量方案一键固化为独立正式规划方案
        st, _h, body = server.handle_incremental_api_path(
            "/api/incremental/variant-to-scheme",
            "POST",
            json.dumps(
                {
                    "scheme": "existing_station",
                    "project_id": "p_opt_loop",
                    "variant_id": "v2",
                    "target_scheme": "materialized_pv2",
                }
            ).encode("utf-8"),
        )
        self.assertEqual(st, 200)
        mat_res = json.loads(body.decode("utf-8"))
        self.assertEqual(mat_res["scheme"], "materialized_pv2")
        mat_payload = self.store.read_scheme("materialized_pv2")
        self.assertEqual(mat_payload["photovoltaics"][0]["quantity_lower"], 2)


if __name__ == "__main__":
    unittest.main()
