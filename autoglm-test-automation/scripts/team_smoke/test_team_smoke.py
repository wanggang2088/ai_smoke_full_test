"""test_team_smoke.py — team_smoke.py 单元测试

测试 check_device_health 和 print_summary 的核心逻辑。
"""

from __future__ import annotations

import asyncio
from datetime import datetime
from io import StringIO
from unittest.mock import AsyncMock, patch

import pytest

from scripts.team_smoke.models import (
    DeviceConfig,
    FlashResult,
    SmokeResult,
    TestResult,
)
from scripts.team_smoke.team_smoke import check_device_health, print_summary


# ============================================================
# check_device_health 测试
# ============================================================


class TestCheckDeviceHealth:
    """设备健康检查测试"""

    def _make_devices(self) -> list[DeviceConfig]:
        """创建测试用设备列表"""
        return [
            DeviceConfig(serial="MTK001", platform="mtk", role="mtk_a"),
            DeviceConfig(serial="QC001", platform="qualcomm", role="qcm_a"),
            DeviceConfig(serial="SPRD001", platform="spreadtrum", role="sprd_a"),
        ]

    @pytest.mark.asyncio
    async def test_all_devices_online(self):
        """所有设备在线时返回完整列表"""
        devices = self._make_devices()
        adb_output = (
            "List of devices attached\n"
            "MTK001\tdevice\n"
            "QC001\tdevice\n"
            "SPRD001\tdevice\n"
        )

        with patch("asyncio.create_subprocess_shell") as mock_proc:
            proc_mock = AsyncMock()
            proc_mock.communicate.return_value = (
                adb_output.encode("utf-8"),
                b"",
            )
            proc_mock.returncode = 0
            mock_proc.return_value = proc_mock

            result = await check_device_health(devices)

        assert len(result) == 3
        assert {d.serial for d in result} == {"MTK001", "QC001", "SPRD001"}

    @pytest.mark.asyncio
    async def test_partial_devices_online(self):
        """部分设备离线时只返回在线设备"""
        devices = self._make_devices()
        adb_output = (
            "List of devices attached\n"
            "MTK001\tdevice\n"
            "QC001\toffline\n"
            "SPRD001\tdevice\n"
        )

        with patch("asyncio.create_subprocess_shell") as mock_proc:
            proc_mock = AsyncMock()
            proc_mock.communicate.return_value = (
                adb_output.encode("utf-8"),
                b"",
            )
            proc_mock.returncode = 0
            mock_proc.return_value = proc_mock

            result = await check_device_health(devices)

        assert len(result) == 2
        assert {d.serial for d in result} == {"MTK001", "SPRD001"}

    @pytest.mark.asyncio
    async def test_no_devices_online(self):
        """所有设备离线时返回空列表"""
        devices = self._make_devices()
        adb_output = "List of devices attached\n"

        with patch("asyncio.create_subprocess_shell") as mock_proc:
            proc_mock = AsyncMock()
            proc_mock.communicate.return_value = (
                adb_output.encode("utf-8"),
                b"",
            )
            proc_mock.returncode = 0
            mock_proc.return_value = proc_mock

            result = await check_device_health(devices)

        assert len(result) == 0

    @pytest.mark.asyncio
    async def test_adb_timeout(self):
        """adb devices 超时时返回空列表"""
        devices = self._make_devices()

        with patch("asyncio.create_subprocess_shell") as mock_proc:
            proc_mock = AsyncMock()
            proc_mock.communicate.side_effect = asyncio.TimeoutError()
            mock_proc.return_value = proc_mock

            # Patch wait_for to propagate the timeout
            with patch("asyncio.wait_for", side_effect=asyncio.TimeoutError()):
                result = await check_device_health(devices)

        assert len(result) == 0

    @pytest.mark.asyncio
    async def test_unauthorized_device_excluded(self):
        """unauthorized 状态的设备不应被包含"""
        devices = self._make_devices()
        adb_output = (
            "List of devices attached\n"
            "MTK001\tdevice\n"
            "QC001\tunauthorized\n"
            "SPRD001\tdevice\n"
        )

        with patch("asyncio.create_subprocess_shell") as mock_proc:
            proc_mock = AsyncMock()
            proc_mock.communicate.return_value = (
                adb_output.encode("utf-8"),
                b"",
            )
            proc_mock.returncode = 0
            mock_proc.return_value = proc_mock

            result = await check_device_health(devices)

        assert len(result) == 2
        serials = {d.serial for d in result}
        assert "QC001" not in serials

    @pytest.mark.asyncio
    async def test_platform_coverage_warning(self, caplog):
        """缺少平台时应记录 warning"""
        devices = [
            DeviceConfig(serial="MTK001", platform="mtk", role="mtk_a"),
            DeviceConfig(serial="MTK002", platform="mtk", role="mtk_b"),
        ]
        adb_output = (
            "List of devices attached\n"
            "MTK001\tdevice\n"
            "MTK002\tdevice\n"
        )

        with patch("asyncio.create_subprocess_shell") as mock_proc:
            proc_mock = AsyncMock()
            proc_mock.communicate.return_value = (
                adb_output.encode("utf-8"),
                b"",
            )
            proc_mock.returncode = 0
            mock_proc.return_value = proc_mock

            import logging
            with caplog.at_level(logging.WARNING):
                result = await check_device_health(devices)

        assert len(result) == 2
        assert any("平台覆盖不完整" in record.message for record in caplog.records)


# ============================================================
# print_summary 测试
# ============================================================


class TestPrintSummary:
    """报告输出测试"""

    def _make_smoke_result(
        self,
        flash_statuses: list[str] | None = None,
        test_passed: int = 5,
        test_failed: int = 1,
        test_error: int = 0,
    ) -> SmokeResult:
        """创建测试用 SmokeResult"""
        if flash_statuses is None:
            flash_statuses = ["success", "skipped", "failed"]

        flash_results = []
        for i, status in enumerate(flash_statuses):
            flash_results.append(
                FlashResult(
                    serial=f"DEV{i:03d}",
                    status=status,
                    message=f"msg_{status}",
                    rom_version="V1.0-tOS16.1.0.026SP01" if status != "failed" else None,
                    duration_seconds=60.0,
                )
            )

        test_results = [
            TestResult(
                device_id="DEV000",
                status="passed" if test_failed == 0 and test_error == 0 else "failed",
                passed=test_passed,
                failed=test_failed,
                error=test_error,
            )
        ]

        return SmokeResult(
            flash_results=flash_results,
            test_results=test_results,
            start_time=datetime(2025, 1, 15, 10, 0, 0),
            end_time=datetime(2025, 1, 15, 10, 50, 0),
            track="TEST",
        )

    def test_print_summary_basic(self, capsys):
        """基本报告输出包含关键信息"""
        result = self._make_smoke_result()
        print_summary(result)

        captured = capsys.readouterr()
        assert "冒烟执行报告" in captured.out
        assert "TEST" in captured.out
        assert "✅" in captured.out
        assert "⏭️" in captured.out
        assert "❌" in captured.out

    def test_print_summary_all_success(self, capsys):
        """全部成功时显示正确"""
        result = self._make_smoke_result(
            flash_statuses=["success", "success"],
            test_passed=10,
            test_failed=0,
            test_error=0,
        )
        print_summary(result)

        captured = capsys.readouterr()
        assert "2/2 成功/跳过" in captured.out
        assert "100.0%" in captured.out

    def test_print_summary_no_test_results(self, capsys):
        """无测试结果时显示提示"""
        result = SmokeResult(
            flash_results=[
                FlashResult(serial="DEV000", status="failed", message="刷机失败")
            ],
            test_results=[],
            start_time=datetime(2025, 1, 15, 10, 0, 0),
            end_time=datetime(2025, 1, 15, 10, 5, 0),
            track="TEST",
        )
        print_summary(result)

        captured = capsys.readouterr()
        assert "无测试结果" in captured.out

    def test_print_summary_duration(self, capsys):
        """耗时计算正确"""
        result = self._make_smoke_result()
        print_summary(result)

        captured = capsys.readouterr()
        # 50 minutes = 3000s
        assert "3000s" in captured.out
        assert "50.0min" in captured.out

    def test_print_summary_pass_rate(self, capsys):
        """通过率计算正确"""
        result = self._make_smoke_result(
            flash_statuses=["success"],
            test_passed=8,
            test_failed=2,
            test_error=0,
        )
        print_summary(result)

        captured = capsys.readouterr()
        assert "80.0%" in captured.out
        assert "8/10" in captured.out
