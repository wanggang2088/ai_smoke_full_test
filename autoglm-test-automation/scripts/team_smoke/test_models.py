"""models.py 单元测试"""

import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import pytest
from scripts.team_smoke.models import (
    DeviceConfig,
    FlashResult,
    RomSourceConfig,
    SmokeConfig,
    SmokeResult,
    StrategyConfig,
    TestResult,
)


# === DeviceConfig 测试 ===


class TestDeviceConfig:
    def test_valid_creation(self):
        dc = DeviceConfig(serial="ABC001", platform="mtk", role="mtk_baseline_a")
        assert dc.serial == "ABC001"
        assert dc.platform == "mtk"
        assert dc.role == "mtk_baseline_a"
        assert dc.case_filter is None

    def test_valid_with_case_filter(self):
        dc = DeviceConfig(
            serial="QC001",
            platform="qualcomm",
            role="qcm_baseline",
            case_filter={"priority": ["P0", "P1"], "tags": ["smoke"]},
        )
        assert dc.case_filter == {"priority": ["P0", "P1"], "tags": ["smoke"]}

    def test_all_valid_platforms(self):
        for platform in ("mtk", "qualcomm", "spreadtrum"):
            dc = DeviceConfig(serial="DEV001", platform=platform, role="test")
            assert dc.platform == platform

    def test_empty_serial_raises(self):
        with pytest.raises(ValueError, match="serial 不能为空"):
            DeviceConfig(serial="", platform="mtk", role="test")

    def test_whitespace_serial_raises(self):
        with pytest.raises(ValueError, match="serial 不能为空"):
            DeviceConfig(serial="   ", platform="mtk", role="test")

    def test_invalid_platform_raises(self):
        with pytest.raises(ValueError, match="platform 必须是"):
            DeviceConfig(serial="DEV001", platform="intel", role="test")

    def test_empty_role_raises(self):
        with pytest.raises(ValueError, match="role 不能为空"):
            DeviceConfig(serial="DEV001", platform="mtk", role="")

    def test_serial_stripped(self):
        dc = DeviceConfig(serial="  ABC001  ", platform="mtk", role="test")
        assert dc.serial == "ABC001"


# === RomSourceConfig 测试 ===


class TestRomSourceConfig:
    def test_valid_creation(self):
        rc = RomSourceConfig(
            primary="\\\\10.150.98.24\\sw_ver_sh",
            fallback="\\\\10.205.4.40\\sw_version\\CI",
            brands=["TECNO", "INFINIX"],
        )
        assert rc.primary == "\\\\10.150.98.24\\sw_ver_sh"
        assert rc.brands == ["TECNO", "INFINIX"]

    def test_invalid_primary_raises(self):
        with pytest.raises(ValueError, match="primary 必须是合法 UNC 路径"):
            RomSourceConfig(
                primary="C:\\local\\path",
                fallback="\\\\10.205.4.40\\sw_version\\CI",
                brands=["TECNO"],
            )

    def test_invalid_fallback_raises(self):
        with pytest.raises(ValueError, match="fallback 必须是合法 UNC 路径"):
            RomSourceConfig(
                primary="\\\\10.150.98.24\\sw_ver_sh",
                fallback="/unix/path",
                brands=["TECNO"],
            )

    def test_empty_brands_raises(self):
        with pytest.raises(ValueError, match="brands 不能为空"):
            RomSourceConfig(
                primary="\\\\10.150.98.24\\sw_ver_sh",
                fallback="\\\\10.205.4.40\\sw_version\\CI",
                brands=[],
            )


# === StrategyConfig 测试 ===


class TestStrategyConfig:
    def test_defaults(self):
        sc = StrategyConfig()
        assert sc.flash_concurrency == 5
        assert sc.api_concurrency_limit == 5
        assert sc.fail_fast is False
        assert sc.skip_flash_if_version_match is True

    def test_custom_values(self):
        sc = StrategyConfig(flash_concurrency=3, fail_fast=True)
        assert sc.flash_concurrency == 3
        assert sc.fail_fast is True


# === FlashResult 测试 ===


class TestFlashResult:
    def test_success(self):
        fr = FlashResult(
            serial="ABC001",
            status="success",
            message="刷机成功",
            rom_version="V1.0.0",
            duration_seconds=120.5,
        )
        assert fr.status == "success"
        assert fr.rom_version == "V1.0.0"

    def test_skipped(self):
        fr = FlashResult(serial="ABC001", status="skipped", message="版本一致")
        assert fr.duration_seconds == 0.0

    def test_failed(self):
        fr = FlashResult(serial="ABC001", status="failed", message="rc=1")
        assert fr.rom_version is None


# === TestResult 测试 ===


class TestTestResult:
    def test_passed(self):
        tr = TestResult(device_id="ABC001", status="passed", passed=10, failed=0)
        assert tr.error == 0
        assert tr.report_path is None

    def test_with_report(self):
        tr = TestResult(
            device_id="ABC001",
            status="failed",
            passed=8,
            failed=2,
            report_path="results/report.json",
        )
        assert tr.report_path == "results/report.json"


# === SmokeConfig 测试 ===


class TestSmokeConfig:
    def _make_devices(self, serials=None):
        serials = serials or ["DEV001", "DEV002"]
        return [
            DeviceConfig(serial=s, platform="mtk", role=f"role_{i}")
            for i, s in enumerate(serials)
        ]

    def _make_rom_source(self):
        return RomSourceConfig(
            primary="\\\\10.150.98.24\\sw_ver_sh",
            fallback="\\\\10.205.4.40\\sw_version\\CI",
            brands=["TECNO"],
        )

    def test_valid_creation(self):
        cfg = SmokeConfig(
            team="系统应用一组",
            devices=self._make_devices(),
            rom_source=self._make_rom_source(),
            strategy=StrategyConfig(),
        )
        assert cfg.team == "系统应用一组"
        assert cfg.track == "TEST"

    def test_duplicate_serial_raises(self):
        with pytest.raises(ValueError, match="重复的 serial"):
            SmokeConfig(
                team="test",
                devices=self._make_devices(["DEV001", "DEV001"]),
                rom_source=self._make_rom_source(),
                strategy=StrategyConfig(),
            )


# === SmokeResult 测试 ===


class TestSmokeResult:
    def test_flash_success_count(self):
        result = SmokeResult(
            flash_results=[
                FlashResult(serial="A", status="success", message="ok"),
                FlashResult(serial="B", status="skipped", message="same version"),
                FlashResult(serial="C", status="failed", message="error"),
            ],
            test_results=[],
            start_time=datetime(2025, 1, 1, 8, 0),
            end_time=datetime(2025, 1, 1, 9, 0),
            track="TEST",
        )
        assert result.flash_success_count == 2

    def test_test_pass_rate_all_passed(self):
        result = SmokeResult(
            flash_results=[],
            test_results=[
                TestResult(device_id="A", status="passed", passed=10, failed=0),
                TestResult(device_id="B", status="passed", passed=10, failed=0),
            ],
            start_time=datetime(2025, 1, 1, 8, 0),
            end_time=datetime(2025, 1, 1, 9, 0),
            track="TEST",
        )
        assert result.test_pass_rate == 1.0

    def test_test_pass_rate_partial(self):
        result = SmokeResult(
            flash_results=[],
            test_results=[
                TestResult(device_id="A", status="passed", passed=8, failed=2),
                TestResult(device_id="B", status="failed", passed=6, failed=4),
            ],
            start_time=datetime(2025, 1, 1, 8, 0),
            end_time=datetime(2025, 1, 1, 9, 0),
            track="TEST",
        )
        # total = (8+2) + (6+4) = 20, passed = 8+6 = 14
        assert result.test_pass_rate == pytest.approx(0.7)

    def test_test_pass_rate_no_results(self):
        result = SmokeResult(
            flash_results=[],
            test_results=[],
            start_time=datetime(2025, 1, 1, 8, 0),
            end_time=datetime(2025, 1, 1, 9, 0),
            track="TEST",
        )
        assert result.test_pass_rate == 0.0

    def test_test_pass_rate_with_errors(self):
        result = SmokeResult(
            flash_results=[],
            test_results=[
                TestResult(device_id="A", status="error", passed=5, failed=2, error=3),
            ],
            start_time=datetime(2025, 1, 1, 8, 0),
            end_time=datetime(2025, 1, 1, 9, 0),
            track="TEST",
        )
        # total = 5+2+3 = 10, passed = 5
        assert result.test_pass_rate == pytest.approx(0.5)


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
