"""全局工作空间（workspace）与默认场景（scene）统一配置模块。

使用约定：
1. 本模块提供默认配置值 `WORKSPACE` 与 `SCENE`，项目内部模块统一从此读取，避免在业务代码中写死路径或场景名。
2. 每个 CLI 入口程序均通过 `add_workspace_scene_arguments(parser)` 与 `apply_cli_args(args)` 支持带参数运行：
   - 命令行显式指定 `--workspace` / `--scene` 时，优先使用指定值；
   - 未指定时，自动回落至环境变量（可选）或本模块中的 `WORKSPACE` / `SCENE` 默认值。
"""

from __future__ import annotations

import argparse
import os
from pathlib import Path
from typing import Any


# 项目根目录
PROJECT_ROOT: Path = Path(__file__).resolve().parent

# 默认工作空间目录（可写相对 PROJECT_ROOT 的路径或绝对路径）
WORKSPACE: str = str(PROJECT_ROOT / "planning_schemes")

# 默认场景 / 方案名称
SCENE: str = "azhongshan"

# 进程级运行时覆盖值（由各入口程序解析 CLI 参数后写入）
_RUNTIME_WORKSPACE: Path | None = None
_RUNTIME_SCENE: str | None = None


def _resolve_path(value: str | Path) -> Path:
    """将配置或传入的工作空间路径规范化为绝对 Path（相对路径基于 PROJECT_ROOT 解析）。"""
    path = Path(value).expanduser()
    if not path.is_absolute():
        path = PROJECT_ROOT / path
    return path.resolve()


def _clean_text(value: Any) -> str:
    """去除首尾空白并安全转换为字符串。"""
    if value is None:
        return ""
    return str(value).strip()


def get_workspace(override: str | Path | None = None) -> Path:
    """获取当前生效的 workspace 目录路径。

    优先级：显式参数 override > CLI 运行时覆盖 > 环境变量 POWER_PLAN_WORKSPACE > config.WORKSPACE。
    """
    if override is not None and _clean_text(override):
        return _resolve_path(override)
    if _RUNTIME_WORKSPACE is not None:
        return _RUNTIME_WORKSPACE
    env_val = _clean_text(os.environ.get("POWER_PLAN_WORKSPACE"))
    if env_val:
        return _resolve_path(env_val)
    return _resolve_path(WORKSPACE)


def get_scene(override: str | None = None) -> str:
    """获取当前生效的 scene 场景名称。

    优先级：显式参数 override > CLI 运行时覆盖 > 环境变量 POWER_PLAN_SCENE > config.SCENE。
    """
    if override is not None and _clean_text(override):
        return _clean_text(override)
    if _RUNTIME_SCENE is not None:
        return _RUNTIME_SCENE
    env_val = _clean_text(os.environ.get("POWER_PLAN_SCENE"))
    if env_val:
        return env_val
    return _clean_text(SCENE)


def resolve_workspace_and_scene(
    workspace: str | Path | None = None,
    scene: str | None = None,
) -> tuple[Path, str]:
    """统一解析当前生效的 (workspace, scene) 二元组。"""
    return get_workspace(workspace), get_scene(scene)


def resolve_scene_dir(
    workspace: str | Path | None = None,
    scene: str | None = None,
) -> Path:
    """返回指定或默认场景所在的完整目录路径（workspace / scene）。"""
    ws, sc = resolve_workspace_and_scene(workspace, scene)
    return (ws / sc).resolve()


def resolve_scene_workbook(
    workspace: str | Path | None = None,
    scene: str | None = None,
    filename: str = "parameters.xlsx",
) -> Path:
    """返回指定或默认场景下的工作簿路径（默认 parameters.xlsx）。"""
    return resolve_scene_dir(workspace, scene) / filename


def apply_runtime_config(
    workspace: str | Path | None = None,
    scene: str | None = None,
) -> tuple[Path, str]:
    """根据入口程序传入的参数更新进程级运行时配置。

    - 传入非空值时覆盖运行时配置；
    - 传入 None 或空字符串时保留默认回落逻辑（读取 config.py 静态配置）。
    """
    global _RUNTIME_WORKSPACE, _RUNTIME_SCENE
    if workspace is not None and _clean_text(workspace):
        _RUNTIME_WORKSPACE = _resolve_path(workspace)
    if scene is not None and _clean_text(scene):
        _RUNTIME_SCENE = _clean_text(scene)
    return get_workspace(), get_scene()


def reset_runtime_config() -> None:
    """重置进程级运行时覆盖，恢复直接读取 config.py 静态默认值（主要用于单元测试）。"""
    global _RUNTIME_WORKSPACE, _RUNTIME_SCENE
    _RUNTIME_WORKSPACE = None
    _RUNTIME_SCENE = None


def add_workspace_scene_arguments(parser: argparse.ArgumentParser) -> argparse.ArgumentParser:
    """向任意入口程序的 ArgumentParser 统一注册 --workspace 与 --scene 参数。"""
    parser.add_argument(
        "-w",
        "--workspace",
        dest="workspace",
        default=None,
        help="工作空间目录（未指定时默认读取 config.py 中的 WORKSPACE）",
    )
    parser.add_argument(
        "-s",
        "--scene",
        dest="scene",
        default=None,
        help="目标场景/方案名称（未指定时默认读取 config.py 中的 SCENE）",
    )
    return parser


def apply_cli_args(args: argparse.Namespace) -> tuple[Path, str]:
    """将 argparse 解析结果中的 workspace / scene 应用到运行时配置并返回最终生效值。"""
    return apply_runtime_config(
        workspace=getattr(args, "workspace", None),
        scene=getattr(args, "scene", None),
    )


def as_dict() -> dict[str, str]:
    """返回当前生效配置摘要字典，便于接口展示与日志输出。"""
    return {
        "workspace": str(get_workspace()),
        "scene": get_scene(),
    }


__all__ = [
    "PROJECT_ROOT",
    "WORKSPACE",
    "SCENE",
    "get_workspace",
    "get_scene",
    "resolve_workspace_and_scene",
    "resolve_scene_dir",
    "resolve_scene_workbook",
    "apply_runtime_config",
    "reset_runtime_config",
    "add_workspace_scene_arguments",
    "apply_cli_args",
    "as_dict",
]
