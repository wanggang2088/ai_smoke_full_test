"""ScreenshotManager 单元测试（ADB 调用已 mock）"""

from __future__ import annotations

import base64
import subprocess
from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock, patch, mock_open

import pytest

from autoglm_test.exceptions import DeviceConnectionError
from autoglm_test.models import Screenshot
from autoglm_test.screenshot import ScreenshotManager, _sanitize_label


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def tmp_output(tmp_path):
    """提供临时输出目录。"""
    return str(tmp_path / "output")


@pytest.fixture
def manager(tmp_output):
    """创建不指定 device_id 的 ScreenshotManager。"""
    return ScreenshotManager(output_dir=tmp_output)


@pytest.fixture
def manager_with_device(tmp_output):
    """创建指定 device_id 的 ScreenshotManager。"""
    return ScreenshotManager(output_dir=tmp_output, device_id="emulator-5554")


# ---------------------------------------------------------------------------
# _sanitize_label 辅助函数测试
# ---------------------------------------------------------------------------

class TestSanitizeLabel:
    def test_normal_label(self):
        assert _sanitize_label("step1") == "step1"

    def test_label_with_spaces(self):
        assert _sanitize_label("my step") == "my_step"

    def test_label_with_special_chars(self):
        assert _sanitize_label('a:b*c?"d') == "a_b_c_d"

    def test_empty_label(self):
        assert _sanitize_label("") == "unnamed"


# ---------------------------------------------------------------------------
# capture 方法测试
# ---------------------------------------------------------------------------

PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16


class TestCapture:
    @patch("autoglm_test.screenshot.subprocess.run")
    def test_capture_saves_file_and_returns_screenshot(self, mock_run, manager, tmp_output):
        """capture 应通过 ADB 截图、保存文件并返回 Screenshot 对象。"""
        # 让 adb pull 实际写入一个假 PNG 文件
        def side_effect(*args, **kwargs):
            cmd = args[0]
            if "pull" in cmd:
                # 模拟 adb pull 写入文件
                local = cmd[-1]
                Path(local).parent.mkdir(parents=True, exist_ok=True)
                Path(local).write_bytes(PNG_BYTES)
            return MagicMock(returncode=0)

        mock_run.side_effect = side_effect

        result = manager.capture("login_page")

        assert isinstance(result, Screenshot)
        assert result.label == "login_page"
        assert "login_page" in result.path
        assert result.base64_content == base64.b64encode(PNG_BYTES).decode("utf-8")
        assert isinstance(result.timestamp, datetime)
        # 应调用 3 次 adb: screencap, pull, rm
        assert mock_run.call_count == 3

    @patch("autoglm_test.screenshot.subprocess.run")
    def test_capture_with_device_id(self, mock_run, manager_with_device, tmp_output):
        """指定 device_id 时，ADB 命令应包含 -s 参数。"""
        def side_effect(*args, **kwargs):
            cmd = args[0]
            if "pull" in cmd:
                local = cmd[-1]
                Path(local).parent.mkdir(parents=True, exist_ok=True)
                Path(local).write_bytes(PNG_BYTES)
            return MagicMock(returncode=0)

        mock_run.side_effect = side_effect

        manager_with_device.capture("test")

        first_call_cmd = mock_run.call_args_list[0][0][0]
        assert "-s" in first_call_cmd
        assert "emulator-5554" in first_call_cmd

    @patch("autoglm_test.screenshot.subprocess.run")
    def test_capture_adb_failure_raises_device_error(self, mock_run, manager):
        """ADB 命令失败时应抛出 DeviceConnectionError。"""
        mock_run.side_effect = subprocess.CalledProcessError(
            1, "adb", stderr=b"error: device not found"
        )

        with pytest.raises(DeviceConnectionError, match="ADB 截图失败"):
            manager.capture("fail_test")

    @patch("autoglm_test.screenshot.subprocess.run")
    def test_capture_adb_timeout_raises_device_error(self, mock_run, manager):
        """ADB 命令超时时应抛出 DeviceConnectionError。"""
        mock_run.side_effect = subprocess.TimeoutExpired("adb", 30)

        with pytest.raises(DeviceConnectionError, match="ADB 命令超时"):
            manager.capture("timeout_test")

    @patch("autoglm_test.screenshot.subprocess.run")
    def test_capture_adb_not_found_raises_device_error(self, mock_run, manager):
        """adb 不在 PATH 中时应抛出 DeviceConnectionError。"""
        mock_run.side_effect = FileNotFoundError("adb not found")

        with pytest.raises(DeviceConnectionError, match="未找到 adb 命令"):
            manager.capture("no_adb")


# ---------------------------------------------------------------------------
# get_latest 方法测试
# ---------------------------------------------------------------------------

class TestGetLatest:
    def test_get_latest_initially_none(self, manager):
        """初始状态下 get_latest 应返回 None。"""
        assert manager.get_latest() is None

    @patch("autoglm_test.screenshot.subprocess.run")
    def test_get_latest_after_capture(self, mock_run, manager):
        """capture 后 get_latest 应返回最近的截图。"""
        def side_effect(*args, **kwargs):
            cmd = args[0]
            if "pull" in cmd:
                local = cmd[-1]
                Path(local).parent.mkdir(parents=True, exist_ok=True)
                Path(local).write_bytes(PNG_BYTES)
            return MagicMock(returncode=0)

        mock_run.side_effect = side_effect

        s1 = manager.capture("first")
        assert manager.get_latest() is s1

        s2 = manager.capture("second")
        assert manager.get_latest() is s2


# ---------------------------------------------------------------------------
# 目录结构组织测试
# ---------------------------------------------------------------------------

class TestDirectoryStructure:
    @patch("autoglm_test.screenshot.subprocess.run")
    def test_capture_with_context_creates_nested_dirs(self, mock_run, manager, tmp_output):
        """设置 case/step 上下文后，截图应保存在嵌套目录中。"""
        def side_effect(*args, **kwargs):
            cmd = args[0]
            if "pull" in cmd:
                local = cmd[-1]
                Path(local).parent.mkdir(parents=True, exist_ok=True)
                Path(local).write_bytes(PNG_BYTES)
            return MagicMock(returncode=0)

        mock_run.side_effect = side_effect

        manager.set_context(case_id="TC001", step_label="step_1")
        result = manager.capture("after_click")

        result_path = Path(result.path)
        # 路径应包含 screenshots/TC001/step_1/
        assert "TC001" in str(result_path)
        assert "step_1" in str(result_path)
        assert result_path.name.endswith(".png")

    @patch("autoglm_test.screenshot.subprocess.run")
    def test_capture_without_context_saves_to_root(self, mock_run, manager, tmp_output):
        """未设置上下文时，截图应保存在 screenshots 根目录。"""
        def side_effect(*args, **kwargs):
            cmd = args[0]
            if "pull" in cmd:
                local = cmd[-1]
                Path(local).parent.mkdir(parents=True, exist_ok=True)
                Path(local).write_bytes(PNG_BYTES)
            return MagicMock(returncode=0)

        mock_run.side_effect = side_effect

        result = manager.capture("root_shot")
        # 父目录应该是 screenshots 本身
        assert Path(result.path).parent == Path(tmp_output) / "screenshots"

    @patch("autoglm_test.screenshot.subprocess.run")
    def test_filename_contains_label_and_timestamp(self, mock_run, manager):
        """文件名应包含时间戳和标签信息。"""
        def side_effect(*args, **kwargs):
            cmd = args[0]
            if "pull" in cmd:
                local = cmd[-1]
                Path(local).parent.mkdir(parents=True, exist_ok=True)
                Path(local).write_bytes(PNG_BYTES)
            return MagicMock(returncode=0)

        mock_run.side_effect = side_effect

        result = manager.capture("my_label")
        filename = Path(result.path).name
        assert "my_label" in filename
        assert filename.endswith(".png")
        # 时间戳格式 YYYYMMDD_HHMMSS
        assert len(filename.split("_")) >= 3
