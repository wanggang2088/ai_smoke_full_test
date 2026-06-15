"""AutoGLM 测试系统截图管理器

通过 ADB 捕获设备屏幕截图，按用例/步骤组织存储。
"""

from __future__ import annotations

import base64
import os
import re
import subprocess
import time
from datetime import datetime
from pathlib import Path

from autoglm_test.exceptions import DeviceConnectionError
from autoglm_test.models import Screenshot


class ScreenshotManager:
    """测试截图管理器，负责通过 ADB 捕获和组织截图存储。"""

    def __init__(self, output_dir: str, device_id: str | None = None):
        self._output_dir = Path(output_dir) / "screenshots"
        self._device_id = device_id
        self._latest: Screenshot | None = None
        self._case_id: str | None = None
        self._step_label: str | None = None
        self._module: str = ""

    def set_context(self, case_id: str, step_label: str, module: str = "") -> None:
        """设置当前用例和步骤上下文，用于组织目录结构。"""
        self._case_id = case_id
        self._step_label = step_label
        self._module = module

    def capture(self, label: str) -> Screenshot:
        """捕获当前屏幕截图并保存。

        Args:
            label: 截图标签，用于文件名标识。

        Returns:
            Screenshot 对象，包含路径、标签、时间戳和 base64 内容。

        Raises:
            DeviceConnectionError: ADB 命令执行失败时抛出。
        """
        timestamp = datetime.now()
        safe_label = _sanitize_label(label)
        filename = f"{timestamp.strftime('%Y%m%d_%H%M%S')}_{safe_label}.png"

        # 构建存储目录：{output_dir}/screenshots/{case_id}/{step_label}/
        save_dir = self._build_save_dir()
        save_dir.mkdir(parents=True, exist_ok=True)
        local_path = save_dir / filename

        # 通过 ADB 截图
        self._adb_capture(str(local_path))

        # 读取文件并编码为 base64
        with open(local_path, "rb") as f:
            b64 = base64.b64encode(f.read()).decode("utf-8")

        screenshot = Screenshot(
            path=str(local_path),
            label=label,
            timestamp=timestamp,
            base64_content=b64,
        )
        self._latest = screenshot
        return screenshot

    def get_latest(self) -> Screenshot | None:
        """返回最近一次捕获的截图。"""
        return self._latest

    # ------------------------------------------------------------------
    # 内部方法
    # ------------------------------------------------------------------

    def _build_save_dir(self) -> Path:
        """根据当前上下文构建截图存储目录。"""
        parts: list[str] = []
        if self._module:
            parts.append(_sanitize_label(self._module))
        if self._case_id:
            parts.append(_sanitize_label(self._case_id))
        if self._step_label:
            parts.append(_sanitize_label(self._step_label))
        return self._output_dir.joinpath(*parts) if parts else self._output_dir

    def _build_adb_prefix(self) -> list[str]:
        """构建 ADB 命令前缀。"""
        cmd = ["adb"]
        if self._device_id:
            cmd.extend(["-s", self._device_id])
        return cmd

    def _adb_capture(self, local_path: str) -> None:
        """通过 ADB 截图并拉取到本地。

        流程：adb shell screencap -p /sdcard/screenshot_tmp.png
              adb pull /sdcard/screenshot_tmp.png <temp_path>  (短路径避免 260 字符限制)
              move temp_path → local_path
              adb shell rm /sdcard/screenshot_tmp.png

        Raises:
            DeviceConnectionError: ADB 命令执行失败时抛出。
        """
        import shutil
        import tempfile

        remote_path = "/sdcard/screenshot_tmp.png"
        prefix = self._build_adb_prefix()

        # 使用临时文件避免 Windows 长路径问题（adb pull 不支持 >260 字符路径）
        temp_fd, temp_path = tempfile.mkstemp(suffix=".png")
        os.close(temp_fd)

        try:
            # 1. 在设备上截图
            subprocess.run(
                [*prefix, "shell", "screencap", "-p", remote_path],
                check=True,
                capture_output=True,
                timeout=30,
            )
            # 2. 拉取到临时短路径
            subprocess.run(
                [*prefix, "pull", remote_path, temp_path],
                check=True,
                capture_output=True,
                timeout=30,
            )
            # 3. 移动到最终目标路径（Python 支持长路径）
            Path(local_path).parent.mkdir(parents=True, exist_ok=True)
            shutil.move(temp_path, local_path)
            # 4. 清理设备临时文件
            subprocess.run(
                [*prefix, "shell", "rm", remote_path],
                capture_output=True,
                timeout=10,
            )
        except subprocess.CalledProcessError as e:
            # 清理临时文件
            try:
                os.remove(temp_path)
            except OSError:
                pass
            raise DeviceConnectionError(
                f"ADB 截图失败: {e.stderr.decode(errors='replace') if e.stderr else str(e)}"
            ) from e
        except subprocess.TimeoutExpired as e:
            try:
                os.remove(temp_path)
            except OSError:
                pass
            raise DeviceConnectionError(f"ADB 命令超时: {e}") from e
        except FileNotFoundError as e:
            try:
                os.remove(temp_path)
            except OSError:
                pass
            raise DeviceConnectionError(
                "未找到 adb 命令，请确认 ADB 已安装并在 PATH 中"
            ) from e


def _sanitize_label(label: str) -> str:
    """将标签转换为安全的文件/目录名（仅保留 ASCII 字母数字和下划线）。

    adb pull 在 Windows 上对中文路径支持不佳，因此移除所有非 ASCII 字符。
    """
    # 只保留 ASCII 字母、数字、连字符、下划线
    sanitized = re.sub(r'[^a-zA-Z0-9_\-]', "_", label)
    # 压缩连续下划线
    sanitized = re.sub(r'_+', "_", sanitized)
    return sanitized.strip("_")[:50] or "unnamed"
