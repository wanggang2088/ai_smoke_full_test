"""YAML 配置加载与解析

提供 load_config() 函数，将 team_smoke.yaml 解析为 SmokeConfig dataclass 实例。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

try:
    from .models import DeviceConfig, RomSourceConfig, SmokeConfig, StrategyConfig
except ImportError:
    from models import DeviceConfig, RomSourceConfig, SmokeConfig, StrategyConfig


class ConfigError(Exception):
    """配置文件解析错误"""

    pass


def load_config(path: Path) -> SmokeConfig:
    """加载并解析 team_smoke.yaml 配置文件

    Args:
        path: YAML 配置文件路径

    Returns:
        解析后的 SmokeConfig 实例

    Raises:
        ConfigError: 配置文件不存在、格式错误或必填字段缺失
        ValueError: 字段值不合法（由 dataclass __post_init__ 校验抛出）
    """
    if not path.exists():
        raise ConfigError(f"配置文件不存在: {path}")

    try:
        with open(path, "r", encoding="utf-8") as f:
            raw = yaml.safe_load(f)
    except yaml.YAMLError as e:
        raise ConfigError(f"YAML 解析失败: {e}") from e

    if not isinstance(raw, dict):
        raise ConfigError("配置文件顶层必须是一个映射（dict）")

    # 解析必填字段: team
    team = raw.get("team")
    if not team:
        raise ConfigError("缺少必填字段: team")

    # 解析 devices（必填）
    devices = _parse_devices(raw)

    # 解析 rom_source（必填）
    rom_source = _parse_rom_source(raw)

    # 解析 strategy（可选，有默认值）
    strategy = _parse_strategy(raw)

    # 解析可选顶层字段
    track = raw.get("track", "TEST")
    work_dir = Path(raw["work_dir"]) if "work_dir" in raw else Path("D:/team_smoke_workdir")
    suite_path = raw.get("suite_path", "test_cases/smoke_suite.yaml")
    output_dir = raw.get("output_dir", "test_results")
    tos_version = raw.get("tos_version")  # 可选，如 "tOS17"

    return SmokeConfig(
        team=team,
        devices=devices,
        rom_source=rom_source,
        strategy=strategy,
        track=track,
        work_dir=work_dir,
        suite_path=suite_path,
        output_dir=output_dir,
        tos_version=tos_version,
    )


def _parse_devices(raw: dict[str, Any]) -> list[DeviceConfig]:
    """解析 devices 列表

    Raises:
        ConfigError: devices 字段缺失、非列表或为空
        ValueError: 单个设备配置不合法
    """
    devices_raw = raw.get("devices")
    if devices_raw is None:
        raise ConfigError("缺少必填字段: devices")
    if not isinstance(devices_raw, list):
        raise ConfigError("devices 必须是一个列表")
    if len(devices_raw) == 0:
        raise ConfigError("devices 列表不能为空")

    devices: list[DeviceConfig] = []
    for i, item in enumerate(devices_raw):
        if not isinstance(item, dict):
            raise ConfigError(f"devices[{i}] 必须是一个映射（dict）")

        serial = item.get("serial")
        if not serial:
            raise ConfigError(f"devices[{i}] 缺少必填字段: serial")

        platform = item.get("platform")
        if not platform:
            raise ConfigError(f"devices[{i}] 缺少必填字段: platform")

        role = item.get("role")
        if not role:
            raise ConfigError(f"devices[{i}] 缺少必填字段: role")

        case_filter = item.get("case_filter")

        devices.append(
            DeviceConfig(
                serial=serial,
                platform=platform,
                role=role,
                case_filter=case_filter,
            )
        )

    return devices


def _parse_rom_source(raw: dict[str, Any]) -> RomSourceConfig:
    """解析 rom_source 配置

    Raises:
        ConfigError: rom_source 字段缺失或子字段缺失
        ValueError: UNC 路径格式不合法或 brands 为空
    """
    rom_raw = raw.get("rom_source")
    if rom_raw is None:
        raise ConfigError("缺少必填字段: rom_source")
    if not isinstance(rom_raw, dict):
        raise ConfigError("rom_source 必须是一个映射（dict）")

    primary = rom_raw.get("primary")
    if not primary:
        raise ConfigError("rom_source 缺少必填字段: primary")

    fallback = rom_raw.get("fallback")
    if not fallback:
        raise ConfigError("rom_source 缺少必填字段: fallback")

    brands = rom_raw.get("brands")
    if not brands:
        raise ConfigError("rom_source 缺少必填字段: brands")
    if not isinstance(brands, list):
        raise ConfigError("rom_source.brands 必须是一个列表")

    return RomSourceConfig(primary=primary, fallback=fallback, brands=brands,
                           qualcomm_primary=rom_raw.get("qualcomm_primary"))


def _parse_strategy(raw: dict[str, Any]) -> StrategyConfig:
    """解析 strategy 配置，缺失时使用默认值

    Returns:
        StrategyConfig 实例（所有字段都有默认值）
    """
    strategy_raw = raw.get("strategy")
    if strategy_raw is None:
        return StrategyConfig()
    if not isinstance(strategy_raw, dict):
        raise ConfigError("strategy 必须是一个映射（dict）")

    return StrategyConfig(
        flash_concurrency=strategy_raw.get("flash_concurrency", 5),
        api_concurrency_limit=strategy_raw.get("api_concurrency_limit", 5),
        fail_fast=strategy_raw.get("fail_fast", False),
        skip_flash_if_version_match=strategy_raw.get("skip_flash_if_version_match", True),
        flash_root=strategy_raw.get("flash_root", False),
    )
