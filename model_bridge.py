#!/usr/bin/env python3
"""规划域与运行域双向模型转化引擎（模型 / 拓扑图形 / SCADA 四遥点表）。

打通规划（Planning）与运行（Operation）之间的模型与数据壁垒：
1. 规划 → 运行（planning_to_operation）：
   - 读取规划方案参数工作簿（parameters.xlsx）及可选求解结果（opt_results.xlsx / 指定台数）；
   - 生成结构化运行模型（runtime_model.json）：站场元信息、交直流/氢能母线、物理设备台账、控制参数与支路开关；
   - 生成运行一次接线与能量拓扑图定义（topology_graph.json）与标准矢量图（topology.svg）；
   - 生成标准 SCADA 四遥点表（point_table.json / point_table.csv），自动分配 IEC 104 IOA 与 Modbus 地址。
2. 运行 → 规划（operation_to_planning）：
   - 解析运行模型 JSON（或外部导入的运行模型/四遥点表 CSV）；
   - 按设备类型与技术规格聚合为规划 8 大类设备表，准确提取每类设备的存量台数 quantity_existing；
   - 自动补齐缺省造价、设计寿命与 8760 时序（支持复用模板或已有方案气象负荷数据），写入标准规划方案目录供后续增量规划与对比分析使用。
"""

from __future__ import annotations

import argparse
import copy
import csv
from datetime import datetime, timezone
import io
import json
import math
from pathlib import Path
import re
from typing import Any, Mapping
import zipfile

import config
import estimate
import planning_store


SCHEMA_VERSION = "1.0"
BRIDGE_DIR_NAME = "operation_models"

# 规划 8 大设备类别到运行域标准编码、母线归属、单位与缺省工程参数的映射
DEVICE_BRIDGE_SPECS: dict[str, dict[str, Any]] = {
    "diesel_generators": {
        "code": "DG",
        "label": "柴发",
        "en_label": "Diesel Generator",
        "bus": "BUS_AC_01",
        "medium": "ac",
        "capacity_field": "capacity",
        "unit": "kW",
        "default_cost": 45.0,
        "default_life": 15.0,
        "color": "#FB7185",
        "symbol": "generator",
        "zone": "top",
    },
    "wind_turbines": {
        "code": "WT",
        "label": "风机",
        "en_label": "Wind Turbine",
        "bus": "BUS_AC_01",
        "medium": "ac",
        "capacity_field": "capacity",
        "unit": "kW",
        "default_cost": 55.0,
        "default_life": 20.0,
        "color": "#38BDF8",
        "symbol": "wind",
        "zone": "top",
    },
    "photovoltaics": {
        "code": "PV",
        "label": "光伏",
        "en_label": "Photovoltaic",
        "bus": "BUS_DC_01",
        "medium": "dc",
        "capacity_field": "capacity",
        "unit": "kW",
        "default_cost": 25.0,
        "default_life": 25.0,
        "color": "#FBBF24",
        "symbol": "solar",
        "zone": "top",
    },
    "storage_pcs": {
        "code": "PCS",
        "label": "储能PCS",
        "en_label": "Storage PCS",
        "bus": "BUS_AC_01",
        "medium": "ac",
        "capacity_field": "power_capacity",
        "unit": "kW",
        "default_cost": 18.0,
        "default_life": 12.0,
        "color": "#34D399",
        "symbol": "converter",
        "zone": "mid",
    },
    "storage_battery_packs": {
        "code": "BAT",
        "label": "储能电池组",
        "en_label": "Battery Pack",
        "bus": "BUS_DC_01",
        "medium": "dc",
        "capacity_field": "battery_capacity",
        "unit": "kWh",
        "default_cost": 22.0,
        "default_life": 10.0,
        "color": "#2DD4BF",
        "symbol": "battery",
        "zone": "bottom",
    },
    "hydrogen_electrolyzers": {
        "code": "EL",
        "label": "电制氢",
        "en_label": "Electrolyzer",
        "bus": "BUS_H2_01",
        "medium": "h2",
        "capacity_field": "power_capacity",
        "unit": "kW",
        "default_cost": 40.0,
        "default_life": 15.0,
        "color": "#A78BFA",
        "symbol": "electrolyzer",
        "zone": "bottom",
    },
    "hydrogen_tanks": {
        "code": "HT",
        "label": "储氢罐",
        "en_label": "Hydrogen Tank",
        "bus": "BUS_H2_01",
        "medium": "h2",
        "capacity_field": "hydrogen_tank_capacity",
        "unit": "Nm3",
        "default_cost": 15.0,
        "default_life": 20.0,
        "color": "#818CF8",
        "symbol": "tank",
        "zone": "bottom",
    },
    "fuel_cells": {
        "code": "FC",
        "label": "燃料电池",
        "en_label": "Fuel Cell",
        "bus": "BUS_H2_01",
        "medium": "h2",
        "capacity_field": "power_capacity",
        "unit": "kW",
        "default_cost": 35.0,
        "default_life": 10.0,
        "color": "#C084FC",
        "symbol": "fuel_cell",
        "zone": "bottom",
    },
}

CODE_TO_PLANNING_KEY: dict[str, str] = {spec["code"]: key for key, spec in DEVICE_BRIDGE_SPECS.items()}
LABEL_TO_PLANNING_KEY: dict[str, str] = {spec["label"]: key for key, spec in DEVICE_BRIDGE_SPECS.items()}

POINT_TABLE_COLUMNS: list[str] = [
    "point_id",
    "ioa",
    "modbus_addr",
    "signal_type",
    "device_id",
    "device_type",
    "device_name",
    "signal_code",
    "signal_name",
    "unit",
    "data_type",
    "rw",
    "min_val",
    "max_val",
    "scale",
    "deadband",
    "alarm_low",
    "alarm_high",
]


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _num(value: Any, default: float = 0.0) -> float:
    return estimate.numeric(value, default)


def _int_nonneg(value: Any, default: int = 0) -> int:
    return estimate.non_negative_int(value, default)


def _bool_flag(value: Any, default: bool = False) -> bool:
    return estimate.truthy_flag(value, default)


def _safe_id_token(text: str, fallback: str = "STATION") -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_]+", "_", str(text or "").strip()).strip("_")
    return cleaned.upper()[:24] if cleaned else fallback


def _safe_bundle_name(name: str) -> str:
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", str(name or "").strip()).strip(". ")
    if not cleaned:
        raise ValueError("运行模型名称不能为空")
    return cleaned[:80]


def _resolve_device_key(raw: Any) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    if text in DEVICE_BRIDGE_SPECS:
        return text
    upper = text.upper()
    if upper in CODE_TO_PLANNING_KEY:
        return CODE_TO_PLANNING_KEY[upper]
    for label, key in LABEL_TO_PLANNING_KEY.items():
        if label in text:
            return key
    return estimate.result_row_device_key({"设备类型": text, "名称": text, "单位": ""})


def _extract_device_counts(
    scheme_payload: Mapping[str, Any],
    planning_result_rows: list[dict[str, Any]] | None = None,
    quantity_overrides: Mapping[str, int] | None = None,
) -> dict[tuple[str, int], int]:
    """解析每个规划设备行的生效装机台数。

    优先级：显式 quantity_overrides（键形如 "key:index"） > planning_result_rows >
    设备参数表中的 quantity_existing / quantity_lower / quantity_upper。
    """
    counts: dict[tuple[str, int], int] = {}
    if planning_result_rows:
        fixed = estimate.fixed_quantity_payload(dict(scheme_payload), list(planning_result_rows))
        for key in DEVICE_BRIDGE_SPECS:
            for idx, row in enumerate(fixed.get(key) or []):
                if isinstance(row, dict):
                    counts[(key, idx)] = _int_nonneg(row.get("quantity_lower"), 0)
    else:
        for key in DEVICE_BRIDGE_SPECS:
            for idx, row in enumerate(scheme_payload.get(key) or []):
                if not isinstance(row, dict):
                    continue
                if row.get("quantity_existing") not in (None, ""):
                    cnt = _int_nonneg(row.get("quantity_existing"), 0)
                else:
                    ql = _int_nonneg(row.get("quantity_lower"), 0)
                    qu = _int_nonneg(row.get("quantity_upper"), ql)
                    cnt = ql if ql > 0 else qu
                counts[(key, idx)] = cnt

    if quantity_overrides:
        for raw_k, raw_v in quantity_overrides.items():
            if ":" in str(raw_k):
                k_part, idx_part = str(raw_k).split(":", 1)
                if k_part in DEVICE_BRIDGE_SPECS and idx_part.isdigit():
                    counts[(k_part, int(idx_part))] = _int_nonneg(raw_v, 0)
    return counts


def _device_tech_params(key: str, row: Mapping[str, Any]) -> dict[str, Any]:
    """提取规划行中的核心电气/控制/经济参数，完整保留以便逆向无损还原。"""
    spec = DEVICE_BRIDGE_SPECS[key]
    cap_field = spec["capacity_field"]
    params: dict[str, Any] = {
        "rated_capacity": round(max(0.0, _num(row.get(cap_field), 0.0)), 4),
        "capacity_field": cap_field,
        "unit": spec["unit"],
        "cost": round(max(0.0, _num(row.get("cost"), spec["default_cost"])), 4),
        "design_life_years": round(max(1.0, _num(row.get("design_life_years"), spec["default_life"])), 2),
    }
    if key == "diesel_generators":
        cap = params["rated_capacity"]
        params.update(
            {
                "power_upper": round(max(0.0, _num(row.get("power_upper"), cap)), 4),
                "power_lower": round(max(0.0, _num(row.get("power_lower"), cap * 0.2)), 4),
                "fuel_rate": round(max(0.0, _num(row.get("fuel_rate"), 0.26)), 6),
                "inertia_constant_h": round(max(0.0, _num(row.get("inertia_constant_h"), 3.5)), 4),
                "primary_frequency_coefficient_k": round(
                    max(0.0, _num(row.get("primary_frequency_coefficient_k"), 0.4)), 4
                ),
                "damping_coefficient_d": round(max(0.0, _num(row.get("damping_coefficient_d"), 0.01)), 4),
                "governor_time_constant_t": round(max(0.05, _num(row.get("governor_time_constant_t"), 0.6)), 4),
            }
        )
    elif key == "wind_turbines":
        params.update(
            {
                "cut_in_wind_speed": round(max(0.0, _num(row.get("cut_in_wind_speed"), 3.0)), 3),
                "rated_wind_speed": round(max(1.0, _num(row.get("rated_wind_speed"), 12.0)), 3),
                "cut_out_wind_speed": round(max(5.0, _num(row.get("cut_out_wind_speed"), 25.0)), 3),
                "is_grid_forming": _bool_flag(row.get("is_grid_forming"), False),
            }
        )
    elif key == "storage_pcs":
        params.update(
            {
                "storage_charge_efficiency": round(min(1.0, max(0.1, _num(row.get("storage_charge_efficiency"), 0.95))), 4),
                "storage_discharge_efficiency": round(
                    min(1.0, max(0.1, _num(row.get("storage_discharge_efficiency"), 0.95))), 4
                ),
                "is_grid_forming": _bool_flag(row.get("is_grid_forming"), False),
                "storage_equivalent_inertia_constant_h": round(
                    max(0.0, _num(row.get("storage_equivalent_inertia_constant_h"), 2.5)), 4
                ),
                "storage_equivalent_primary_frequency_coefficient_k": round(
                    max(0.0, _num(row.get("storage_equivalent_primary_frequency_coefficient_k"), 0.5)), 4
                ),
                "storage_equivalent_damping_coefficient_d": round(
                    max(0.0, _num(row.get("storage_equivalent_damping_coefficient_d"), 0.05)), 4
                ),
            }
        )
    elif key == "storage_battery_packs":
        params.update(
            {
                "soc_upper": round(min(1.0, max(0.0, _num(row.get("soc_upper"), 0.9))), 4),
                "soc_lower": round(min(1.0, max(0.0, _num(row.get("soc_lower"), 0.1))), 4),
                "self_discharge_rate": round(min(0.1, max(0.0, _num(row.get("self_discharge_rate"), 0.01))), 6),
            }
        )
    elif key == "hydrogen_electrolyzers":
        params.update(
            {
                "power_lower": round(max(0.0, _num(row.get("power_lower"), 0.0)), 4),
                "electric_to_hydrogen_efficiency": round(
                    max(0.01, _num(row.get("electric_to_hydrogen_efficiency"), 0.2)), 6
                ),
            }
        )
    elif key == "hydrogen_tanks":
        params.update(
            {
                "soc_upper": round(min(1.0, max(0.0, _num(row.get("soc_upper"), 0.85))), 4),
                "soc_lower": round(min(1.0, max(0.0, _num(row.get("soc_lower"), 0.15))), 4),
                "self_discharge_rate": round(min(0.1, max(0.0, _num(row.get("self_discharge_rate"), 0.001))), 6),
            }
        )
    elif key == "fuel_cells":
        params.update(
            {
                "hydrogen_to_electric_efficiency": round(
                    max(0.01, _num(row.get("hydrogen_to_electric_efficiency"), 1.6)), 6
                ),
            }
        )
    return params


def build_point_table(runtime_model: Mapping[str, Any]) -> list[dict[str, Any]]:
    """根据运行模型生成标准 SCADA 四遥点表（YC 遥测 / YX 遥信 / YK 遥控 / YT 遥调）。"""
    station = runtime_model.get("station") if isinstance(runtime_model.get("station"), Mapping) else {}
    station_code = _safe_id_token(str(station.get("code") or station.get("name") or "STATION"))
    nominal_hz = _num(station.get("nominal_frequency_hz"), 50.0)
    peak_load = max(100.0, _num(station.get("peak_load_kw"), 500.0))

    points: list[dict[str, Any]] = []
    # IEC 104 IOA 分区与 Modbus 寄存器分区（工程标准惯例）
    ioa_cursor = {"YC": 16385, "YX": 1, "YK": 24577, "YT": 28673}
    mb_cursor = {"YC": 30001, "YX": 10001, "YK": 1, "YT": 40001}

    def add_point(
        *,
        signal_type: str,
        device_id: str,
        device_type: str,
        device_name: str,
        signal_code: str,
        signal_name: str,
        unit: str = "",
        data_type: str = "FLOAT32",
        rw: str = "R",
        min_val: float | str = "",
        max_val: float | str = "",
        scale: float = 1.0,
        deadband: float | str = "",
        alarm_low: float | str = "",
        alarm_high: float | str = "",
    ) -> str:
        ioa = ioa_cursor[signal_type]
        ioa_cursor[signal_type] += 1
        mb = mb_cursor[signal_type]
        mb_cursor[signal_type] += 2 if data_type == "FLOAT32" else 1
        pid = f"{station_code}.{device_id}.{signal_code}"
        points.append(
            {
                "point_id": pid,
                "ioa": ioa,
                "modbus_addr": mb,
                "signal_type": signal_type,
                "device_id": device_id,
                "device_type": device_type,
                "device_name": device_name,
                "signal_code": signal_code,
                "signal_name": signal_name,
                "unit": unit,
                "data_type": data_type,
                "rw": rw,
                "min_val": min_val,
                "max_val": max_val,
                "scale": scale,
                "deadband": deadband,
                "alarm_low": alarm_low,
                "alarm_high": alarm_high,
            }
        )
        return pid

    # 1. 站级母线与环境气象测点
    add_point(
        signal_type="YC",
        device_id="BUS_AC_01",
        device_type="交流母线",
        device_name="交流主母线",
        signal_code="FREQ",
        signal_name="交流母线频率",
        unit="Hz",
        min_val=45.0,
        max_val=55.0,
        deadband=0.01,
        alarm_low=round(nominal_hz - 0.5, 2),
        alarm_high=round(nominal_hz + 0.5, 2),
    )
    add_point(
        signal_type="YC",
        device_id="BUS_AC_01",
        device_type="交流母线",
        device_name="交流主母线",
        signal_code="U_AB",
        signal_name="交流母线线电压",
        unit="V",
        min_val=0.0,
        max_val=460.0,
        deadband=0.5,
        alarm_low=360.0,
        alarm_high=420.0,
    )
    add_point(
        signal_type="YC",
        device_id="LOAD_01",
        device_type="站用负荷",
        device_name="综合用电负荷",
        signal_code="P_LOAD",
        signal_name="全站有功总负荷",
        unit="kW",
        min_val=0.0,
        max_val=round(peak_load * 1.3, 2),
        deadband=0.5,
        alarm_high=round(peak_load * 1.1, 2),
    )
    add_point(
        signal_type="YC",
        device_id="METEO_01",
        device_type="气象站",
        device_name="场站气象监测",
        signal_code="WIND_SPD",
        signal_name="实时风速",
        unit="m/s",
        min_val=0.0,
        max_val=50.0,
        deadband=0.1,
        alarm_high=25.0,
    )
    add_point(
        signal_type="YC",
        device_id="METEO_01",
        device_type="气象站",
        device_name="场站气象监测",
        signal_code="SOLAR_IRR",
        signal_name="太阳总辐照度",
        unit="W/m2",
        min_val=0.0,
        max_val=1400.0,
        deadband=2.0,
    )
    add_point(
        signal_type="YC",
        device_id="METEO_01",
        device_type="气象站",
        device_name="场站气象监测",
        signal_code="AMB_TEMP",
        signal_name="环境温度",
        unit="℃",
        min_val=-60.0,
        max_val=40.0,
        deadband=0.2,
    )
    add_point(
        signal_type="YX",
        device_id="BUS_AC_01",
        device_type="交流母线",
        device_name="交流主母线",
        signal_code="FREQ_ALM",
        signal_name="频率越限告警",
        data_type="BOOL",
        min_val=0,
        max_val=1,
    )
    add_point(
        signal_type="YX",
        device_id="BUS_AC_01",
        device_type="交流母线",
        device_name="交流主母线",
        signal_code="ISLAND_MODE",
        signal_name="孤岛运行状态",
        data_type="BOOL",
        min_val=0,
        max_val=1,
    )

    # 2. 按运行设备实例逐台生成完整四遥点表
    for dev in runtime_model.get("devices") or []:
        if not isinstance(dev, Mapping):
            continue
        dev_id = str(dev.get("device_id") or "")
        pkey = str(dev.get("planning_key") or "")
        dtype_label = str(dev.get("device_type") or DEVICE_BRIDGE_SPECS.get(pkey, {}).get("label") or pkey)
        dname = str(dev.get("name") or dev_id)
        params = dev.get("params") if isinstance(dev.get("params"), Mapping) else {}
        rated = max(0.0, _num(params.get("rated_capacity"), 0.0))

        # 公共遥信：运行状态 / 断路器状态 / 故障告警
        add_point(
            signal_type="YX",
            device_id=dev_id,
            device_type=dtype_label,
            device_name=dname,
            signal_code="RUN_STATE",
            signal_name=f"{dname}运行状态",
            data_type="BOOL",
            min_val=0,
            max_val=1,
        )
        add_point(
            signal_type="YX",
            device_id=dev_id,
            device_type=dtype_label,
            device_name=dname,
            signal_code="CB_STATE",
            signal_name=f"{dname}并网开关合位",
            data_type="BOOL",
            min_val=0,
            max_val=1,
        )
        add_point(
            signal_type="YX",
            device_id=dev_id,
            device_type=dtype_label,
            device_name=dname,
            signal_code="FAULT_ALM",
            signal_name=f"{dname}综合故障告警",
            data_type="BOOL",
            min_val=0,
            max_val=1,
        )

        if pkey == "diesel_generators":
            p_max = max(rated, _num(params.get("power_upper"), rated))
            p_min = _num(params.get("power_lower"), 0.0)
            add_point(
                signal_type="YC",
                device_id=dev_id,
                device_type=dtype_label,
                device_name=dname,
                signal_code="P_ACT",
                signal_name=f"{dname}有功功率",
                unit="kW",
                min_val=0.0,
                max_val=round(p_max * 1.1, 2),
                deadband=0.5,
                alarm_low=round(p_min, 2) if p_min > 0 else "",
                alarm_high=round(p_max, 2),
            )
            add_point(
                signal_type="YC",
                device_id=dev_id,
                device_type=dtype_label,
                device_name=dname,
                signal_code="FUEL_FLOW",
                signal_name=f"{dname}瞬时油耗率",
                unit="kg/h",
                min_val=0.0,
                max_val=round(p_max * max(0.2, _num(params.get("fuel_rate"), 0.26)) * 1.2, 2),
                deadband=0.1,
            )
            add_point(
                signal_type="YK",
                device_id=dev_id,
                device_type=dtype_label,
                device_name=dname,
                signal_code="START_STOP",
                signal_name=f"{dname}启停遥控",
                data_type="BOOL",
                rw="W",
                min_val=0,
                max_val=1,
            )
            add_point(
                signal_type="YT",
                device_id=dev_id,
                device_type=dtype_label,
                device_name=dname,
                signal_code="P_SET",
                signal_name=f"{dname}有功功率设定",
                unit="kW",
                rw="RW",
                min_val=round(p_min, 2),
                max_val=round(p_max, 2),
            )
        elif pkey in {"wind_turbines", "photovoltaics"}:
            add_point(
                signal_type="YC",
                device_id=dev_id,
                device_type=dtype_label,
                device_name=dname,
                signal_code="P_ACT",
                signal_name=f"{dname}实际有功出力",
                unit="kW",
                min_val=0.0,
                max_val=round(rated * 1.1, 2),
                deadband=0.2,
                alarm_high=round(rated * 1.05, 2),
            )
            add_point(
                signal_type="YC",
                device_id=dev_id,
                device_type=dtype_label,
                device_name=dname,
                signal_code="P_AVAIL",
                signal_name=f"{dname}理论可发功率",
                unit="kW",
                min_val=0.0,
                max_val=round(rated * 1.1, 2),
                deadband=0.2,
            )
            add_point(
                signal_type="YK",
                device_id=dev_id,
                device_type=dtype_label,
                device_name=dname,
                signal_code="GRID_CMD",
                signal_name=f"{dname}并脱网遥控",
                data_type="BOOL",
                rw="W",
                min_val=0,
                max_val=1,
            )
            add_point(
                signal_type="YT",
                device_id=dev_id,
                device_type=dtype_label,
                device_name=dname,
                signal_code="P_LIMIT",
                signal_name=f"{dname}有功限电设定",
                unit="kW",
                rw="RW",
                min_val=0.0,
                max_val=round(rated, 2),
            )
        elif pkey == "storage_pcs":
            add_point(
                signal_type="YC",
                device_id=dev_id,
                device_type=dtype_label,
                device_name=dname,
                signal_code="P_ACT",
                signal_name=f"{dname}充放电有功功率",
                unit="kW",
                min_val=round(-rated * 1.1, 2),
                max_val=round(rated * 1.1, 2),
                deadband=0.2,
                alarm_low=round(-rated, 2),
                alarm_high=round(rated, 2),
            )
            add_point(
                signal_type="YX",
                device_id=dev_id,
                device_type=dtype_label,
                device_name=dname,
                signal_code="GFM_MODE",
                signal_name=f"{dname}构网运行模式",
                data_type="BOOL",
                min_val=0,
                max_val=1,
            )
            add_point(
                signal_type="YK",
                device_id=dev_id,
                device_type=dtype_label,
                device_name=dname,
                signal_code="START_STOP",
                signal_name=f"{dname}启停遥控",
                data_type="BOOL",
                rw="W",
                min_val=0,
                max_val=1,
            )
            add_point(
                signal_type="YT",
                device_id=dev_id,
                device_type=dtype_label,
                device_name=dname,
                signal_code="P_SET",
                signal_name=f"{dname}充放电功率设定",
                unit="kW",
                rw="RW",
                min_val=round(-rated, 2),
                max_val=round(rated, 2),
            )
        elif pkey == "storage_battery_packs":
            soc_lo = round(_num(params.get("soc_lower"), 0.1) * 100.0, 2)
            soc_hi = round(_num(params.get("soc_upper"), 0.9) * 100.0, 2)
            add_point(
                signal_type="YC",
                device_id=dev_id,
                device_type=dtype_label,
                device_name=dname,
                signal_code="SOC",
                signal_name=f"{dname}荷电状态SOC",
                unit="%",
                min_val=0.0,
                max_val=100.0,
                deadband=0.2,
                alarm_low=soc_lo,
                alarm_high=soc_hi,
            )
            add_point(
                signal_type="YC",
                device_id=dev_id,
                device_type=dtype_label,
                device_name=dname,
                signal_code="ENERGY_REM",
                signal_name=f"{dname}剩余可用电量",
                unit="kWh",
                min_val=0.0,
                max_val=round(rated, 2),
                deadband=0.5,
            )
            add_point(
                signal_type="YC",
                device_id=dev_id,
                device_type=dtype_label,
                device_name=dname,
                signal_code="CELL_TEMP",
                signal_name=f"{dname}电芯温度",
                unit="℃",
                min_val=-40.0,
                max_val=70.0,
                deadband=0.5,
                alarm_low=-15.0,
                alarm_high=50.0,
            )
        elif pkey == "hydrogen_electrolyzers":
            add_point(
                signal_type="YC",
                device_id=dev_id,
                device_type=dtype_label,
                device_name=dname,
                signal_code="P_ACT",
                signal_name=f"{dname}制氢输入功率",
                unit="kW",
                min_val=0.0,
                max_val=round(rated * 1.1, 2),
                deadband=0.2,
            )
            add_point(
                signal_type="YC",
                device_id=dev_id,
                device_type=dtype_label,
                device_name=dname,
                signal_code="H2_FLOW",
                signal_name=f"{dname}瞬时产氢流量",
                unit="Nm3/h",
                min_val=0.0,
                max_val=round(rated * max(0.1, _num(params.get("electric_to_hydrogen_efficiency"), 0.2)) * 1.2, 2),
                deadband=0.1,
            )
            add_point(
                signal_type="YK",
                device_id=dev_id,
                device_type=dtype_label,
                device_name=dname,
                signal_code="START_STOP",
                signal_name=f"{dname}制氢启停遥控",
                data_type="BOOL",
                rw="W",
                min_val=0,
                max_val=1,
            )
            add_point(
                signal_type="YT",
                device_id=dev_id,
                device_type=dtype_label,
                device_name=dname,
                signal_code="P_SET",
                signal_name=f"{dname}制氢功率设定",
                unit="kW",
                rw="RW",
                min_val=round(_num(params.get("power_lower"), 0.0), 2),
                max_val=round(rated, 2),
            )
        elif pkey == "hydrogen_tanks":
            soc_lo = round(_num(params.get("soc_lower"), 0.15) * 100.0, 2)
            soc_hi = round(_num(params.get("soc_upper"), 0.85) * 100.0, 2)
            add_point(
                signal_type="YC",
                device_id=dev_id,
                device_type=dtype_label,
                device_name=dname,
                signal_code="H2_LEVEL",
                signal_name=f"{dname}储氢量",
                unit="Nm3",
                min_val=0.0,
                max_val=round(rated, 2),
                deadband=0.5,
                alarm_low=round(rated * soc_lo / 100.0, 2),
                alarm_high=round(rated * soc_hi / 100.0, 2),
            )
            add_point(
                signal_type="YC",
                device_id=dev_id,
                device_type=dtype_label,
                device_name=dname,
                signal_code="H2_SOC",
                signal_name=f"{dname}储氢比例",
                unit="%",
                min_val=0.0,
                max_val=100.0,
                deadband=0.2,
                alarm_low=soc_lo,
                alarm_high=soc_hi,
            )
        elif pkey == "fuel_cells":
            add_point(
                signal_type="YC",
                device_id=dev_id,
                device_type=dtype_label,
                device_name=dname,
                signal_code="P_ACT",
                signal_name=f"{dname}燃料电池发电功率",
                unit="kW",
                min_val=0.0,
                max_val=round(rated * 1.1, 2),
                deadband=0.2,
            )
            add_point(
                signal_type="YK",
                device_id=dev_id,
                device_type=dtype_label,
                device_name=dname,
                signal_code="START_STOP",
                signal_name=f"{dname}发电启停遥控",
                data_type="BOOL",
                rw="W",
                min_val=0,
                max_val=1,
            )
            add_point(
                signal_type="YT",
                device_id=dev_id,
                device_type=dtype_label,
                device_name=dname,
                signal_code="P_SET",
                signal_name=f"{dname}发电功率设定",
                unit="kW",
                rw="RW",
                min_val=0.0,
                max_val=round(rated, 2),
            )

    return points


def build_topology_graph(
    runtime_model: Mapping[str, Any],
    point_table: list[dict[str, Any]],
    existing_quantities: Mapping[str, int] | None = None,
) -> dict[str, Any]:
    """根据运行模型生成标准一次接线与能量拓扑图结构（topology_graph.json）。"""
    width = 1120
    height = 560
    station = runtime_model.get("station") if isinstance(runtime_model.get("station"), Mapping) else {}
    station_name = str(station.get("name") or "微网电站")
    exist_map = {str(k): _int_nonneg(v, 0) for k, v in (existing_quantities or {}).items()}

    # 汇总每个设备对应的首选遥测与开关遥信点号
    point_by_dev: dict[str, dict[str, str]] = {}
    for pt in point_table:
        did = str(pt.get("device_id") or "")
        code = str(pt.get("signal_code") or "")
        slot = point_by_dev.setdefault(did, {})
        if code in {"P_ACT", "SOC", "H2_LEVEL", "P_LOAD", "FREQ"} and "primary_yc" not in slot:
            slot["primary_yc"] = str(pt.get("point_id") or "")
        if code == "CB_STATE":
            slot["cb_yx"] = str(pt.get("point_id") or "")
        if code == "RUN_STATE":
            slot["run_yx"] = str(pt.get("point_id") or "")

    # 按规划规格分组，兼顾大台数可读性（同规格型号合并为一个带 ×N 角标的运行单元节点，同时附带全部物理机号）
    groups: list[dict[str, Any]] = []
    group_map: dict[tuple[str, str], dict[str, Any]] = {}
    for dev in runtime_model.get("devices") or []:
        if not isinstance(dev, Mapping):
            continue
        pkey = str(dev.get("planning_key") or "")
        spec_key = str(dev.get("spec_group") or dev.get("name") or dev.get("device_id") or "")
        gkey = (pkey, spec_key)
        if gkey not in group_map:
            meta = DEVICE_BRIDGE_SPECS.get(pkey, {})
            params = dev.get("params") if isinstance(dev.get("params"), Mapping) else {}
            item = {
                "id": f"NODE_{meta.get('code', 'DEV')}_{len(groups) + 1:02d}",
                "planning_key": pkey,
                "spec_group": spec_key,
                "device_type": meta.get("label", pkey),
                "code": meta.get("code", "DEV"),
                "label": str(dev.get("spec_name") or dev.get("name") or spec_key),
                "bus_id": str(dev.get("bus_id") or meta.get("bus") or "BUS_AC_01"),
                "medium": str(meta.get("medium") or "ac"),
                "color": str(meta.get("color") or "#38BDF8"),
                "symbol": str(meta.get("symbol") or "device"),
                "zone": str(meta.get("zone") or "top"),
                "unit": str(params.get("unit") or meta.get("unit") or "kW"),
                "unit_capacity": _num(params.get("rated_capacity"), 0.0),
                "is_grid_forming": bool(params.get("is_grid_forming", False)),
                "count": 0,
                "existing_count": exist_map.get(spec_key, None),
                "added_count": 0,
                "total_capacity": 0.0,
                "device_ids": [],
                "primary_point_id": "",
                "breaker_point_id": "",
            }
            group_map[gkey] = item
            groups.append(item)
        g = group_map[gkey]
        g["count"] += 1
        g["total_capacity"] = round(g["total_capacity"] + g["unit_capacity"], 4)
        if g["existing_count"] is not None:
            g["added_count"] = max(0, g["count"] - int(g["existing_count"]))
        did = str(dev.get("device_id") or "")
        g["device_ids"].append(did)
        if not g["primary_point_id"] and did in point_by_dev:
            g["primary_point_id"] = point_by_dev[did].get("primary_yc", "")
            g["breaker_point_id"] = point_by_dev[did].get("cb_yx", "")

    # 定义三条主母线坐标
    buses = [
        {
            "id": "BUS_AC_01",
            "label": f"AC 0.4kV 交流主母线 ({_num(station.get('nominal_frequency_hz'), 50.0):.0f}Hz)",
            "medium": "ac",
            "x1": 90,
            "y1": 240,
            "x2": 1030,
            "y2": 240,
            "color": "#38BDF8",
            "primary_point_id": point_by_dev.get("BUS_AC_01", {}).get("primary_yc", ""),
        },
        {
            "id": "BUS_DC_01",
            "label": "DC 750V 直流微网母线",
            "medium": "dc",
            "x1": 90,
            "y1": 390,
            "x2": 580,
            "y2": 390,
            "color": "#2DD4BF",
            "primary_point_id": "",
        },
        {
            "id": "BUS_H2_01",
            "label": "H2 氢能工艺母管",
            "medium": "h2",
            "x1": 640,
            "y1": 390,
            "x2": 1030,
            "y2": 390,
            "color": "#A78BFA",
            "primary_point_id": "",
        },
    ]

    # 分配节点坐标（上方电源与负荷接 AC/DC，中层 PCS 耦合 AC-DC，下方电池接 DC、氢能接 H2）
    top_nodes = [g for g in groups if g["zone"] == "top"]
    mid_nodes = [g for g in groups if g["zone"] == "mid"]
    dc_bottom = [g for g in groups if g["zone"] == "bottom" and g["bus_id"] == "BUS_DC_01"]
    h2_bottom = [g for g in groups if g["zone"] == "bottom" and g["bus_id"] == "BUS_H2_01"]

    # 始终增加综合负荷节点到顶排右侧
    load_node = {
        "id": "NODE_LOAD_01",
        "planning_key": "load",
        "device_type": "站用负荷",
        "code": "LOAD",
        "label": "综合用电负荷",
        "bus_id": "BUS_AC_01",
        "medium": "ac",
        "color": "#6EE7B7",
        "symbol": "load",
        "zone": "top",
        "unit": "kW",
        "unit_capacity": round(_num(station.get("peak_load_kw"), 0.0), 2),
        "is_grid_forming": False,
        "count": 1,
        "total_capacity": round(_num(station.get("peak_load_kw"), 0.0), 2),
        "device_ids": ["LOAD_01"],
        "primary_point_id": point_by_dev.get("LOAD_01", {}).get("primary_yc", ""),
        "breaker_point_id": "",
    }
    top_row = [*top_nodes, load_node]

    nodes: list[dict[str, Any]] = []
    edges: list[dict[str, Any]] = []

    def place_row(items: list[dict[str, Any]], x_start: int, x_end: int, y_center: int, card_w: int = 166, card_h: int = 86) -> None:
        if not items:
            return
        span = max(1, x_end - x_start)
        step = span / len(items)
        for idx, item in enumerate(items):
            cx = int(round(x_start + step * (idx + 0.5)))
            node = dict(item)
            node["x"] = cx - card_w // 2
            node["y"] = y_center - card_h // 2
            node["cx"] = cx
            node["cy"] = y_center
            node["width"] = card_w
            node["height"] = card_h
            nodes.append(node)

    place_row(top_row, 90, 1030, 112)
    place_row(mid_nodes, 120, 560, 315, card_w=172, card_h=68)
    place_row(dc_bottom, 100, 570, 476, card_w=172, card_h=78)
    place_row(h2_bottom, 640, 1030, 476, card_w=122, card_h=78)

    # 构建母线连线与断路器标注
    for node in nodes:
        nid = node["id"]
        cx = node["cx"]
        pkey = node["planning_key"]
        if pkey == "storage_pcs":
            # PCS 双向连接 AC 母线与 DC 母线
            edges.append(
                {
                    "id": f"EDGE_{nid}_AC",
                    "from": nid,
                    "to": "BUS_AC_01",
                    "medium": "ac",
                    "color": "#38BDF8",
                    "breaker_id": f"CB_{nid}_AC",
                    "breaker_point_id": node.get("breaker_point_id", ""),
                    "x1": cx,
                    "y1": node["y"],
                    "x2": cx,
                    "y2": 240,
                }
            )
            edges.append(
                {
                    "id": f"EDGE_{nid}_DC",
                    "from": nid,
                    "to": "BUS_DC_01",
                    "medium": "dc",
                    "color": "#2DD4BF",
                    "breaker_id": f"CB_{nid}_DC",
                    "breaker_point_id": "",
                    "x1": cx,
                    "y1": node["y"] + node["height"],
                    "x2": cx,
                    "y2": 390,
                }
            )
        elif node["zone"] == "top":
            edges.append(
                {
                    "id": f"EDGE_{nid}_BUS",
                    "from": nid,
                    "to": "BUS_AC_01",
                    "medium": "ac",
                    "color": node["color"],
                    "breaker_id": f"CB_{nid}",
                    "breaker_point_id": node.get("breaker_point_id", ""),
                    "x1": cx,
                    "y1": node["y"] + node["height"],
                    "x2": cx,
                    "y2": 240,
                }
            )
        else:
            target_bus = "BUS_DC_01" if node["bus_id"] == "BUS_DC_01" else "BUS_H2_01"
            edges.append(
                {
                    "id": f"EDGE_{nid}_BUS",
                    "from": nid,
                    "to": target_bus,
                    "medium": node["medium"],
                    "color": node["color"],
                    "breaker_id": f"CB_{nid}",
                    "breaker_point_id": node.get("breaker_point_id", ""),
                    "x1": cx,
                    "y1": node["y"],
                    "x2": cx,
                    "y2": 390,
                }
            )

    # 若存在氢能设备，添加 AC 母线到 H2 母管的电氢耦合联络线
    if h2_bottom:
        edges.append(
            {
                "id": "EDGE_AC_H2_COUPLE",
                "from": "BUS_AC_01",
                "to": "BUS_H2_01",
                "medium": "h2",
                "color": "#A78BFA",
                "breaker_id": "CB_H2_COUPLE",
                "breaker_point_id": "",
                "x1": 835,
                "y1": 240,
                "x2": 835,
                "y2": 390,
            }
        )
    # 若存在 DC 电池但没有 PCS，仍绘制 AC-DC 换流联络线
    if dc_bottom and not mid_nodes:
        edges.append(
            {
                "id": "EDGE_AC_DC_COUPLE",
                "from": "BUS_AC_01",
                "to": "BUS_DC_01",
                "medium": "dc",
                "color": "#2DD4BF",
                "breaker_id": "CB_DC_COUPLE",
                "breaker_point_id": "",
                "x1": 335,
                "y1": 240,
                "x2": 335,
                "y2": 390,
            }
        )

    return {
        "schema_version": SCHEMA_VERSION,
        "title": f"{station_name} 一次接线与能量拓扑图",
        "width": width,
        "height": height,
        "buses": buses,
        "nodes": nodes,
        "edges": edges,
    }


def _svg_escape(text: Any) -> str:
    return (
        str(text if text is not None else "")
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def render_topology_svg(topology_graph: Mapping[str, Any]) -> str:
    """将拓扑图定义渲染为独立可导出、同时支持页面浅/深双主题自适应的矢量 SVG。"""
    w = int(topology_graph.get("width") or 1120)
    h = int(topology_graph.get("height") or 560)
    title = _svg_escape(topology_graph.get("title") or "运行一次接线拓扑图")

    parts: list[str] = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {w} {h}" width="{w}" height="{h}" class="bridge-topology-svg">',
        "<defs>",
        '<pattern id="bridgeGrid" width="24" height="24" patternUnits="userSpaceOnUse">'
        '<path d="M 24 0 L 0 0 0 24" fill="none" stroke="rgba(148,163,184,0.12)" stroke-width="1" class="topo-grid-line"/>'
        "</pattern>",
        "</defs>",
        f'<rect x="0" y="0" width="{w}" height="{h}" rx="10" fill="#0B1325" class="topo-canvas-bg"/>',
        f'<rect x="0" y="0" width="{w}" height="{h}" rx="10" fill="url(#bridgeGrid)"/>',
        f'<text x="28" y="34" fill="#E2E8F0" font-size="15" font-weight="600" font-family="Inter, Microsoft YaHei, sans-serif" class="topo-title">{title}</text>',
    ]

    # 绘制连线与断路器符号
    for edge in topology_graph.get("edges") or []:
        x1, y1, x2, y2 = edge["x1"], edge["y1"], edge["x2"], edge["y2"]
        color = _svg_escape(edge.get("color") or "#38BDF8")
        dash = ' stroke-dasharray="6,4"' if edge.get("medium") == "h2" else ""
        mx, my = (x1 + x2) / 2, (y1 + y2) / 2
        parts.append(
            f'<line x1="{x1}" y1="{y1}" x2="{x2}" y2="{y2}" stroke="{color}" stroke-width="2.4"{dash} opacity="0.88"/>'
        )
        # 断路器小方框
        parts.append(
            f'<rect x="{mx - 6:.1f}" y="{my - 6:.1f}" width="12" height="12" rx="2" fill="#0F172A" stroke="{color}" stroke-width="1.8" class="topo-breaker"/>'
        )

    # 绘制三条母线
    for bus in topology_graph.get("buses") or []:
        x1, y1, x2, y2 = bus["x1"], bus["y1"], bus["x2"], bus["y2"]
        color = _svg_escape(bus.get("color") or "#38BDF8")
        label = _svg_escape(bus.get("label") or bus.get("id"))
        bid = _svg_escape(bus.get("id"))
        parts.append(f'<g class="topo-bus" data-device-id="{bid}">')
        parts.append(
            f'<line x1="{x1}" y1="{y1}" x2="{x2}" y2="{y2}" stroke="{color}" stroke-width="6" stroke-linecap="round"/>'
        )
        parts.append(
            f'<rect x="{x1}" y="{y1 - 24}" width="260" height="20" rx="4" fill="rgba(15,23,42,0.88)" stroke="{color}" stroke-width="1" opacity="0.95" class="topo-bus-pill"/>'
        )
        parts.append(
            f'<text x="{x1 + 8}" y="{y1 - 10}" fill="{color}" font-size="11.5" font-weight="600" font-family="Inter, Microsoft YaHei, sans-serif">{label}</text>'
        )
        parts.append("</g>")

    # 绘制设备节点卡片
    for node in topology_graph.get("nodes") or []:
        x, y, nw, nh = node["x"], node["y"], node["width"], node["height"]
        color = _svg_escape(node.get("color") or "#38BDF8")
        nid = _svg_escape(node.get("id"))
        dev_ids = _svg_escape(",".join(node.get("device_ids") or []))
        label = _svg_escape(node.get("label") or node.get("device_type"))
        dtype = _svg_escape(node.get("device_type") or "")
        count = int(node.get("count") or 0)
        added = int(node.get("added_count") or 0)
        total_cap = _num(node.get("total_capacity"), 0.0)
        unit = _svg_escape(node.get("unit") or "")
        pt_id = _svg_escape(node.get("primary_point_id") or "")
        gfm = bool(node.get("is_grid_forming"))

        cap_str = f"{total_cap:g} {unit}" if total_cap > 0 else f"0 {unit}"
        badge_str = (f"×{count}(+{added})" if added > 0 else f"×{count}") + (" · GFM" if gfm else "")
        extra_cls = " topo-node-expanded" if added > 0 else ""
        parts.append(
            f'<g class="topo-node{extra_cls}" data-node-id="{nid}" data-device-ids="{dev_ids}" style="cursor:pointer;">'
        )
        parts.append(
            f'<rect x="{x}" y="{y}" width="{nw}" height="{nh}" rx="8" fill="#131F38" stroke="{color}" stroke-width="1.6" class="topo-card-bg"/>'
        )
        parts.append(f'<rect x="{x}" y="{y}" width="{nw}" height="5" rx="2" fill="{color}"/>')
        parts.append(
            f'<text x="{x + 10}" y="{y + 24}" fill="#F8FAFC" font-size="12.5" font-weight="600" font-family="Inter, Microsoft YaHei, sans-serif" class="topo-label">{label}</text>'
        )
        parts.append(
            f'<text x="{x + nw - 10}" y="{y + 24}" text-anchor="end" fill="{color}" font-size="10.5" font-weight="700" font-family="JetBrains Mono, monospace">{badge_str}</text>'
        )
        parts.append(
            f'<text x="{x + 10}" y="{y + 46}" fill="#CBD5E1" font-size="13" font-weight="700" font-family="JetBrains Mono, monospace" class="topo-cap">{cap_str}</text>'
        )
        sub = pt_id if pt_id else dtype
        if len(sub) > 22:
            sub = sub[:21] + "…"
        parts.append(
            f'<text x="{x + 10}" y="{y + nh - 12}" fill="#94A3B8" font-size="10" font-family="JetBrains Mono, monospace" class="topo-sub">{sub}</text>'
        )
        parts.append("</g>")

    parts.append("</svg>")
    return "\n".join(parts)


def planning_to_operation(
    scheme_payload: Mapping[str, Any],
    *,
    scheme_name: str,
    planning_result_rows: list[dict[str, Any]] | None = None,
    quantity_overrides: Mapping[str, int] | None = None,
    existing_quantities: Mapping[str, int] | None = None,
    result_filename: str = "",
    station_name: str | None = None,
    include_zero_count: bool = False,
) -> dict[str, Any]:
    """正向转化：基于规划方案（及可选规划结果）生成运行模型、拓扑图形与四遥点表。"""
    planning_params = estimate.first_row(scheme_payload.get("planning_parameters"))
    time_series = scheme_payload.get("time_series") if isinstance(scheme_payload.get("time_series"), list) else []
    loads = [max(0.0, _num(row.get("load"), 0.0)) for row in time_series if isinstance(row, Mapping)]
    peak_load = round(max(loads), 2) if loads else 0.0
    annual_load_kwh = round(sum(loads), 2) if loads else 0.0
    nominal_hz = _num(planning_params.get("nominal_frequency_hz"), 50.0)

    resolved_station_name = str(station_name or scheme_name or "microgrid_station").strip()
    station_code = _safe_id_token(resolved_station_name, fallback="STATION")
    counts = _extract_device_counts(scheme_payload, planning_result_rows, quantity_overrides)

    devices: list[dict[str, Any]] = []
    branches: list[dict[str, Any]] = []
    planning_catalog: list[dict[str, Any]] = []
    seq_by_code: dict[str, int] = {}

    for key, spec in DEVICE_BRIDGE_SPECS.items():
        rows = scheme_payload.get(key) if isinstance(scheme_payload.get(key), list) else []
        for idx, row in enumerate(rows):
            if not isinstance(row, Mapping):
                continue
            qty = counts.get((key, idx), 0)
            params = _device_tech_params(key, row)
            spec_name = str(row.get("name") or f"{spec['label']}{idx + 1}").strip()
            catalog_entry = {
                "planning_key": key,
                "index": idx,
                "code": spec["code"],
                "device_type": spec["label"],
                "spec_name": spec_name,
                "installed_count": qty,
                "unit": spec["unit"],
                "rated_capacity": params["rated_capacity"],
                "total_capacity": round(params["rated_capacity"] * qty, 4),
                "bus_id": spec["bus"],
                "params": params,
            }
            planning_catalog.append(catalog_entry)
            if qty <= 0 and not include_zero_count:
                continue

            for unit_no in range(1, max(1, qty) + 1):
                if qty <= 0:
                    continue
                seq_by_code[spec["code"]] = seq_by_code.get(spec["code"], 0) + 1
                seq = seq_by_code[spec["code"]]
                dev_id = f"{spec['code']}_{seq:02d}"
                unit_name = f"{spec_name}#{unit_no}" if qty > 1 else spec_name
                dev_obj = {
                    "device_id": dev_id,
                    "planning_key": key,
                    "planning_index": idx,
                    "code": spec["code"],
                    "device_type": spec["label"],
                    "spec_group": f"{key}:{idx}",
                    "spec_name": spec_name,
                    "name": unit_name,
                    "bus_id": spec["bus"],
                    "medium": spec["medium"],
                    "status": "in_service",
                    "params": copy.deepcopy(params),
                }
                devices.append(dev_obj)
                branches.append(
                    {
                        "branch_id": f"BR_{dev_id}",
                        "from_id": dev_id,
                        "to_bus": spec["bus"],
                        "medium": spec["medium"],
                        "breaker_id": f"CB_{dev_id}",
                        "normal_closed": True,
                    }
                )

    runtime_model = {
        "schema_version": SCHEMA_VERSION,
        "generated_at": _now_iso(),
        "station": {
            "name": resolved_station_name,
            "code": station_code,
            "nominal_frequency_hz": nominal_hz,
            "ac_voltage_kv": 0.4,
            "dc_voltage_v": 750.0,
            "peak_load_kw": peak_load,
            "annual_load_kwh": annual_load_kwh,
            "operation_mode": str(planning_params.get("operation_mode") or "全年运行"),
        },
        "buses": [
            {"bus_id": "BUS_AC_01", "name": "交流主母线", "medium": "ac", "rated_voltage": "0.4kV", "nominal_frequency_hz": nominal_hz},
            {"bus_id": "BUS_DC_01", "name": "直流微网母线", "medium": "dc", "rated_voltage": "750V"},
            {"bus_id": "BUS_H2_01", "name": "氢能工艺母管", "medium": "h2", "rated_pressure": "3.0MPa"},
        ],
        "devices": devices,
        "branches": branches,
        "device_catalog": planning_catalog,
        "planning_link": {
            "source_scheme": str(scheme_name or ""),
            "source_result": str(result_filename or ""),
            "planning_parameters": copy.deepcopy(dict(planning_params)),
        },
    }

    point_table = build_point_table(runtime_model)
    topology_graph = build_topology_graph(runtime_model, point_table, existing_quantities=existing_quantities)
    topology_svg = render_topology_svg(topology_graph)

    signal_counts = {"YC": 0, "YX": 0, "YK": 0, "YT": 0}
    for pt in point_table:
        st = str(pt.get("signal_type") or "")
        if st in signal_counts:
            signal_counts[st] += 1

    summary = {
        "station_name": resolved_station_name,
        "source_scheme": str(scheme_name or ""),
        "source_result": str(result_filename or ""),
        "device_instance_count": len(devices),
        "device_type_count": len({d["planning_key"] for d in devices}),
        "bus_count": len(runtime_model["buses"]),
        "branch_count": len(branches),
        "point_count": len(point_table),
        "signal_counts": signal_counts,
        "peak_load_kw": peak_load,
        "annual_load_kwh": annual_load_kwh,
        "generated_at": runtime_model["generated_at"],
    }

    return {
        "schema_version": SCHEMA_VERSION,
        "summary": summary,
        "runtime_model": runtime_model,
        "topology_graph": topology_graph,
        "topology_svg": topology_svg,
        "point_table": point_table,
    }


def point_table_to_csv(point_table: list[dict[str, Any]]) -> str:
    """将标准四遥点表序列化为带 UTF-8 BOM 兼容的 CSV 字符串。"""
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=POINT_TABLE_COLUMNS, extrasaction="ignore")
    writer.writeheader()
    for row in point_table:
        writer.writerow(row)
    return buf.getvalue()


def parse_point_table_csv_to_runtime_model(csv_text: str, station_name: str = "imported_station") -> dict[str, Any]:
    """从外部上传的 SCADA 点表 CSV 反向推断运行设备台账模型。"""
    reader = csv.DictReader(io.StringIO(csv_text.lstrip("\ufeff")))
    devices_by_id: dict[str, dict[str, Any]] = {}
    peak_load = 0.0
    nominal_hz = 50.0

    for row in reader:
        if not isinstance(row, Mapping):
            continue
        dev_id = str(row.get("device_id") or "").strip()
        if not dev_id:
            continue
        sig_code = str(row.get("signal_code") or "").strip().upper()
        max_val = _num(row.get("max_val"), 0.0)
        if dev_id.startswith("LOAD") and sig_code == "P_LOAD" and max_val > 0:
            peak_load = max(peak_load, round(max_val / 1.3, 2))
            continue
        if dev_id.startswith("BUS") or dev_id.startswith("METEO") or dev_id.startswith("LOAD"):
            continue
        pkey = _resolve_device_key(row.get("device_type") or dev_id.split("_")[0])
        if not pkey:
            continue
        spec = DEVICE_BRIDGE_SPECS[pkey]
        entry = devices_by_id.setdefault(
            dev_id,
            {
                "device_id": dev_id,
                "planning_key": pkey,
                "code": spec["code"],
                "device_type": spec["label"],
                "spec_name": re.sub(r"#\d+$", "", str(row.get("device_name") or dev_id).strip()) or spec["label"],
                "name": str(row.get("device_name") or dev_id).strip(),
                "bus_id": spec["bus"],
                "medium": spec["medium"],
                "status": "in_service",
                "params": {
                    "rated_capacity": 0.0,
                    "capacity_field": spec["capacity_field"],
                    "unit": spec["unit"],
                    "cost": spec["default_cost"],
                    "design_life_years": spec["default_life"],
                },
            },
        )
        # 从 P_SET / P_LIMIT / P_ACT / ENERGY_REM / H2_LEVEL 的量程推断额定容量
        if sig_code in {"P_SET", "P_LIMIT", "ENERGY_REM", "H2_LEVEL"} and max_val > 0:
            entry["params"]["rated_capacity"] = max(entry["params"]["rated_capacity"], round(max_val, 2))
        elif sig_code == "P_ACT" and max_val > 0 and entry["params"]["rated_capacity"] <= 0:
            entry["params"]["rated_capacity"] = round(max_val / 1.1, 2)

    # 若部分设备未标量程，填入合理默认额定容量
    default_caps = {
        "diesel_generators": 100.0,
        "wind_turbines": 50.0,
        "photovoltaics": 50.0,
        "storage_pcs": 50.0,
        "storage_battery_packs": 100.0,
        "hydrogen_electrolyzers": 50.0,
        "hydrogen_tanks": 200.0,
        "fuel_cells": 50.0,
    }
    for dev in devices_by_id.values():
        if _num(dev["params"].get("rated_capacity"), 0.0) <= 0:
            dev["params"]["rated_capacity"] = default_caps.get(dev["planning_key"], 50.0)

    return {
        "schema_version": SCHEMA_VERSION,
        "generated_at": _now_iso(),
        "station": {
            "name": station_name,
            "code": _safe_id_token(station_name),
            "nominal_frequency_hz": nominal_hz,
            "peak_load_kw": peak_load,
        },
        "buses": [
            {"bus_id": "BUS_AC_01", "name": "交流主母线", "medium": "ac"},
            {"bus_id": "BUS_DC_01", "name": "直流微网母线", "medium": "dc"},
            {"bus_id": "BUS_H2_01", "name": "氢能工艺母管", "medium": "h2"},
        ],
        "devices": list(devices_by_id.values()),
        "branches": [],
        "planning_link": {"source_format": "point_table_csv"},
    }


def operation_to_planning(
    runtime_model_or_bundle: Mapping[str, Any],
    *,
    target_scheme_name: str,
    template_payload: Mapping[str, Any] | None = None,
    expansion_headroom: int = 10,
) -> dict[str, Any]:
    """逆向转化：基于运行模型（或完整运行模型包）生成规划用基础方案 Payload 及存量台数映射。

    返回字典包含：
    - `scheme_payload`：可直接写入 `planning_store.write_scheme` 的完整规划方案数据；
    - `existing_quantities`：按 `"key:index"` 记录的存量装机台数，供增量规划直接作为 Baseline；
    - `conversion_report`：转换摘要、设备聚合明细与自动补齐字段提示。
    """
    runtime_model = (
        runtime_model_or_bundle.get("runtime_model")
        if isinstance(runtime_model_or_bundle.get("runtime_model"), Mapping)
        else runtime_model_or_bundle
    )
    if not isinstance(runtime_model, Mapping):
        raise ValueError("运行模型格式无效，必须为 JSON 对象")

    station = runtime_model.get("station") if isinstance(runtime_model.get("station"), Mapping) else {}
    planning_link = runtime_model.get("planning_link") if isinstance(runtime_model.get("planning_link"), Mapping) else {}
    devices = runtime_model.get("devices") if isinstance(runtime_model.get("devices"), list) else []
    catalog = runtime_model.get("device_catalog") if isinstance(runtime_model.get("device_catalog"), list) else []

    # 1. 基础底稿（优先复用传入模板的 8760 时序与默认参数，否则构建标准空模板）
    if template_payload and isinstance(template_payload, Mapping):
        payload = copy.deepcopy(dict(template_payload))
    else:
        payload = planning_store.default_payload(target_scheme_name)

    payload["scheme"] = target_scheme_name

    # 2. 合并规划全局参数
    base_pp = estimate.first_row(payload.get("planning_parameters"))
    link_pp = planning_link.get("planning_parameters") if isinstance(planning_link.get("planning_parameters"), Mapping) else {}
    merged_pp = dict(base_pp)
    for k, v in link_pp.items():
        if v not in (None, ""):
            merged_pp[k] = v
    if station.get("nominal_frequency_hz") not in (None, ""):
        merged_pp["nominal_frequency_hz"] = _num(station.get("nominal_frequency_hz"), 50.0)
    if station.get("operation_mode"):
        merged_pp["operation_mode"] = str(station.get("operation_mode"))
    payload["planning_parameters"] = [merged_pp]

    # 3. 按规划设备类与规格聚合运行机组实例，得到存量设备表与存量台数
    grouped: dict[str, list[dict[str, Any]]] = {key: [] for key in DEVICE_BRIDGE_SPECS}
    group_index_map: dict[tuple[str, str, float], dict[str, Any]] = {}
    filled_defaults: list[str] = []

    # 若存在完整 device_catalog，保留台数为 0 的候选设备行（方便增量规划选型扩建），再按实际运行设备统计存量台数
    for cat in catalog:
        if not isinstance(cat, Mapping):
            continue
        pkey = _resolve_device_key(cat.get("planning_key") or cat.get("device_type") or cat.get("code"))
        if not pkey:
            continue
        params = cat.get("params") if isinstance(cat.get("params"), Mapping) else {}
        cap = round(max(0.0, _num(cat.get("rated_capacity") or params.get("rated_capacity"), 0.0)), 4)
        sname = str(cat.get("spec_name") or DEVICE_BRIDGE_SPECS[pkey]["label"]).strip()
        gkey = (pkey, sname, cap)
        if gkey not in group_index_map:
            entry = {"planning_key": pkey, "spec_name": sname, "rated_capacity": cap, "params": dict(params), "count": 0}
            group_index_map[gkey] = entry
            grouped[pkey].append(entry)

    for dev in devices:
        if not isinstance(dev, Mapping):
            continue
        pkey = _resolve_device_key(dev.get("planning_key") or dev.get("device_type") or dev.get("code"))
        if not pkey:
            continue
        params = dev.get("params") if isinstance(dev.get("params"), Mapping) else {}
        cap = round(max(0.0, _num(params.get("rated_capacity") or dev.get("rated_capacity") or dev.get("capacity"), 0.0)), 4)
        raw_name = str(dev.get("spec_name") or dev.get("name") or DEVICE_BRIDGE_SPECS[pkey]["label"]).strip()
        sname = re.sub(r"#\d+$", "", raw_name).strip() or DEVICE_BRIDGE_SPECS[pkey]["label"]
        gkey = (pkey, sname, cap)
        if gkey not in group_index_map:
            entry = {"planning_key": pkey, "spec_name": sname, "rated_capacity": cap, "params": dict(params), "count": 0}
            group_index_map[gkey] = entry
            grouped[pkey].append(entry)
        group_index_map[gkey]["count"] += 1

    existing_quantities: dict[str, int] = {}
    device_summary: list[dict[str, Any]] = []
    headroom = max(0, int(expansion_headroom))

    for pkey, spec in DEVICE_BRIDGE_SPECS.items():
        cap_field = spec["capacity_field"]
        default_row_template = copy.deepcopy(planning_store.DEFAULT_DEVICE_ROWS[pkey][0])
        out_rows: list[dict[str, Any]] = []
        entries = grouped[pkey]
        if not entries:
            # 保留 1 行 0 存量候选模板行，避免空表导致增量规划无法新增该类设备
            fallback_row = copy.deepcopy(default_row_template)
            fallback_row["cost"] = spec["default_cost"]
            fallback_row["design_life_years"] = spec["default_life"]
            fallback_row["quantity_lower"] = 0
            fallback_row["quantity_upper"] = headroom
            out_rows.append(fallback_row)
            existing_quantities[f"{pkey}:0"] = 0
            filled_defaults.append(f"{spec['label']}(补充默认候选型号)")
        else:
            for idx, entry in enumerate(entries):
                row = copy.deepcopy(default_row_template)
                params = entry["params"]
                row["name"] = entry["spec_name"]
                row[cap_field] = entry["rated_capacity"]
                if params.get("cost") in (None, ""):
                    row["cost"] = spec["default_cost"]
                    filled_defaults.append(f"{entry['spec_name']}.cost")
                else:
                    row["cost"] = _num(params.get("cost"), spec["default_cost"])
                if params.get("design_life_years") in (None, ""):
                    row["design_life_years"] = spec["default_life"]
                    filled_defaults.append(f"{entry['spec_name']}.design_life_years")
                else:
                    row["design_life_years"] = max(1.0, _num(params.get("design_life_years"), spec["default_life"]))

                # 还原全部技术与频率控制字段
                for col in planning_store.SHEET_SPECS[pkey][1]:
                    if col in {"name", cap_field, "cost", "design_life_years", "quantity_lower", "quantity_upper"}:
                        continue
                    if col in params and params[col] not in (None, ""):
                        val = params[col]
                        if isinstance(val, bool):
                            row[col] = 1 if val else 0
                        else:
                            row[col] = val

                cnt = max(0, int(entry["count"]))
                row["quantity_lower"] = cnt
                row["quantity_upper"] = cnt + headroom
                out_rows.append(row)
                existing_quantities[f"{pkey}:{idx}"] = cnt
                device_summary.append(
                    {
                        "key": f"{pkey}:{idx}",
                        "planning_key": pkey,
                        "device_type": spec["label"],
                        "name": row["name"],
                        "unit_capacity": row[cap_field],
                        "unit": spec["unit"],
                        "existing_count": cnt,
                        "total_existing_capacity": round(_num(row[cap_field], 0.0) * cnt, 4),
                        "cost": row["cost"],
                        "design_life_years": row["design_life_years"],
                    }
                )
        payload[pkey] = out_rows

    # 若外部运行模型带 peak_load_kw 而模板负荷峰值差异较大且无 template_payload，则按比例缩放默认负荷曲线
    if template_payload is None and _num(station.get("peak_load_kw"), 0.0) > 0:
        ts = payload.get("time_series") or []
        cur_peak = max((_num(r.get("load"), 0.0) for r in ts if isinstance(r, Mapping)), default=0.0)
        target_peak = _num(station.get("peak_load_kw"), 0.0)
        if cur_peak > 0 and abs(cur_peak - target_peak) / max(1.0, target_peak) > 0.05:
            scale = target_peak / cur_peak
            for r in ts:
                if isinstance(r, dict):
                    r["load"] = round(_num(r.get("load"), 0.0) * scale, 4)
            filled_defaults.append(f"time_series.load(按峰值{target_peak}kW缩放)")

    conversion_report = {
        "schema_version": SCHEMA_VERSION,
        "converted_at": _now_iso(),
        "source_station": str(station.get("name") or ""),
        "target_scheme": target_scheme_name,
        "total_existing_units": sum(existing_quantities.values()),
        "device_rows": device_summary,
        "filled_defaults": filled_defaults,
        "expansion_headroom": headroom,
    }
    return {
        "scheme_payload": payload,
        "existing_quantities": existing_quantities,
        "conversion_report": conversion_report,
    }


def _bridge_root(store: planning_store.PlanningStore, scheme: str) -> Path:
    return store.scheme_dir(scheme) / BRIDGE_DIR_NAME


def save_operation_bundle(
    store: planning_store.PlanningStore,
    scheme: str,
    bundle: Mapping[str, Any],
    bundle_name: str | None = None,
) -> dict[str, Any]:
    """将运行模型包持久化到方案目录下的 operation_models/<bundle_name>/ 中。"""
    clean_scheme = planning_store.validate_scheme_name(scheme)
    raw_name = bundle_name or f"{clean_scheme}_op"
    clean_bundle = _safe_bundle_name(raw_name)
    out_dir = _bridge_root(store, clean_scheme) / clean_bundle
    out_dir.mkdir(parents=True, exist_ok=True)

    runtime_model = bundle["runtime_model"]
    topology_graph = bundle["topology_graph"]
    topology_svg = str(bundle["topology_svg"])
    point_table = list(bundle["point_table"])
    summary = dict(bundle["summary"])
    summary["bundle_name"] = clean_bundle
    summary["scheme"] = clean_scheme

    (out_dir / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    (out_dir / "runtime_model.json").write_text(json.dumps(runtime_model, ensure_ascii=False, indent=2), encoding="utf-8")
    (out_dir / "topology_graph.json").write_text(json.dumps(topology_graph, ensure_ascii=False, indent=2), encoding="utf-8")
    (out_dir / "topology.svg").write_text(topology_svg, encoding="utf-8")
    (out_dir / "point_table.json").write_text(json.dumps(point_table, ensure_ascii=False, indent=2), encoding="utf-8")
    (out_dir / "point_table.csv").write_text("\ufeff" + point_table_to_csv(point_table), encoding="utf-8")

    return {
        "scheme": clean_scheme,
        "bundle_name": clean_bundle,
        "dir": str(out_dir),
        "summary": summary,
    }


def list_operation_bundles(store: planning_store.PlanningStore, scheme: str) -> list[dict[str, Any]]:
    """列出指定规划方案下已生成的全部运行模型包。"""
    clean_scheme = planning_store.validate_scheme_name(scheme)
    root = _bridge_root(store, clean_scheme)
    if not root.exists() or not root.is_dir():
        return []
    items: list[dict[str, Any]] = []
    for child in sorted(root.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True):
        if not child.is_dir():
            continue
        sum_path = child / "summary.json"
        if not sum_path.exists():
            continue
        try:
            data = json.loads(sum_path.read_text(encoding="utf-8"))
            data["bundle_name"] = child.name
            data["scheme"] = clean_scheme
            items.append(data)
        except Exception:
            continue
    return items


def load_operation_bundle(store: planning_store.PlanningStore, scheme: str, bundle_name: str) -> dict[str, Any]:
    """读取已保存的完整运行模型包。"""
    clean_scheme = planning_store.validate_scheme_name(scheme)
    clean_bundle = _safe_bundle_name(bundle_name)
    out_dir = _bridge_root(store, clean_scheme) / clean_bundle
    if not out_dir.exists():
        raise FileNotFoundError(f"运行模型包不存在: {clean_scheme}/{clean_bundle}")
    return {
        "schema_version": SCHEMA_VERSION,
        "bundle_name": clean_bundle,
        "scheme": clean_scheme,
        "summary": json.loads((out_dir / "summary.json").read_text(encoding="utf-8")),
        "runtime_model": json.loads((out_dir / "runtime_model.json").read_text(encoding="utf-8")),
        "topology_graph": json.loads((out_dir / "topology_graph.json").read_text(encoding="utf-8")),
        "topology_svg": (out_dir / "topology.svg").read_text(encoding="utf-8"),
        "point_table": json.loads((out_dir / "point_table.json").read_text(encoding="utf-8")),
    }


def delete_operation_bundle(store: planning_store.PlanningStore, scheme: str, bundle_name: str) -> None:
    """删除指定的运行模型包。"""
    import shutil

    clean_scheme = planning_store.validate_scheme_name(scheme)
    clean_bundle = _safe_bundle_name(bundle_name)
    out_dir = _bridge_root(store, clean_scheme) / clean_bundle
    if not out_dir.exists():
        raise FileNotFoundError(f"运行模型包不存在: {clean_scheme}/{clean_bundle}")
    shutil.rmtree(out_dir)


def build_operation_bundle_zip(bundle: Mapping[str, Any]) -> bytes:
    """将运行模型、拓扑图形（JSON+SVG）与四遥点表（JSON+CSV）打包为 ZIP 字节流。"""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("summary.json", json.dumps(bundle["summary"], ensure_ascii=False, indent=2))
        zf.writestr("runtime_model.json", json.dumps(bundle["runtime_model"], ensure_ascii=False, indent=2))
        zf.writestr("topology_graph.json", json.dumps(bundle["topology_graph"], ensure_ascii=False, indent=2))
        zf.writestr("topology.svg", str(bundle["topology_svg"]))
        zf.writestr("point_table.json", json.dumps(bundle["point_table"], ensure_ascii=False, indent=2))
        zf.writestr("point_table.csv", "\ufeff" + point_table_to_csv(list(bundle["point_table"])))
    return buf.getvalue()


def create_planning_scheme_from_operation(
    store: planning_store.PlanningStore,
    runtime_model_or_bundle: Mapping[str, Any],
    *,
    target_scheme_name: str,
    template_scheme: str | None = None,
    expansion_headroom: int = 10,
    overwrite: bool = False,
    owner_username: str | None = None,
) -> dict[str, Any]:
    """将运行模型转化为标准规划方案目录并保存溯源信息（operation_source.json）。"""
    clean_target = planning_store.validate_scheme_name(target_scheme_name)
    target_dir = store.scheme_dir(clean_target)
    if target_dir.exists() and not overwrite:
        raise ValueError(f"目标规划方案已存在：{clean_target}（如需覆盖请勾选覆盖选项或更换名称）")

    template_payload = None
    if template_scheme and str(template_scheme).strip():
        template_payload = store.read_scheme(str(template_scheme).strip())

    converted = operation_to_planning(
        runtime_model_or_bundle,
        target_scheme_name=clean_target,
        template_payload=template_payload,
        expansion_headroom=expansion_headroom,
    )

    if not target_dir.exists():
        store.create_scheme(clean_target, owner_username=owner_username)
    store.write_scheme(clean_target, converted["scheme_payload"])

    # 保存运行溯源与存量台数元数据，供增量规划自动读取
    source_meta = {
        "schema_version": SCHEMA_VERSION,
        "converted_at": converted["conversion_report"]["converted_at"],
        "source_station": converted["conversion_report"]["source_station"],
        "template_scheme": str(template_scheme or ""),
        "existing_quantities": converted["existing_quantities"],
        "conversion_report": converted["conversion_report"],
    }
    (target_dir / "operation_source.json").write_text(
        json.dumps(source_meta, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return {
        "scheme": clean_target,
        "existing_quantities": converted["existing_quantities"],
        "conversion_report": converted["conversion_report"],
    }


def sample_operation_template() -> dict[str, Any]:
    """生成可直接下载供现场参考的标准运行模型 JSON 与四遥点表 CSV 模板。"""
    payload = planning_store.default_payload("sample_station")
    payload["diesel_generators"][0].update({"capacity": 100, "power_upper": 100, "power_lower": 20, "cost": 45, "quantity_lower": 2, "quantity_upper": 4})
    payload["wind_turbines"][0].update({"capacity": 50, "cost": 55, "quantity_lower": 1, "quantity_upper": 6, "is_grid_forming": 1})
    payload["photovoltaics"][0].update({"capacity": 50, "cost": 25, "quantity_lower": 1, "quantity_upper": 6})
    payload["storage_pcs"][0].update({"power_capacity": 50, "cost": 18, "quantity_lower": 1, "quantity_upper": 4, "is_grid_forming": 1})
    payload["storage_battery_packs"][0].update({"battery_capacity": 100, "cost": 22, "quantity_lower": 2, "quantity_upper": 8})
    bundle = planning_to_operation(payload, scheme_name="sample_station", station_name="示例微网考察站")
    return {
        "runtime_model": bundle["runtime_model"],
        "point_table_csv": point_table_to_csv(bundle["point_table"]),
    }


def preview_operation_import(
    *,
    runtime_model: Mapping[str, Any] | None = None,
    point_table_csv: str = "",
    station_name: str = "imported_station",
) -> dict[str, Any]:
    """导入前解析预览（不落盘）：返回识别出的设备规格、存量台数与自动补齐项。"""
    if isinstance(runtime_model, Mapping):
        source = runtime_model
    elif point_table_csv.strip():
        source = parse_point_table_csv_to_runtime_model(point_table_csv, station_name=station_name)
    else:
        raise ValueError("请提供 runtime_model JSON 或 point_table_csv 内容")
    converted = operation_to_planning(source, target_scheme_name=station_name or "preview")
    return {
        "conversion_report": converted["conversion_report"],
        "existing_quantities": converted["existing_quantities"],
    }


def build_arg_parser() -> argparse.ArgumentParser:
    """构建规划↔运行模型互转 CLI 参数解析器，支持 --workspace 与 --scene。"""
    parser = argparse.ArgumentParser(description="Bidirectional model converter between Planning and Operation domains.")
    config.add_workspace_scene_arguments(parser)
    parser.add_argument(
        "--mode",
        choices=["to-operation", "to-planning"],
        default="to-operation",
        help="转换方向：to-operation（规划→运行）或 to-planning（运行→规划）",
    )
    parser.add_argument(
        "--result-file",
        default="opt_results.xlsx",
        help="to-operation 时可选读取的规划结果文件名（默认 opt_results.xlsx）",
    )
    parser.add_argument(
        "--bundle-name",
        default=None,
        help="运行模型包名称（默认 <scene>_op）",
    )
    parser.add_argument(
        "--input",
        type=Path,
        default=None,
        help="to-planning 时输入的 runtime_model.json 或 point_table.csv 文件路径",
    )
    parser.add_argument(
        "--target-scheme",
        default=None,
        help="to-planning 时生成的目标规划方案名",
    )
    parser.add_argument(
        "--template-scheme",
        default=None,
        help="to-planning 时可选复用的 8760 时序模板方案名",
    )
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="目标方案已存在时是否允许覆盖",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    workspace, scene = config.apply_cli_args(args)
    store = planning_store.PlanningStore(root=workspace)

    if args.mode == "to-operation":
        payload = store.read_scheme(scene)
        result_path = store.scheme_dir(scene) / str(args.result_file or "opt_results.xlsx")
        result_rows = estimate._load_planning_result_rows(result_path) if result_path.exists() else None
        bundle = planning_to_operation(
            payload,
            scheme_name=scene,
            planning_result_rows=result_rows,
            result_filename=result_path.name if result_path.exists() else "",
        )
        saved = save_operation_bundle(store, scene, bundle, bundle_name=args.bundle_name)
        print(json.dumps(saved, ensure_ascii=False, indent=2))
        return 0

    # to-planning 模式
    if args.input is not None:
        raw_text = args.input.read_text(encoding="utf-8")
        if args.input.suffix.lower() == ".csv":
            runtime_model = parse_point_table_csv_to_runtime_model(raw_text, station_name=args.input.stem)
        else:
            runtime_model = json.loads(raw_text)
    else:
        bundle_name = args.bundle_name or f"{scene}_op"
        runtime_model = load_operation_bundle(store, scene, bundle_name)
    target_name = args.target_scheme or f"{scene}_from_op"
    res = create_planning_scheme_from_operation(
        store,
        runtime_model,
        target_scheme_name=target_name,
        template_scheme=args.template_scheme,
        overwrite=bool(args.overwrite),
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
