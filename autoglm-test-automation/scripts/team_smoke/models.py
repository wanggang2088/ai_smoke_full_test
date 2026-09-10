"""Team Smoke MVP 数据模型

定义小组级日常冒烟流程中的配置、刷机结果、测试结果等核心数据结构。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Literal


# 支持的芯片平台枚举值
VALID_PLATFORMS = ("mtk", "qualcomm", "spreadtrum")

# UNC 路径正则：以 \\ 开头（Python 字符串中为 \\\\）
_UNC_PATTERN = re.compile(r"^\\\\[^\\]+\\[^\\]+")


@dataclass
class DeviceConfig:
    """单台设备配置

    Attributes:
        serial: ADB 序列号，用于标识设备
        platform: 芯片平台 (mtk | qualcomm | spreadtrum)
        role: 标识用途，如 mtk_baseline_a
        case_filter: 用例过滤条件 {tags, priority}
    """

    serial: str
    platform: str
    role: str
    case_filter: dict | None = None

    def __post_init__(self) -> None:
        if not self.serial or not self.serial.strip():
            raise ValueError("DeviceConfig.serial 不能为空")
        self.serial = self.serial.strip()

        if not self.role or not self.role.strip():
            raise ValueError("DeviceConfig.role 不能为空")
        self.role = self.role.strip()

        if self.platform not in VALID_PLATFORMS:
            raise ValueError(
                f"DeviceConfig.platform 必须是 {VALID_PLATFORMS} 之一，"
                f"实际值: '{self.platform}'"
            )


@dataclass
class RomSourceConfig:
    """ROM 来源配置

    Attributes:
        primary: 主站 UNC 路径（MTK/展锐），如 \\\\10.150.98.24\\sw_ver_sh
        fallback: 备站 UNC 路径，如 \\\\10.205.4.40\\sw_version\\CI
        brands: 支持的品牌列表，如 [TECNO, INFINIX]
        qualcomm_primary: 高通平台主站 UNC 路径（可选），如 \\\\10.150.98.24\\sw_ver_qcomst
    """

    primary: str
    fallback: str
    brands: list[str]
    qualcomm_primary: str | None = None

    def __post_init__(self) -> None:
        if not _UNC_PATTERN.match(self.primary):
            raise ValueError(
                f"RomSourceConfig.primary 必须是合法 UNC 路径（以 \\\\ 开头），"
                f"实际值: '{self.primary}'"
            )
        if not _UNC_PATTERN.match(self.fallback):
            raise ValueError(
                f"RomSourceConfig.fallback 必须是合法 UNC 路径（以 \\\\ 开头），"
                f"实际值: '{self.fallback}'"
            )
        if self.qualcomm_primary and not _UNC_PATTERN.match(self.qualcomm_primary):
            raise ValueError(
                f"RomSourceConfig.qualcomm_primary 必须是合法 UNC 路径（以 \\\\ 开头），"
                f"实际值: '{self.qualcomm_primary}'"
            )
        if not self.brands:
            raise ValueError("RomSourceConfig.brands 不能为空")


@dataclass
class StrategyConfig:
    """执行策略配置

    Attributes:
        flash_concurrency: 刷机并发数，默认 5
        api_concurrency_limit: API 并发上限，默认 5
        fail_fast: 是否快速失败（一台失败即终止全部），默认 False
        skip_flash_if_version_match: 版本一致时跳过刷机，默认 True
        flash_root: 是否刷 root 版本（日版本 True，周版本 False），默认 False
    """

    flash_concurrency: int = 5
    api_concurrency_limit: int = 5
    fail_fast: bool = False
    skip_flash_if_version_match: bool = True
    flash_root: bool = False


@dataclass
class FlashResult:
    """单台设备刷机结果

    Attributes:
        serial: ADB 序列号
        status: 刷机状态 (success | skipped | failed)
        message: 结果描述信息
        rom_version: 目标 ROM 版本号（可选）
        duration_seconds: 刷机耗时（秒）
    """

    serial: str
    status: Literal["success", "skipped", "failed"]
    message: str
    rom_version: str | None = None
    duration_seconds: float = 0.0


@dataclass
class TestResult:
    __test__ = False
    """单台设备冒烟测试结果

    Attributes:
        device_id: ADB 序列号
        status: 测试状态 (passed | failed | error)
        passed: 通过用例数
        failed: 失败用例数
        error: 异常用例数
        report_path: 报告文件路径（可选）
    """

    device_id: str
    status: Literal["passed", "failed", "error"]
    passed: int = 0
    failed: int = 0
    error: int = 0
    report_path: str | None = None


@dataclass
class SmokeConfig:
    """冒烟执行总配置（从 team_smoke.yaml 解析）

    Attributes:
        team: 小组名称
        devices: 设备列表
        rom_source: ROM 来源配置
        strategy: 执行策略配置
        track: 版本轨道，MVP 阶段硬编码 TEST
        work_dir: 工作目录
        suite_path: 测试套件 YAML 路径
        output_dir: 测试结果输出目录
    """

    team: str
    devices: list[DeviceConfig]
    rom_source: RomSourceConfig
    strategy: StrategyConfig
    track: str = "TEST"
    work_dir: Path = field(default_factory=lambda: Path("D:/team_smoke_workdir"))
    suite_path: str = "test_cases/smoke_suite.yaml"
    output_dir: str = "test_results"
    tos_version: str | None = None

    def __post_init__(self) -> None:
        # 校验 devices 中 serial 唯一性
        serials = [d.serial for d in self.devices]
        duplicates = [s for s in serials if serials.count(s) > 1]
        if duplicates:
            raise ValueError(
                f"SmokeConfig.devices 中存在重复的 serial: {set(duplicates)}"
            )


@dataclass
class SmokeResult:
    """冒烟执行总结果

    Attributes:
        flash_results: 所有设备的刷机结果
        test_results: 所有设备的测试结果
        start_time: 执行开始时间
        end_time: 执行结束时间
        track: 版本轨道
    """

    flash_results: list[FlashResult]
    test_results: list[TestResult]
    start_time: datetime
    end_time: datetime
    track: str

    @property
    def flash_success_count(self) -> int:
        """刷机成功（含跳过）的设备数量"""
        return sum(
            1 for r in self.flash_results if r.status in ("success", "skipped")
        )

    @property
    def test_pass_rate(self) -> float:
        """冒烟测试通过率（通过用例数 / 总用例数）

        Returns:
            通过率 0.0~1.0，无用例时返回 0.0
        """
        total = sum(r.passed + r.failed + r.error for r in self.test_results)
        if total == 0:
            return 0.0
        passed = sum(r.passed for r in self.test_results)
        return passed / total
