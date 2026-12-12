#!/usr/bin/env python3
"""已有电力能源系统增量规划与多增量方案三维对比分析引擎（安全性 / 低碳性 / 经济性）。

核心能力：
1. 现状系统建模（Baseline）：读取已有规划方案或由运行模型转化后的基础方案，提取存量设备台数 q_exist；
2. 增量规划 MILP 求解：在 q_exist + add_lower <= q_i <= q_exist + add_upper 约束下开展联合优化，
   精准区分存量折旧与新增投资（沉没成本口径），输出扩建清单与现状对比分析；
3. 人工可修改多增量方案评估与三维对比：
   - 支持自由新增/复制/修改各方案的设备新增台数 Δq_i；
   - 基于统一 8760h 联合 MILP 调度模型 + 可选 N-1 / 序贯蒙特卡洛可靠性评估进行精确测算；
   - 计算各方案相对现状系统在安全性、低碳性、经济性三大维度的绝对值、变化量 Δ、变化率 %、
     CO2 减排量/减排率、静态投资回收期、单位减碳成本及三维归一化综合雷达得分。
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import copy
import csv
from datetime import datetime, timezone
import importlib.util
import io
import json
import math
from pathlib import Path
import re
import shutil
import threading
from typing import Any, Callable, Mapping
import uuid

import config
import estimate
import plan_optimizer
import planning_store
import reliability


SCHEMA_VERSION = "1.0"
PROJECTS_DIR_NAME = "incremental_projects"
DEFAULT_CARBON_FACTOR = 3.15  # 吨 CO2 / 吨柴油（IPCC/工程常用折算系数）

LogSink = Callable[[dict[str, Any]], None]

DEVICE_SPECS: dict[str, dict[str, str]] = {
    "diesel_generators": {"label": "柴发", "capacity_field": "capacity", "unit": "kW"},
    "wind_turbines": {"label": "风机", "capacity_field": "capacity", "unit": "kW"},
    "photovoltaics": {"label": "光伏", "capacity_field": "capacity", "unit": "kW"},
    "storage_pcs": {"label": "储能PCS", "capacity_field": "power_capacity", "unit": "kW"},
    "storage_battery_packs": {"label": "储能电池组", "capacity_field": "battery_capacity", "unit": "kWh"},
    "hydrogen_electrolyzers": {"label": "电制氢", "capacity_field": "power_capacity", "unit": "kW"},
    "hydrogen_tanks": {"label": "储氢罐", "capacity_field": "hydrogen_tank_capacity", "unit": "Nm3"},
    "fuel_cells": {"label": "燃料电池", "capacity_field": "power_capacity", "unit": "kW"},
}

# 三维对比指标定义：(dimension, key, label, unit, direction)
# direction: "higher" 表示越大越优，"lower" 表示越小越优，"neutral" 表示中性参考
COMPARISON_METRICS: list[tuple[str, str, str, str, str]] = [
    # 安全性
    ("safety", "freq_min_hz", "最低频率", "Hz", "higher"),
    ("safety", "freq_max_hz", "最高频率", "Hz", "lower"),
    ("safety", "freq_lower_margin_hz", "频率下限最小裕度", "Hz", "higher"),
    ("safety", "freq_upper_margin_hz", "频率上限最小裕度", "Hz", "higher"),
    ("safety", "freq_risk_hours", "频率安全风险小时数", "h", "lower"),
    ("safety", "max_unmet_load_kw", "最大未供负荷", "kW", "lower"),
    ("safety", "reliability_pct", "供电可靠率 (ASAI)", "%", "higher"),
    ("safety", "eens_kwh", "期望缺电量 (EENS)", "kWh/年", "lower"),
    ("safety", "lole_hours", "缺电小时 (LOLE)", "h/年", "lower"),
    ("safety", "n1_pass_rate_pct", "N-1 校核通过率", "%", "higher"),
    ("safety", "n1_max_ens_kwh", "N-1 最严峻缺电量", "kWh", "lower"),
    # 低碳性
    ("low_carbon", "green_ratio_pct", "绿电占比", "%", "higher"),
    ("low_carbon", "renewable_mwh", "新能源年发电量", "MWh", "higher"),
    ("low_carbon", "curtail_rate_pct", "新能源弃电率", "%", "lower"),
    ("low_carbon", "diesel_tons", "柴油年消耗量", "吨", "lower"),
    ("low_carbon", "annual_co2_tons", "年 CO2 排放量", "tCO2", "lower"),
    ("low_carbon", "co2_reduction_tons", "相对现状年减排量", "tCO2/年", "higher"),
    ("low_carbon", "co2_reduction_pct", "相对现状减排率", "%", "higher"),
    ("low_carbon", "carbon_intensity_g_kwh", "单位供电碳排强度", "gCO2/kWh", "lower"),
    # 经济性
    ("economy", "incremental_capex", "新增一次性总投资", "万元", "lower"),
    ("economy", "incremental_annual_construction_cost", "新增年均建设成本", "万元/年", "lower"),
    ("economy", "annual_diesel_cost", "年柴油运行成本", "万元/年", "lower"),
    ("economy", "annual_fuel_saving", "相对现状年省油节余", "万元/年", "higher"),
    ("economy", "incremental_annual_total_cost", "增量视角年综合成本", "万元/年", "lower"),
    ("economy", "full_annual_total_cost", "全口径年总成本", "万元/年", "lower"),
    ("economy", "lcoe", "综合度电成本 (LCOE)", "元/kWh", "lower"),
    ("economy", "incremental_lcoe", "增量口径度电成本", "元/kWh", "lower"),
    ("economy", "static_payback_years", "静态投资回收期", "年", "lower"),
    ("economy", "abatement_cost_yuan_tco2", "单位减碳增量成本", "元/tCO2", "lower"),
]


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _num(value: Any, default: float = 0.0) -> float:
    return estimate.numeric(value, default)


def _int_nonneg(value: Any, default: int = 0) -> int:
    return estimate.non_negative_int(value, default)


def _safe_id(value: str, prefix: str = "inc") -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_\-\u4e00-\u9fff]+", "_", str(value or "").strip()).strip("_")
    if not cleaned:
        cleaned = f"{prefix}_{uuid.uuid4().hex[:8]}"
    return cleaned[:64]


def _projects_root(store: planning_store.PlanningStore, scheme: str) -> Path:
    return store.scheme_dir(scheme) / PROJECTS_DIR_NAME


def _project_dir(store: planning_store.PlanningStore, scheme: str, project_id: str) -> Path:
    clean_scheme = planning_store.validate_scheme_name(scheme)
    clean_pid = _safe_id(project_id)
    return _projects_root(store, clean_scheme) / clean_pid


def extract_baseline_devices(
    store: planning_store.PlanningStore,
    scheme: str,
    result_filename: str = "",
) -> dict[str, Any]:
    """读取已有方案的设备清单、存量装机台数与默认工况参数。

    存量台数解析优先级：
    1. 显式指定的结果工作簿（如 opt_results.xlsx）；
    2. 方案目录下的 operation_source.json（由运行模型转化生成时自动记录）；
    3. 方案目录下默认 opt_results.xlsx；
    4. 参数工作簿中的 quantity_lower。
    """
    clean_scheme = planning_store.validate_scheme_name(scheme)
    payload = store.read_scheme(clean_scheme)
    scheme_dir = store.scheme_dir(clean_scheme)

    existing_map: dict[tuple[str, int], int] = {}
    source_desc = "parameters.xlsx"

    def apply_result_file(res_path: Path) -> bool:
        if not res_path.exists():
            return False
        try:
            rows = estimate._load_planning_result_rows(res_path)
            if not rows:
                return False
            fixed = estimate.fixed_quantity_payload(dict(payload), rows)
            for key in DEVICE_SPECS:
                for idx, row in enumerate(fixed.get(key) or []):
                    if isinstance(row, dict):
                        existing_map[(key, idx)] = _int_nonneg(row.get("quantity_lower"), 0)
            return True
        except Exception:
            return False

    resolved_result = ""
    if result_filename and str(result_filename).strip():
        candidate = scheme_dir / str(result_filename).strip()
        if apply_result_file(candidate):
            source_desc = candidate.name
            resolved_result = candidate.name

    if not existing_map:
        op_source_path = scheme_dir / "operation_source.json"
        if op_source_path.exists():
            try:
                op_meta = json.loads(op_source_path.read_text(encoding="utf-8"))
                raw_eq = op_meta.get("existing_quantities") if isinstance(op_meta.get("existing_quantities"), Mapping) else {}
                for raw_k, raw_v in raw_eq.items():
                    if ":" in str(raw_k):
                        k_part, idx_part = str(raw_k).split(":", 1)
                        if k_part in DEVICE_SPECS and idx_part.isdigit():
                            existing_map[(k_part, int(idx_part))] = _int_nonneg(raw_v, 0)
                if existing_map:
                    source_desc = "operation_source.json"
            except Exception:
                pass

    if not existing_map:
        default_opt = scheme_dir / "opt_results.xlsx"
        if apply_result_file(default_opt):
            source_desc = default_opt.name
            resolved_result = default_opt.name

    devices: list[dict[str, Any]] = []
    for key, spec in DEVICE_SPECS.items():
        cap_field = spec["capacity_field"]
        rows = payload.get(key) if isinstance(payload.get(key), list) else []
        for idx, row in enumerate(rows):
            if not isinstance(row, Mapping):
                continue
            unit_cap = round(max(0.0, _num(row.get(cap_field), 0.0)), 4)
            cost = round(max(0.0, _num(row.get("cost"), 0.0)), 4)
            life = round(max(1.0, _num(row.get("design_life_years"), 20.0)), 2)
            default_lower = _int_nonneg(row.get("quantity_lower"), 0)
            default_upper = _int_nonneg(row.get("quantity_upper"), default_lower)
            exist_qty = existing_map.get((key, idx), default_lower)
            suggested_add_upper = max(5, default_upper - exist_qty) if default_upper > exist_qty else 10
            devices.append(
                {
                    "id": f"{key}:{idx}",
                    "key": key,
                    "index": idx,
                    "device_type": spec["label"],
                    "name": str(row.get("name") or f"{spec['label']}{idx + 1}").strip(),
                    "unit": spec["unit"],
                    "unit_capacity": unit_cap,
                    "cost": cost,
                    "design_life_years": life,
                    "annual_cost": round(cost / life, 4),
                    "existing_qty": exist_qty,
                    "add_lower": 0,
                    "add_upper": int(suggested_add_upper),
                }
            )

    pp = estimate.first_row(payload.get("planning_parameters"))
    ts = payload.get("time_series") if isinstance(payload.get("time_series"), list) else []
    loads = [max(0.0, _num(r.get("load"), 0.0)) for r in ts if isinstance(r, Mapping)]
    raw_green = _num(pp.get("green_power_ratio_lower"), 0.0)
    green_pct = round(raw_green * 100.0 if raw_green <= 1.0 else raw_green, 2)

    scenario_defaults = {
        "load_scale": 1.0,
        "green_power_ratio_lower_pct": green_pct,
        "diesel_price": round(max(0.0, _num(pp.get("diesel_price"), 0.0)), 4),
        "carbon_factor_t_per_ton": DEFAULT_CARBON_FACTOR,
        "frequency_security_constraint_enabled": estimate.truthy_flag(pp.get("frequency_security_constraint_enabled"), False),
        "run_reliability": True,
        "reliability_years": 20,
        "reliability_seed": 42,
    }
    return {
        "scheme": clean_scheme,
        "result_filename": resolved_result,
        "existing_source": source_desc,
        "peak_load_kw": round(max(loads), 2) if loads else 0.0,
        "annual_load_kwh": round(sum(loads), 2) if loads else 0.0,
        "devices": devices,
        "scenario": scenario_defaults,
    }


def normalize_scenario(raw: Mapping[str, Any] | None, fallback: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """规范化增量规划工况配置。"""
    fb = dict(fallback or {})
    src = dict(raw or {})

    def pick(key: str, default: Any) -> Any:
        val = src.get(key)
        if val in (None, ""):
            return fb.get(key, default)
        return val

    load_scale = max(0.1, min(10.0, _num(pick("load_scale", 1.0), 1.0)))
    green_pct = max(0.0, min(100.0, _num(pick("green_power_ratio_lower_pct", 0.0), 0.0)))
    diesel_price = max(0.0, _num(pick("diesel_price", 0.0), 0.0))
    carbon_factor = max(0.0, _num(pick("carbon_factor_t_per_ton", DEFAULT_CARBON_FACTOR), DEFAULT_CARBON_FACTOR))
    freq_enabled = estimate.truthy_flag(pick("frequency_security_constraint_enabled", False), False)
    run_rel = estimate.truthy_flag(pick("run_reliability", True), True)
    rel_years = max(5, min(500, _int_nonneg(pick("reliability_years", 20), 20)))
    rel_seed = _int_nonneg(pick("reliability_seed", 42), 42)
    horizon_raw = pick("horizon_hours", None)
    horizon_hours = _int_nonneg(horizon_raw, 0) if horizon_raw not in (None, "") else None
    if horizon_hours is not None and horizon_hours <= 0:
        horizon_hours = None

    return {
        "load_scale": round(load_scale, 4),
        "green_power_ratio_lower_pct": round(green_pct, 2),
        "diesel_price": round(diesel_price, 4),
        "carbon_factor_t_per_ton": round(carbon_factor, 4),
        "frequency_security_constraint_enabled": bool(freq_enabled),
        "run_reliability": bool(run_rel),
        "reliability_years": rel_years,
        "reliability_seed": rel_seed,
        "horizon_hours": horizon_hours,
    }


def build_incremental_payload(
    base_payload: Mapping[str, Any],
    devices: list[dict[str, Any]],
    scenario: Mapping[str, Any],
    *,
    mode: str,
    add_quantities: Mapping[str, int] | None = None,
) -> dict[str, Any]:
    """根据增量项目配置构造可供 MILP 优化或固定评估使用的 scheme_payload。

    - mode == "baseline"：固定各设备台数为存量台数 existing_qty；
    - mode == "optimize"：设置台数下界 = existing_qty + add_lower，上界 = existing_qty + add_upper；
    - mode == "variant"：固定各设备台数为 existing_qty + add_quantities[id]。
    """
    payload = copy.deepcopy(dict(base_payload))
    sc = normalize_scenario(scenario)

    # 1. 应用工况覆盖（负荷缩放、绿电下限、柴油单价、频率安全开关）
    load_scale = sc["load_scale"]
    if abs(load_scale - 1.0) > 1e-6 and isinstance(payload.get("time_series"), list):
        for row in payload["time_series"]:
            if isinstance(row, dict):
                row["load"] = round(max(0.0, _num(row.get("load"), 0.0) * load_scale), 4)

    pp_list = payload.get("planning_parameters")
    pp = dict(estimate.first_row(pp_list))
    pp["green_power_ratio_lower"] = round(sc["green_power_ratio_lower_pct"] / 100.0, 6)
    if sc["diesel_price"] > 0:
        pp["diesel_price"] = sc["diesel_price"]
    pp["frequency_security_constraint_enabled"] = 1 if sc["frequency_security_constraint_enabled"] else 0
    # 求解器接口容错：若方案指定 cvxpy 但当前 Python 环境未安装 cvxpy，平滑回退到 native 原生接口
    raw_iface = str(pp.get("modeling_interface") or "").strip().lower()
    if raw_iface in ("", "cvxpy") and importlib.util.find_spec("cvxpy") is None:
        pp["modeling_interface"] = "native"
    payload["planning_parameters"] = [pp]

    # 2. 按设备行设置 quantity_existing / quantity_lower / quantity_upper
    dev_by_id = {str(d.get("id")): d for d in devices if isinstance(d, Mapping)}
    add_map = {str(k): _int_nonneg(v, 0) for k, v in (add_quantities or {}).items()}

    for key in DEVICE_SPECS:
        rows = payload.get(key)
        if not isinstance(rows, list):
            continue
        for idx, row in enumerate(rows):
            if not isinstance(row, dict):
                continue
            did = f"{key}:{idx}"
            cfg = dev_by_id.get(did, {})
            exist_qty = _int_nonneg(cfg.get("existing_qty"), _int_nonneg(row.get("quantity_lower"), 0))
            row["quantity_existing"] = exist_qty
            if mode == "baseline":
                row["quantity_lower"] = exist_qty
                row["quantity_upper"] = exist_qty
            elif mode == "optimize":
                add_lo = _int_nonneg(cfg.get("add_lower"), 0)
                add_hi = max(add_lo, _int_nonneg(cfg.get("add_upper"), 0))
                row["quantity_lower"] = exist_qty + add_lo
                row["quantity_upper"] = exist_qty + add_hi
            elif mode == "variant":
                add_q = add_map.get(did, 0)
                total_q = exist_qty + add_q
                row["quantity_lower"] = total_q
                row["quantity_upper"] = total_q
            else:
                raise ValueError(f"不支持的增量求解模式: {mode}")

    if mode == "baseline":
        payload["_optimization_problem_name"] = "增量规划-现状基准评估"
    elif mode == "optimize":
        payload["_optimization_problem_name"] = "增量规划-联合优化"
    else:
        payload["_optimization_problem_name"] = "增量规划-方案评估"

    return payload


def _extract_table_value(rows: list[dict[str, Any]], keyword: str, default: float | None = None) -> float | None:
    for row in rows or []:
        if not isinstance(row, Mapping):
            continue
        name = str(row.get("指标") or row.get("label") or "")
        if keyword in name:
            raw = row.get("数值") if "数值" in row else row.get("value")
            if raw in (None, ""):
                continue
            try:
                return float(str(raw).replace("%", "").replace(",", "").strip())
            except (TypeError, ValueError):
                continue
    return default


def _build_equipment_deltas(
    devices: list[dict[str, Any]],
    planning_rows: list[dict[str, Any]],
    payload: Mapping[str, Any],
    *,
    mode: str,
) -> tuple[list[dict[str, Any]], dict[str, int], dict[str, float]]:
    """整理每台设备的存量、新增、扩建后台数、新增容量与投资汇总。"""
    # 从求解返回的 planning_rows 提取最终台数，兼容按名称/索引匹配
    solved_counts: dict[tuple[str, int], int] = {}
    if planning_rows:
        fixed = estimate.fixed_quantity_payload(dict(payload), list(planning_rows))
        for key in DEVICE_SPECS:
            for idx, row in enumerate(fixed.get(key) or []):
                if isinstance(row, dict):
                    solved_counts[(key, idx)] = _int_nonneg(row.get("quantity_lower"), 0)

    deltas: list[dict[str, Any]] = []
    add_qty_map: dict[str, int] = {}
    total_inc_capex = 0.0
    total_inc_annual = 0.0
    total_exist_annual = 0.0
    added_capacity_by_type: dict[str, float] = {}

    for d in devices:
        key = str(d["key"])
        idx = int(d["index"])
        did = f"{key}:{idx}"
        exist_qty = _int_nonneg(d.get("existing_qty"), 0)
        unit_cap = max(0.0, _num(d.get("unit_capacity"), 0.0))
        cost = max(0.0, _num(d.get("cost"), 0.0))
        life = max(1.0, _num(d.get("design_life_years"), 20.0))
        annual_unit_cost = cost / life

        if mode == "baseline":
            final_qty = exist_qty
        else:
            final_qty = solved_counts.get((key, idx), exist_qty)

        add_qty = max(0, final_qty - exist_qty)
        add_qty_map[did] = add_qty
        add_cap = round(add_qty * unit_cap, 4)
        exist_cap = round(exist_qty * unit_cap, 4)
        final_cap = round(final_qty * unit_cap, 4)
        inc_capex = round(add_qty * cost, 4)
        inc_annual = round(add_qty * annual_unit_cost, 4)
        exist_annual = round(exist_qty * annual_unit_cost, 4)

        total_inc_capex += inc_capex
        total_inc_annual += inc_annual
        total_exist_annual += exist_annual
        dtype = str(d.get("device_type") or DEVICE_SPECS[key]["label"])
        added_capacity_by_type[dtype] = round(added_capacity_by_type.get(dtype, 0.0) + add_cap, 4)

        deltas.append(
            {
                "id": did,
                "key": key,
                "device_type": dtype,
                "name": str(d.get("name") or did),
                "unit": str(d.get("unit") or DEVICE_SPECS[key]["unit"]),
                "unit_capacity": unit_cap,
                "existing_qty": exist_qty,
                "add_qty": add_qty,
                "final_qty": final_qty,
                "existing_capacity": exist_cap,
                "add_capacity": add_cap,
                "final_capacity": final_cap,
                "unit_cost": cost,
                "incremental_capex": inc_capex,
                "incremental_annual_cost": inc_annual,
            }
        )

    cost_totals = {
        "incremental_capex": round(total_inc_capex, 4),
        "incremental_annual_construction_cost": round(total_inc_annual, 4),
        "existing_annualized_cost": round(total_exist_annual, 4),
        "added_capacity_by_type": added_capacity_by_type,
    }
    return deltas, add_qty_map, cost_totals


def evaluate_snapshot(
    base_payload: Mapping[str, Any],
    devices: list[dict[str, Any]],
    scenario: Mapping[str, Any],
    *,
    mode: str,
    add_quantities: Mapping[str, int] | None = None,
    log: LogSink | None = None,
) -> dict[str, Any]:
    """执行一次现状评估、增量优化或人工增量方案评估，并汇总安全性/低碳性/经济性指标。"""
    sc = normalize_scenario(scenario)
    payload = build_incremental_payload(
        base_payload,
        devices,
        sc,
        mode=mode,
        add_quantities=add_quantities,
    )
    horizon_hours = sc.get("horizon_hours")
    opt_result = plan_optimizer.run_optimization(
        payload,
        log=log,
        horizon_hours=horizon_hours,
        allow_direct_result=(mode == "optimize"),
    )

    planning_rows = opt_result.get("planning_result_rows") or []
    totals = opt_result.get("totals") or {}
    results = opt_result.get("results") or {}
    safety_table = results.get("safety_table") or []

    deltas, solved_add_map, cost_totals = _build_equipment_deltas(
        devices,
        planning_rows,
        payload,
        mode=mode,
    )

    # 提取 8760 / 窗口调度指标
    load_kwh = max(0.0, _num(totals.get("load_energy"), 0.0))
    diesel_tons = max(0.0, _num(totals.get("diesel_consumption"), 0.0))
    green_ratio_pct = round(_num(totals.get("green_power_ratio"), 0.0), 4)
    curtail_rate_pct = round(_num(totals.get("renewable_curtailed_rate"), 0.0), 4)
    renewable_kwh = max(0.0, _num(totals.get("green_generation_energy"), _num(totals.get("renewable_energy"), 0.0)))
    annual_diesel_cost = round(_num(totals.get("annual_diesel_cost"), 0.0), 4)
    full_construction_cost = round(_num(totals.get("annualized_construction_cost"), 0.0), 4)
    full_total_cost = round(full_construction_cost + annual_diesel_cost, 4)

    inc_capex = cost_totals["incremental_capex"]
    inc_annual_const = cost_totals["incremental_annual_construction_cost"]
    inc_annual_total = round(inc_annual_const + annual_diesel_cost, 4)

    lcoe = round(full_total_cost * 10000.0 / load_kwh, 6) if load_kwh > 0 else 0.0
    inc_lcoe = round(inc_annual_total * 10000.0 / load_kwh, 6) if load_kwh > 0 else 0.0

    carbon_factor = sc["carbon_factor_t_per_ton"]
    annual_co2_tons = round(diesel_tons * carbon_factor, 4)
    carbon_intensity = round((annual_co2_tons * 1_000_000.0) / load_kwh, 2) if load_kwh > 0 else 0.0

    freq_min = _extract_table_value(safety_table, "最低频率", 50.0)
    freq_max = _extract_table_value(safety_table, "最高频率", 50.0)
    freq_lo_margin = _extract_table_value(safety_table, "频率下限最小裕度", 0.0)
    freq_hi_margin = _extract_table_value(safety_table, "频率上限最小裕度", 0.0)
    freq_risk_hours = _extract_table_value(safety_table, "频率安全风险小时数", 0.0)
    max_unmet_kw = _extract_table_value(safety_table, "最大未供负荷", 0.0)

    # 可选执行快速 N-1 与序贯蒙特卡洛可靠性评估
    rel_summary: dict[str, Any] = {}
    reliability_pct: float | None = None
    eens_kwh: float | None = None
    lole_hours: float | None = None
    n1_pass_rate_pct: float | None = None
    n1_max_ens_kwh: float | None = None
    if sc["run_reliability"]:
        try:
            rel_payload = copy.deepcopy(payload)
            if horizon_hours is not None and isinstance(rel_payload.get("time_series"), list):
                rel_payload["time_series"] = rel_payload["time_series"][:horizon_hours]
            rel_out = reliability.run_reliability_assessment(
                rel_payload,
                planning_rows,
                {
                    "simulation_years": sc["reliability_years"],
                    "seed": sc["reliability_seed"],
                    "run_n_minus_one": True,
                },
            )
            mc_sum = rel_out.get("summary") if isinstance(rel_out.get("summary"), Mapping) else {}
            n1 = rel_out.get("n_minus_one") if isinstance(rel_out.get("n_minus_one"), Mapping) else {}
            n1_scenarios = n1.get("scenarios") if isinstance(n1.get("scenarios"), list) else []
            passed_cnt = 0
            max_ens = 0.0
            for item in n1_scenarios:
                if not isinstance(item, Mapping):
                    continue
                s = item.get("summary") if isinstance(item.get("summary"), Mapping) else item
                ens = _num(s.get("ens_kwh"), 0.0)
                max_ens = max(max_ens, ens)
                if ens <= 1e-6:
                    passed_cnt += 1
            if mc_sum.get("energy_supply_reliability") is not None:
                reliability_pct = round(_num(mc_sum.get("energy_supply_reliability"), 1.0) * 100.0, 4)
            if mc_sum.get("eens_kwh_per_year") is not None:
                eens_kwh = round(_num(mc_sum.get("eens_kwh_per_year"), 0.0), 4)
            if mc_sum.get("lole_hours_per_year") is not None:
                lole_hours = round(_num(mc_sum.get("lole_hours_per_year"), 0.0), 4)
            if n1_scenarios:
                n1_pass_rate_pct = round(passed_cnt / len(n1_scenarios) * 100.0, 2)
                n1_max_ens_kwh = round(max_ens, 4)
            else:
                n1_pass_rate_pct = 100.0 if n1.get("all_passed", True) else 0.0
                n1_max_ens_kwh = 0.0
            rel_summary = {
                "reliability_pct": reliability_pct,
                "eens_kwh": eens_kwh,
                "lole_hours": lole_hours,
                "n1_pass_rate_pct": n1_pass_rate_pct,
                "n1_max_ens_kwh": n1_max_ens_kwh,
                "n1_all_passed": bool(n1.get("all_passed", True)),
                "simulation_years": sc["reliability_years"],
            }
        except Exception as exc:
            rel_summary = {"error": str(exc)}

    metrics = {
        # 安全性
        "freq_min_hz": round(freq_min, 4) if freq_min is not None else None,
        "freq_max_hz": round(freq_max, 4) if freq_max is not None else None,
        "freq_lower_margin_hz": round(freq_lo_margin, 4) if freq_lo_margin is not None else None,
        "freq_upper_margin_hz": round(freq_hi_margin, 4) if freq_hi_margin is not None else None,
        "freq_risk_hours": round(freq_risk_hours, 2) if freq_risk_hours is not None else 0.0,
        "max_unmet_load_kw": round(max_unmet_kw, 4) if max_unmet_kw is not None else 0.0,
        "reliability_pct": reliability_pct,
        "eens_kwh": eens_kwh,
        "lole_hours": lole_hours,
        "n1_pass_rate_pct": n1_pass_rate_pct,
        "n1_max_ens_kwh": n1_max_ens_kwh,
        # 低碳性
        "green_ratio_pct": green_ratio_pct,
        "renewable_mwh": round(renewable_kwh / 1000.0, 4),
        "curtail_rate_pct": curtail_rate_pct,
        "diesel_tons": round(diesel_tons, 4),
        "annual_co2_tons": annual_co2_tons,
        "carbon_intensity_g_kwh": carbon_intensity,
        # 经济性
        "incremental_capex": inc_capex,
        "incremental_annual_construction_cost": inc_annual_const,
        "existing_annualized_cost": cost_totals["existing_annualized_cost"],
        "annual_diesel_cost": annual_diesel_cost,
        "incremental_annual_total_cost": inc_annual_total,
        "full_annual_total_cost": full_total_cost,
        "lcoe": lcoe,
        "incremental_lcoe": inc_lcoe,
        "load_mwh": round(load_kwh / 1000.0, 4),
    }

    return {
        "evaluated_at": _now_iso(),
        "mode": mode,
        "status": "completed",
        "metrics": metrics,
        "reliability": rel_summary,
        "add_quantities": solved_add_map,
        "equipment_deltas": deltas,
        "added_capacity_by_type": cost_totals["added_capacity_by_type"],
        "planning_result_rows": planning_rows,
        "raw_opt_result": opt_result,
    }


def strip_heavy_result(snapshot: Mapping[str, Any]) -> dict[str, Any]:
    """去除 8760 逐时大数组，生成轻量化 JSON 持久化摘要（避免项目目录膨胀）。"""
    clean = {k: v for k, v in snapshot.items() if k != "raw_opt_result"}
    return clean


def _compute_relative_metrics(
    target_metrics: Mapping[str, Any],
    base_metrics: Mapping[str, Any] | None,
    *,
    is_baseline: bool = False,
) -> dict[str, Any]:
    """基于现状基准补齐减排量、省油节余、静态回收期与减碳成本等派生增量指标。"""
    m = dict(target_metrics)
    if is_baseline or not base_metrics:
        m["co2_reduction_tons"] = 0.0
        m["co2_reduction_pct"] = 0.0
        m["annual_fuel_saving"] = 0.0
        m["static_payback_years"] = 0.0
        m["abatement_cost_yuan_tco2"] = 0.0
        return m

    base_co2 = _num(base_metrics.get("annual_co2_tons"), 0.0)
    cur_co2 = _num(m.get("annual_co2_tons"), 0.0)
    co2_red = round(base_co2 - cur_co2, 4)
    co2_red_pct = round((co2_red / base_co2) * 100.0, 2) if base_co2 > 1e-9 else 0.0

    base_diesel_cost = _num(base_metrics.get("annual_diesel_cost"), 0.0)
    cur_diesel_cost = _num(m.get("annual_diesel_cost"), 0.0)
    fuel_saving = round(base_diesel_cost - cur_diesel_cost, 4)

    inc_capex = _num(m.get("incremental_capex"), 0.0)
    if inc_capex <= 1e-9:
        payback: float | None = 0.0
    elif fuel_saving > 1e-6:
        payback = round(inc_capex / fuel_saving, 2)
    else:
        payback = None  # 无法通过省油收回

    base_inc_total = _num(base_metrics.get("incremental_annual_total_cost"), base_diesel_cost)
    cur_inc_total = _num(m.get("incremental_annual_total_cost"), cur_diesel_cost)
    net_annual_cost_delta_yuan = (cur_inc_total - base_inc_total) * 10000.0
    if co2_red > 1e-6:
        abatement_cost: float | None = round(net_annual_cost_delta_yuan / co2_red, 2)
    else:
        abatement_cost = None

    m["co2_reduction_tons"] = co2_red
    m["co2_reduction_pct"] = co2_red_pct
    m["annual_fuel_saving"] = fuel_saving
    m["static_payback_years"] = payback
    m["abatement_cost_yuan_tco2"] = abatement_cost
    return m


def _normalize_dimension_scores(evaluated_entries: list[dict[str, Any]]) -> dict[str, dict[str, float]]:
    """计算各已评估方案的安全性 / 低碳性 / 经济性三维归一化得分（0-100，用于雷达图与综合排序）。"""
    if not evaluated_entries:
        return {}

    def score_metric(values: list[float | None], direction: str) -> list[float]:
        valid = [v for v in values if v is not None and math.isfinite(v)]
        if not valid:
            return [60.0] * len(values)
        lo, hi = min(valid), max(valid)
        if abs(hi - lo) <= 1e-9:
            return [80.0 if v is not None else 60.0 for v in values]
        out: list[float] = []
        for v in values:
            if v is None or not math.isfinite(v):
                out.append(60.0)
                continue
            ratio = (v - lo) / (hi - lo)
            norm = ratio if direction == "higher" else (1.0 - ratio)
            out.append(round(30.0 + 70.0 * max(0.0, min(1.0, norm)), 1))
        return out

    # 每个维度选取最具代表性的核心指标做等权综合
    dim_specs = {
        "safety": [
            ("reliability_pct", "higher"),
            ("n1_pass_rate_pct", "higher"),
            ("freq_lower_margin_hz", "higher"),
            ("freq_risk_hours", "lower"),
            ("max_unmet_load_kw", "lower"),
        ],
        "low_carbon": [
            ("green_ratio_pct", "higher"),
            ("annual_co2_tons", "lower"),
            ("curtail_rate_pct", "lower"),
        ],
        "economy": [
            ("incremental_annual_total_cost", "lower"),
            ("lcoe", "lower"),
            ("incremental_capex", "lower"),
        ],
    }

    per_entry: dict[str, dict[str, float]] = {e["id"]: {} for e in evaluated_entries}
    for dim, specs in dim_specs.items():
        dim_accum = [0.0] * len(evaluated_entries)
        dim_cnt = 0
        for mkey, direction in specs:
            vals = [e["metrics"].get(mkey) for e in evaluated_entries]
            if not any(v is not None for v in vals):
                continue
            scores = score_metric(vals, direction)
            for i, s in enumerate(scores):
                dim_accum[i] += s
            dim_cnt += 1
        for i, e in enumerate(evaluated_entries):
            per_entry[e["id"]][dim] = round(dim_accum[i] / max(1, dim_cnt), 1)

    for eid, sc_map in per_entry.items():
        sc_map["overall"] = round((sc_map.get("safety", 60.0) + sc_map.get("low_carbon", 60.0) + sc_map.get("economy", 60.0)) / 3.0, 1)
    return per_entry


def build_project_analysis(project: Mapping[str, Any], baseline_eval: Mapping[str, Any] | None, variant_evals: Mapping[str, Mapping[str, Any]]) -> dict[str, Any]:
    """构建增量规划完整三维对比分析结果（设备增量表 + 安全/低碳/经济 Δ/% 表 + 雷达与 Pareto 数据）。"""
    base_metrics_raw = baseline_eval.get("metrics") if isinstance(baseline_eval, Mapping) else None
    base_metrics = _compute_relative_metrics(base_metrics_raw, None, is_baseline=True) if isinstance(base_metrics_raw, Mapping) else None

    columns: list[dict[str, Any]] = []
    if base_metrics is not None:
        columns.append(
            {
                "id": "baseline",
                "name": "现状系统 (基准)",
                "kind": "baseline",
                "status": "completed",
                "metrics": base_metrics,
                "add_quantities": {},
                "equipment_deltas": baseline_eval.get("equipment_deltas") or [],
                "added_capacity_by_type": {},
            }
        )

    for variant in project.get("variants") or []:
        if not isinstance(variant, Mapping):
            continue
        vid = str(variant.get("id") or "")
        ev = variant_evals.get(vid)
        ev_metrics_raw = ev.get("metrics") if isinstance(ev, Mapping) else None
        enriched = _compute_relative_metrics(ev_metrics_raw, base_metrics, is_baseline=False) if isinstance(ev_metrics_raw, Mapping) else None
        columns.append(
            {
                "id": vid,
                "name": str(variant.get("name") or vid),
                "kind": str(variant.get("kind") or "manual"),
                "status": "completed" if enriched else str(variant.get("status") or "pending"),
                "metrics": enriched,
                "add_quantities": dict(variant.get("add_quantities") or {}),
                "equipment_deltas": (ev.get("equipment_deltas") or []) if isinstance(ev, Mapping) else [],
                "added_capacity_by_type": (ev.get("added_capacity_by_type") or {}) if isinstance(ev, Mapping) else {},
                "evaluated_at": ev.get("evaluated_at") if isinstance(ev, Mapping) else None,
            }
        )

    evaluated_cols = [c for c in columns if isinstance(c.get("metrics"), Mapping)]
    radar_scores = _normalize_dimension_scores(evaluated_cols)
    for col in columns:
        col["scores"] = radar_scores.get(col["id"], None)

    # 构造三大维度对比行（每行含每个方案的绝对值、Δ、% 和改善标记）
    dimension_tables: dict[str, list[dict[str, Any]]] = {"safety": [], "low_carbon": [], "economy": []}
    for dim, mkey, label, unit, direction in COMPARISON_METRICS:
        base_val = base_metrics.get(mkey) if isinstance(base_metrics, Mapping) else None
        cells: dict[str, dict[str, Any]] = {}
        for col in columns:
            m = col.get("metrics")
            val = m.get(mkey) if isinstance(m, Mapping) else None
            delta = None
            pct = None
            better = None
            if col["id"] != "baseline" and val is not None and base_val is not None:
                delta = round(float(val) - float(base_val), 4)
                if abs(float(base_val)) > 1e-9:
                    pct = round(delta / abs(float(base_val)) * 100.0, 2)
                if abs(delta) > 1e-9:
                    better = (delta > 0) if direction == "higher" else (delta < 0)
            cells[col["id"]] = {
                "value": val,
                "delta": delta,
                "pct": pct,
                "better": better,
            }
        dimension_tables[dim].append(
            {
                "key": mkey,
                "label": label,
                "unit": unit,
                "direction": direction,
                "cells": cells,
            }
        )

    # 构造 Pareto 散点数据（经济-低碳 / 经济-安全）
    pareto_points = []
    for col in evaluated_cols:
        m = col["metrics"]
        pareto_points.append(
            {
                "id": col["id"],
                "name": col["name"],
                "kind": col["kind"],
                "incremental_capex": m.get("incremental_capex"),
                "incremental_annual_total_cost": m.get("incremental_annual_total_cost"),
                "lcoe": m.get("lcoe"),
                "green_ratio_pct": m.get("green_ratio_pct"),
                "co2_reduction_tons": m.get("co2_reduction_tons"),
                "reliability_pct": m.get("reliability_pct"),
                "freq_lower_margin_hz": m.get("freq_lower_margin_hz"),
                "scores": col.get("scores"),
            }
        )

    # 顶部紧凑指标条摘要
    inc_evaluated = [c for c in evaluated_cols if c["id"] != "baseline"]
    best_lcoe = min((c["metrics"]["lcoe"] for c in inc_evaluated if c["metrics"].get("lcoe") is not None), default=None)
    best_co2_red = max((c["metrics"]["co2_reduction_tons"] for c in inc_evaluated if c["metrics"].get("co2_reduction_tons") is not None), default=None)
    best_payback = min(
        (c["metrics"]["static_payback_years"] for c in inc_evaluated if c["metrics"].get("static_payback_years") not in (None, 0, 0.0)),
        default=None,
    )

    return {
        "schema_version": SCHEMA_VERSION,
        "project_id": project.get("id"),
        "project_name": project.get("name"),
        "base_scheme": project.get("base_scheme"),
        "has_baseline": base_metrics is not None,
        "variant_count": len(project.get("variants") or []),
        "evaluated_count": len(inc_evaluated),
        "kpi_strip": {
            "base_lcoe": base_metrics.get("lcoe") if base_metrics else None,
            "best_lcoe": best_lcoe,
            "best_co2_reduction_tons": best_co2_red,
            "best_payback_years": best_payback,
        },
        "columns": columns,
        "dimension_tables": dimension_tables,
        "pareto_points": pareto_points,
    }


def analysis_to_csv(analysis: Mapping[str, Any]) -> str:
    """将三维对比分析结果导出为标准 CSV 报表。"""
    columns = analysis.get("columns") or []
    header = ["维度", "指标", "单位"]
    for col in columns:
        cname = str(col.get("name") or col.get("id"))
        header.append(cname)
        if col.get("id") != "baseline":
            header.append(f"{cname} Δ")
            header.append(f"{cname} %")

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(header)

    dim_labels = {"safety": "安全性", "low_carbon": "低碳性", "economy": "经济性"}
    dim_tables = analysis.get("dimension_tables") or {}
    for dim_key in ("safety", "low_carbon", "economy"):
        for row in dim_tables.get(dim_key) or []:
            line = [dim_labels[dim_key], row.get("label", ""), row.get("unit", "")]
            cells = row.get("cells") or {}
            for col in columns:
                c = cells.get(col["id"]) or {}
                val = c.get("value")
                line.append("" if val is None else val)
                if col.get("id") != "baseline":
                    d = c.get("delta")
                    p = c.get("pct")
                    line.append("" if d is None else d)
                    line.append("" if p is None else f"{p}%")
            writer.writerow(line)
    return buf.getvalue()


# ==================== 项目持久化管理（CRUD） ====================

def list_projects(store: planning_store.PlanningStore, scheme: str) -> list[dict[str, Any]]:
    clean_scheme = planning_store.validate_scheme_name(scheme)
    root = _projects_root(store, clean_scheme)
    if not root.exists() or not root.is_dir():
        return []
    out: list[dict[str, Any]] = []
    for child in sorted(root.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True):
        if not child.is_dir():
            continue
        pfile = child / "project.json"
        if not pfile.exists():
            continue
        try:
            proj = json.loads(pfile.read_text(encoding="utf-8"))
            has_base = (child / "baseline_eval.json").exists()
            out.append(
                {
                    "id": proj.get("id") or child.name,
                    "name": proj.get("name") or child.name,
                    "base_scheme": clean_scheme,
                    "base_result": proj.get("base_result") or "",
                    "has_baseline": has_base,
                    "variant_count": len(proj.get("variants") or []),
                    "updated_at": proj.get("updated_at") or "",
                }
            )
        except Exception:
            continue
    return out


def save_project(store: planning_store.PlanningStore, scheme: str, project: Mapping[str, Any]) -> dict[str, Any]:
    clean_scheme = planning_store.validate_scheme_name(scheme)
    pid = _safe_id(str(project.get("id") or project.get("name") or ""), prefix="inc")
    pdir = _project_dir(store, clean_scheme, pid)
    pdir.mkdir(parents=True, exist_ok=True)
    (pdir / "variants").mkdir(parents=True, exist_ok=True)

    data = copy.deepcopy(dict(project))
    data["id"] = pid
    data["base_scheme"] = clean_scheme
    data["name"] = str(data.get("name") or pid).strip()
    now = _now_iso()
    data.setdefault("created_at", now)
    data["updated_at"] = now
    data.setdefault("variants", [])

    (pdir / "project.json").write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    return data


def load_project(store: planning_store.PlanningStore, scheme: str, project_id: str) -> dict[str, Any]:
    pdir = _project_dir(store, scheme, project_id)
    pfile = pdir / "project.json"
    if not pfile.exists():
        raise FileNotFoundError(f"增量规划项目不存在: {scheme}/{project_id}")
    return json.loads(pfile.read_text(encoding="utf-8"))


def delete_project(store: planning_store.PlanningStore, scheme: str, project_id: str) -> None:
    pdir = _project_dir(store, scheme, project_id)
    if not pdir.exists():
        raise FileNotFoundError(f"增量规划项目不存在: {scheme}/{project_id}")
    shutil.rmtree(pdir)


def save_baseline_eval(store: planning_store.PlanningStore, scheme: str, project_id: str, snapshot: Mapping[str, Any]) -> None:
    pdir = _project_dir(store, scheme, project_id)
    pdir.mkdir(parents=True, exist_ok=True)
    (pdir / "baseline_eval.json").write_text(
        json.dumps(strip_heavy_result(snapshot), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def load_baseline_eval(store: planning_store.PlanningStore, scheme: str, project_id: str) -> dict[str, Any] | None:
    path = _project_dir(store, scheme, project_id) / "baseline_eval.json"
    if not path.exists():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def save_variant_eval(
    store: planning_store.PlanningStore,
    scheme: str,
    project_id: str,
    variant_id: str,
    snapshot: Mapping[str, Any],
) -> None:
    vdir = _project_dir(store, scheme, project_id) / "variants"
    vdir.mkdir(parents=True, exist_ok=True)
    vid = _safe_id(variant_id, prefix="var")
    (vdir / f"{vid}.json").write_text(
        json.dumps(strip_heavy_result(snapshot), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def load_all_variant_evals(store: planning_store.PlanningStore, scheme: str, project_id: str) -> dict[str, dict[str, Any]]:
    vdir = _project_dir(store, scheme, project_id) / "variants"
    if not vdir.exists():
        return {}
    out: dict[str, dict[str, Any]] = {}
    for child in vdir.glob("*.json"):
        try:
            out[child.stem] = json.loads(child.read_text(encoding="utf-8"))
        except Exception:
            continue
    return out


def upsert_variant(
    store: planning_store.PlanningStore,
    scheme: str,
    project_id: str,
    *,
    variant_id: str | None = None,
    name: str,
    add_quantities: Mapping[str, int],
    kind: str = "manual",
    note: str = "",
) -> dict[str, Any]:
    """新建或更新项目中的一个增量方案（人工可修改各设备新增台数）。"""
    project = load_project(store, scheme, project_id)
    vid = _safe_id(variant_id or f"{kind}_{uuid.uuid4().hex[:6]}", prefix="var")
    clean_adds = {str(k): _int_nonneg(v, 0) for k, v in (add_quantities or {}).items()}
    variants = list(project.get("variants") or [])
    existing = next((v for v in variants if v.get("id") == vid), None)
    now = _now_iso()
    if existing is not None:
        changed = existing.get("add_quantities") != clean_adds
        existing["name"] = str(name or existing.get("name") or vid).strip()
        existing["add_quantities"] = clean_adds
        existing["kind"] = kind or existing.get("kind") or "manual"
        existing["note"] = str(note or "")
        existing["updated_at"] = now
        if changed:
            existing["status"] = "stale"
        target = existing
    else:
        target = {
            "id": vid,
            "name": str(name or vid).strip(),
            "kind": kind or "manual",
            "add_quantities": clean_adds,
            "note": str(note or ""),
            "status": "pending",
            "created_at": now,
            "updated_at": now,
        }
        variants.append(target)
    project["variants"] = variants
    save_project(store, scheme, project)
    return target


def delete_variant(store: planning_store.PlanningStore, scheme: str, project_id: str, variant_id: str) -> None:
    project = load_project(store, scheme, project_id)
    vid = _safe_id(variant_id, prefix="var")
    variants = [v for v in (project.get("variants") or []) if v.get("id") != vid]
    project["variants"] = variants
    save_project(store, scheme, project)
    vfile = _project_dir(store, scheme, project_id) / "variants" / f"{vid}.json"
    if vfile.exists():
        vfile.unlink()


def _can_reuse_existing_result_workbook(
    base_payload: Mapping[str, Any],
    devices: list[dict[str, Any]],
    scenario: Mapping[str, Any],
    result_path: Path,
) -> bool:
    """判断现状工况与存量台数是否与现成结果工作簿完全一致，一致时可毫秒级复用现状基准。"""
    if not result_path.exists():
        return False
    sc = normalize_scenario(scenario)
    if sc.get("horizon_hours") is not None:
        return False
    if abs(sc["load_scale"] - 1.0) > 1e-6:
        return False
    pp = estimate.first_row(base_payload.get("planning_parameters"))
    raw_green = _num(pp.get("green_power_ratio_lower"), 0.0)
    base_green_pct = raw_green * 100.0 if raw_green <= 1.0 else raw_green
    if abs(sc["green_power_ratio_lower_pct"] - base_green_pct) > 1e-3:
        return False
    base_diesel_price = max(0.0, _num(pp.get("diesel_price"), 0.0))
    if sc["diesel_price"] > 0 and base_diesel_price > 0 and abs(sc["diesel_price"] - base_diesel_price) > 1e-4:
        return False
    base_freq = estimate.truthy_flag(pp.get("frequency_security_constraint_enabled"), False)
    if bool(sc["frequency_security_constraint_enabled"]) != bool(base_freq):
        return False
    try:
        rows = estimate._load_planning_result_rows(result_path)
        if not rows:
            return False
        fixed = estimate.fixed_quantity_payload(dict(base_payload), rows)
        for d in devices:
            key = str(d["key"])
            idx = int(d["index"])
            krows = fixed.get(key) or []
            if idx >= len(krows):
                return False
            wb_qty = _int_nonneg(krows[idx].get("quantity_lower"), 0)
            if wb_qty != _int_nonneg(d.get("existing_qty"), 0):
                return False
        return True
    except Exception:
        return False


def try_reuse_baseline_from_workbook(
    store: planning_store.PlanningStore,
    scheme: str,
    devices: list[dict[str, Any]],
    scenario: Mapping[str, Any],
    result_filename: str = "",
    base_payload: Mapping[str, Any] | None = None,
) -> dict[str, Any] | None:
    """若现状工况未变且方案目录下已有现成结果工作簿，直接秒级提取现状基准指标。"""
    from openpyxl import load_workbook

    scheme_dir = store.scheme_dir(scheme)
    res_name = str(result_filename or "opt_results.xlsx").strip()
    result_path = scheme_dir / res_name
    payload = base_payload if base_payload is not None else store.read_scheme(scheme)
    if not _can_reuse_existing_result_workbook(payload, devices, scenario, result_path):
        return None

    sc = normalize_scenario(scenario)
    wb = load_workbook(result_path, read_only=True, data_only=True)
    try:
        def read_kv_sheet(sheet_name: str) -> list[dict[str, Any]]:
            if sheet_name not in wb.sheetnames:
                return []
            rows = list(wb[sheet_name].iter_rows(values_only=True))
            if not rows:
                return []
            headers = [str(v or "").strip() for v in rows[0]]
            out = []
            for r in rows[1:]:
                item = {headers[i]: (r[i] if i < len(r) else None) for i in range(len(headers)) if headers[i]}
                if any(v not in (None, "") for v in item.values()):
                    out.append(item)
            return out

        planning_rows = read_kv_sheet("规划结果")
        energy_rows = read_kv_sheet("供能分析")
        safety_rows = read_kv_sheet("安全评估")
    finally:
        wb.close()

    if not energy_rows:
        return None

    load_kwh = _extract_table_value(energy_rows, "负荷总电量", 0.0) or 0.0
    diesel_tons = _extract_table_value(energy_rows, "柴油消耗", 0.0) or 0.0
    green_ratio_pct = _extract_table_value(energy_rows, "绿电占比", 0.0) or 0.0
    if 0.0 < green_ratio_pct <= 1.0:
        green_ratio_pct *= 100.0
    curtail_rate_pct = _extract_table_value(energy_rows, "弃电率", 0.0) or 0.0
    if 0.0 < curtail_rate_pct <= 1.0:
        curtail_rate_pct *= 100.0
    wind_kwh = _extract_table_value(energy_rows, "风机总发电量", 0.0) or 0.0
    pv_kwh = _extract_table_value(energy_rows, "光伏总发电量", 0.0) or 0.0
    renewable_kwh = wind_kwh + pv_kwh
    annual_diesel_cost = _extract_table_value(energy_rows, "年柴油成本", 0.0) or 0.0
    full_const_cost = _extract_table_value(energy_rows, "年均建设成本", 0.0) or 0.0
    full_total_cost = _extract_table_value(energy_rows, "年总成本", full_const_cost + annual_diesel_cost) or (full_const_cost + annual_diesel_cost)
    lcoe = _extract_table_value(energy_rows, "度电成本", round(full_total_cost * 10000.0 / load_kwh, 6) if load_kwh > 0 else 0.0) or 0.0

    deltas, add_map, cost_totals = _build_equipment_deltas(devices, planning_rows, payload, mode="baseline")
    annual_co2 = round(diesel_tons * sc["carbon_factor_t_per_ton"], 4)
    carbon_intensity = round((annual_co2 * 1_000_000.0) / load_kwh, 2) if load_kwh > 0 else 0.0
    inc_lcoe = round(annual_diesel_cost * 10000.0 / load_kwh, 6) if load_kwh > 0 else 0.0

    # 尝试直接读取已有可靠性 JSON 缓存（免重复蒙特卡洛）
    reliability_pct = eens_kwh = lole_hours = n1_pass_rate_pct = n1_max_ens_kwh = None
    rel_summary: dict[str, Any] = {}
    rel_json = scheme_dir / f"{result_path.stem}_reliability.json"
    if rel_json.exists():
        try:
            stored_rel = json.loads(rel_json.read_text(encoding="utf-8"))
            mc_sum = stored_rel.get("monte_carlo", {}).get("summary", {}) if isinstance(stored_rel.get("monte_carlo"), Mapping) else stored_rel.get("summary", {})
            n1 = stored_rel.get("n_minus_1") or stored_rel.get("n_minus_one") or {}
            if isinstance(mc_sum, Mapping) and mc_sum.get("energy_supply_reliability") is not None:
                reliability_pct = round(_num(mc_sum.get("energy_supply_reliability"), 1.0) * 100.0, 4)
                eens_kwh = round(_num(mc_sum.get("eens_kwh_per_year"), 0.0), 4)
                lole_hours = round(_num(mc_sum.get("lole_hours_per_year"), 0.0), 4)
            if isinstance(n1, Mapping) and n1:
                scs = n1.get("scenarios") if isinstance(n1.get("scenarios"), list) else []
                passed = sum(1 for item in scs if _num((item.get("summary") or item).get("ens_kwh"), 0.0) <= 1e-6)
                max_ens = max((_num((item.get("summary") or item).get("ens_kwh"), 0.0) for item in scs), default=0.0)
                n1_pass_rate_pct = round(passed / len(scs) * 100.0, 2) if scs else (100.0 if n1.get("all_passed", True) else 0.0)
                n1_max_ens_kwh = round(max_ens, 4)
            rel_summary = {"reused_from": rel_json.name, "reliability_pct": reliability_pct}
        except Exception:
            pass
    elif sc["run_reliability"]:
        # 若未有现成可靠性缓存但用户勾选了可靠校核，可仅补算可靠性（无需重算 8760 MILP！）
        try:
            rel_out = reliability.run_reliability_assessment(
                payload,
                planning_rows,
                {"simulation_years": sc["reliability_years"], "seed": sc["reliability_seed"], "run_n_minus_one": True},
            )
            mc_sum = rel_out.get("summary") or {}
            n1 = rel_out.get("n_minus_one") or {}
            scs = n1.get("scenarios") or []
            passed = sum(1 for item in scs if _num((item.get("summary") or item).get("ens_kwh"), 0.0) <= 1e-6)
            max_ens = max((_num((item.get("summary") or item).get("ens_kwh"), 0.0) for item in scs), default=0.0)
            if mc_sum.get("energy_supply_reliability") is not None:
                reliability_pct = round(_num(mc_sum.get("energy_supply_reliability"), 1.0) * 100.0, 4)
                eens_kwh = round(_num(mc_sum.get("eens_kwh_per_year"), 0.0), 4)
                lole_hours = round(_num(mc_sum.get("lole_hours_per_year"), 0.0), 4)
            n1_pass_rate_pct = round(passed / len(scs) * 100.0, 2) if scs else (100.0 if n1.get("all_passed", True) else 0.0)
            n1_max_ens_kwh = round(max_ens, 4)
            rel_summary = {"reliability_pct": reliability_pct, "simulation_years": sc["reliability_years"]}
        except Exception as exc:
            rel_summary = {"error": str(exc)}

    metrics = {
        "freq_min_hz": _extract_table_value(safety_rows, "最低频率", 50.0),
        "freq_max_hz": _extract_table_value(safety_rows, "最高频率", 50.0),
        "freq_lower_margin_hz": _extract_table_value(safety_rows, "频率下限最小裕度", 0.0),
        "freq_upper_margin_hz": _extract_table_value(safety_rows, "频率上限最小裕度", 0.0),
        "freq_risk_hours": _extract_table_value(safety_rows, "频率安全风险小时数", 0.0),
        "max_unmet_load_kw": _extract_table_value(safety_rows, "最大未供负荷", 0.0),
        "reliability_pct": reliability_pct,
        "eens_kwh": eens_kwh,
        "lole_hours": lole_hours,
        "n1_pass_rate_pct": n1_pass_rate_pct,
        "n1_max_ens_kwh": n1_max_ens_kwh,
        "green_ratio_pct": round(green_ratio_pct, 4),
        "renewable_mwh": round(renewable_kwh / 1000.0, 4),
        "curtail_rate_pct": round(curtail_rate_pct, 4),
        "diesel_tons": round(diesel_tons, 4),
        "annual_co2_tons": annual_co2,
        "carbon_intensity_g_kwh": carbon_intensity,
        "incremental_capex": 0.0,
        "incremental_annual_construction_cost": 0.0,
        "existing_annualized_cost": cost_totals["existing_annualized_cost"],
        "annual_diesel_cost": round(annual_diesel_cost, 4),
        "incremental_annual_total_cost": round(annual_diesel_cost, 4),
        "full_annual_total_cost": round(full_total_cost, 4),
        "lcoe": round(lcoe, 6),
        "incremental_lcoe": inc_lcoe,
        "load_mwh": round(load_kwh / 1000.0, 4),
    }
    return {
        "evaluated_at": _now_iso(),
        "mode": "baseline",
        "reused_from": result_path.name,
        "status": "completed",
        "metrics": metrics,
        "reliability": rel_summary,
        "add_quantities": add_map,
        "equipment_deltas": deltas,
        "added_capacity_by_type": {},
        "planning_result_rows": planning_rows,
    }


def run_project_baseline(
    store: planning_store.PlanningStore,
    scheme: str,
    project_id: str,
    log: LogSink | None = None,
    *,
    force_recompute: bool = False,
    base_payload: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """执行现状系统基准评估并持久化（默认优先毫秒级复用现成结果工作簿）。"""
    project = load_project(store, scheme, project_id)
    payload = base_payload if base_payload is not None else store.read_scheme(scheme)

    if not force_recompute:
        reused = try_reuse_baseline_from_workbook(
            store,
            scheme,
            project["devices"],
            project["scenario"],
            result_filename=str(project.get("base_result") or ""),
            base_payload=payload,
        )
        if reused is not None:
            if log:
                log({"level": "ok", "message": f"工况与存量一致，已秒级复用现成基准结果 ({reused['reused_from']})", "progress": 90})
            save_baseline_eval(store, scheme, project_id, reused)
            return reused

    snap = evaluate_snapshot(
        payload,
        project["devices"],
        project["scenario"],
        mode="baseline",
        log=log,
    )
    save_baseline_eval(store, scheme, project_id, snap)
    return strip_heavy_result(snap)


def run_project_optimization(
    store: planning_store.PlanningStore,
    scheme: str,
    project_id: str,
    log: LogSink | None = None,
) -> dict[str, Any]:
    """执行增量规划 MILP 求解，并自动将最优解写入/更新为项目的“增量规划最优解”方案。"""
    project = load_project(store, scheme, project_id)
    base_payload = store.read_scheme(scheme)

    # 若尚无现状基准评估，先自动补算（优先毫秒级复用）
    if load_baseline_eval(store, scheme, project_id) is None:
        run_project_baseline(store, scheme, project_id, log=log, force_recompute=False, base_payload=base_payload)

    opt_snap = evaluate_snapshot(
        base_payload,
        project["devices"],
        project["scenario"],
        mode="optimize",
        log=log,
    )
    variant = upsert_variant(
        store,
        scheme,
        project_id,
        variant_id="optimal",
        name="增量规划最优解",
        add_quantities=opt_snap["add_quantities"],
        kind="optimal",
        note="MILP 增量联合优化最优扩建配置",
    )
    # 标记完成状态并持久化评估结果
    project = load_project(store, scheme, project_id)
    for v in project.get("variants") or []:
        if v.get("id") == variant["id"]:
            v["status"] = "completed"
    save_project(store, scheme, project)
    save_variant_eval(store, scheme, project_id, variant["id"], opt_snap)
    return strip_heavy_result(opt_snap)


def run_project_variant_eval(
    store: planning_store.PlanningStore,
    scheme: str,
    project_id: str,
    variant_id: str,
    log: LogSink | None = None,
    *,
    base_payload: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """评估指定的人工/优化增量方案并持久化结果。"""
    project = load_project(store, scheme, project_id)
    vid = _safe_id(variant_id, prefix="var")
    target = next((v for v in (project.get("variants") or []) if v.get("id") == vid), None)
    if target is None:
        raise FileNotFoundError(f"增量方案不存在: {vid}")
    payload = base_payload if base_payload is not None else store.read_scheme(scheme)

    if load_baseline_eval(store, scheme, project_id) is None:
        run_project_baseline(store, scheme, project_id, log=log, force_recompute=False, base_payload=payload)

    snap = evaluate_snapshot(
        payload,
        project["devices"],
        project["scenario"],
        mode="variant",
        add_quantities=target.get("add_quantities") or {},
        log=log,
    )
    target["status"] = "completed"
    target["updated_at"] = _now_iso()
    save_project(store, scheme, project)
    save_variant_eval(store, scheme, project_id, vid, snap)
    return strip_heavy_result(snap)


def run_project_batch_eval(
    store: planning_store.PlanningStore,
    scheme: str,
    project_id: str,
    *,
    only_stale: bool = True,
    max_workers: int = 2,
    log: LogSink | None = None,
) -> dict[str, Any]:
    """高效批量评估增量方案：仅读一次基准工作簿、默认跳过已评估未修改方案、有界并发求解。"""
    project = load_project(store, scheme, project_id)
    existing_evals = load_all_variant_evals(store, scheme, project_id)
    variants = [v for v in (project.get("variants") or []) if isinstance(v, Mapping) and v.get("id")]

    targets: list[dict[str, Any]] = []
    skipped: list[str] = []
    for v in variants:
        vid = str(v["id"])
        is_ready = v.get("status") == "completed" and vid in existing_evals
        if only_stale and is_ready:
            skipped.append(vid)
        else:
            targets.append(dict(v))

    if not targets:
        if log:
            log({"level": "ok", "message": f"全部 {len(skipped)} 个方案均为最新结果，无需重算", "progress": 100})
        return {"evaluated": [], "skipped": skipped}

    # 只读取一次 8760 Excel 工作簿，复用到全部并发任务
    base_payload = store.read_scheme(scheme)
    if load_baseline_eval(store, scheme, project_id) is None:
        run_project_baseline(store, scheme, project_id, log=log, force_recompute=False, base_payload=base_payload)

    total = len(targets)
    workers = max(1, min(int(max_workers), total))
    done_ids: list[str] = []
    save_lock = threading.Lock()

    def _eval_one(v: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        vid = str(v["id"])
        snap = evaluate_snapshot(
            base_payload,
            project["devices"],
            project["scenario"],
            mode="variant",
            add_quantities=v.get("add_quantities") or {},
            log=None,
        )
        return vid, snap

    if workers == 1:
        for idx, v in enumerate(targets, start=1):
            if log:
                log({"level": "info", "message": f"评估方案 ({idx}/{total}): {v.get('name')}", "progress": int((idx - 1) / total * 92) + 5})
            vid, snap = _eval_one(v)
            save_variant_eval(store, scheme, project_id, vid, snap)
            done_ids.append(vid)
    else:
        if log:
            log({"level": "info", "message": f"启动 {workers} 路并发评估 {total} 个增量方案（跳过 {len(skipped)} 个已评）", "progress": 8})
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futs = {pool.submit(_eval_one, v): v for v in targets}
            completed = 0
            for fut in as_completed(futs):
                v = futs[fut]
                vid, snap = fut.result()
                with save_lock:
                    save_variant_eval(store, scheme, project_id, vid, snap)
                    done_ids.append(vid)
                    completed += 1
                    if log:
                        log({"level": "info", "message": f"已完成 ({completed}/{total}): {v.get('name')}", "progress": int(completed / total * 92) + 5})

    # 统一更新项目状态
    latest_proj = load_project(store, scheme, project_id)
    now = _now_iso()
    for v in latest_proj.get("variants") or []:
        if v.get("id") in done_ids:
            v["status"] = "completed"
            v["updated_at"] = now
    save_project(store, scheme, latest_proj)
    return {"evaluated": done_ids, "skipped": skipped}


def suggest_preset_variants(devices: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """根据当前项目设备清单自动推荐 3 组典型人工扩建预设方案，减少手工试凑。"""
    def make_adds(rules: dict[str, int]) -> dict[str, int]:
        out: dict[str, int] = {}
        for d in devices:
            did = str(d.get("id"))
            key = str(d.get("key"))
            cap = _num(d.get("unit_capacity"), 0.0)
            upper = _int_nonneg(d.get("add_upper"), 0)
            want = rules.get(key, 0) if cap > 0 else 0
            out[did] = min(upper, want) if upper > 0 else want
        return out

    return [
        {
            "preset_id": "wind_pv",
            "name": "预设-增配风光扩容",
            "note": "优先扩建风电与光伏，低投资提升绿电占比",
            "add_quantities": make_adds({"wind_turbines": 2, "photovoltaics": 2}),
        },
        {
            "preset_id": "wind_pv_bess",
            "name": "预设-风光储协同",
            "note": "风光配合构网储能 PCS 与电池组，兼顾消纳与频率安全",
            "add_quantities": make_adds({"wind_turbines": 2, "photovoltaics": 2, "storage_pcs": 1, "storage_battery_packs": 2}),
        },
        {
            "preset_id": "hybrid_h2",
            "name": "预设-风光氢储深脱碳",
            "note": "叠加电解制氢、储氢与燃料电池，面向高绿电深减碳",
            "add_quantities": make_adds(
                {
                    "wind_turbines": 2,
                    "photovoltaics": 2,
                    "storage_pcs": 1,
                    "storage_battery_packs": 1,
                    "hydrogen_electrolyzers": 1,
                    "hydrogen_tanks": 1,
                    "fuel_cells": 1,
                }
            ),
        },
    ]


def materialize_variant_as_scheme(
    store: planning_store.PlanningStore,
    scheme: str,
    project_id: str,
    variant_id: str,
    *,
    target_scheme: str,
    overwrite: bool = False,
    owner_username: str | None = None,
) -> dict[str, Any]:
    """将选定增量方案（存量 + Δq + 新工况）固化保存为一个独立的正式规划方案目录。"""
    clean_target = planning_store.validate_scheme_name(target_scheme)
    target_dir = store.scheme_dir(clean_target)
    if target_dir.exists() and not overwrite:
        raise ValueError(f"目标规划方案已存在：{clean_target}")

    project = load_project(store, scheme, project_id)
    vid = _safe_id(variant_id, prefix="var")
    target_var = next((v for v in (project.get("variants") or []) if v.get("id") == vid), None)
    if target_var is None:
        raise FileNotFoundError(f"增量方案不存在: {vid}")

    base_payload = store.read_scheme(scheme)
    new_payload = build_incremental_payload(
        base_payload,
        project["devices"],
        project["scenario"],
        mode="variant",
        add_quantities=target_var.get("add_quantities") or {},
    )
    new_payload["scheme"] = clean_target

    if not target_dir.exists():
        store.create_scheme(clean_target, owner_username=owner_username)
    store.write_scheme(clean_target, new_payload)
    return {
        "scheme": clean_target,
        "source_scheme": scheme,
        "project_id": project_id,
        "variant_id": vid,
        "variant_name": target_var.get("name") or vid,
    }


def load_full_project_view(store: planning_store.PlanningStore, scheme: str, project_id: str) -> dict[str, Any]:
    """一次性返回项目完整配置与三维对比分析视图数据。"""
    project = load_project(store, scheme, project_id)
    baseline_eval = load_baseline_eval(store, scheme, project_id)
    variant_evals = load_all_variant_evals(store, scheme, project_id)
    analysis = build_project_analysis(project, baseline_eval, variant_evals)
    return {
        "project": project,
        "baseline_eval": baseline_eval,
        "variant_evals": variant_evals,
        "analysis": analysis,
        "presets": suggest_preset_variants(project.get("devices") or []),
    }


def build_arg_parser() -> argparse.ArgumentParser:
    """构建增量规划 CLI 参数解析器，支持 --workspace 与 --scene 参数覆盖。"""
    parser = argparse.ArgumentParser(description="Run incremental expansion planning and 3D comparison analysis.")
    config.add_workspace_scene_arguments(parser)
    parser.add_argument("--project", default="default_inc", help="增量规划项目 ID（默认 default_inc）")
    parser.add_argument("--result-file", default="", help="可选：作为存量设备来源的结果文件名（如 opt_results.xlsx）")
    parser.add_argument("--load-scale", type=float, default=1.0, help="负荷增长倍数（默认 1.0）")
    parser.add_argument("--horizon-hours", type=int, default=None, help="可选：仅仿真前 N 小时")
    parser.add_argument("--no-reliability", action="store_true", help="跳过蒙特卡洛可靠性评估以加快命令行运行")
    parser.add_argument("-o", "--output", type=Path, default=None, help="输出分析 JSON 路径")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    workspace, scene = config.apply_cli_args(args)
    store = planning_store.PlanningStore(root=workspace)

    base_info = extract_baseline_devices(store, scene, result_filename=args.result_file)
    scenario = dict(base_info["scenario"])
    scenario["load_scale"] = args.load_scale
    scenario["run_reliability"] = not args.no_reliability
    if args.horizon_hours is not None:
        scenario["horizon_hours"] = args.horizon_hours

    proj = save_project(
        store,
        scene,
        {
            "id": args.project,
            "name": f"{scene} 增量规划",
            "base_scheme": scene,
            "base_result": base_info["result_filename"],
            "devices": base_info["devices"],
            "scenario": scenario,
        },
    )
    run_project_optimization(store, scene, proj["id"])
    view = load_full_project_view(store, scene, proj["id"])
    out_path = args.output or (store.scheme_dir(scene) / f"incremental_{proj['id']}_analysis.json")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(view["analysis"], ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({"project_id": proj["id"], "output": str(out_path), "kpi_strip": view["analysis"]["kpi_strip"]}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
