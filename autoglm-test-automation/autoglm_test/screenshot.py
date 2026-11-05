"""AutoGLM 测试系统截图管理器

通过 ADB 捕获设备屏幕截图，按用例/步骤组织存储。
"""

from __future__ import annotations

import base64
import logging
import os
import re
import subprocess
import time
from datetime import datetime
from pathlib import Path

from autoglm_test.exceptions import DeviceConnectionError
from autoglm_test.models import Screenshot

logger = logging.getLogger(__name__)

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

    def capture(
        self,
        label: str,
        *,
        update_latest: bool = True,
        remote_path: str | None = None,
        save_dir: Path | str | None = None,
    ) -> Screenshot:
        """捕获当前屏幕截图并保存。

        Args:
            label: 截图标签，用于文件名标识。
            update_latest: 是否把本张记为 ``get_latest()``。旁路探测截图传 False，
                避免正式断言拿到探测图。
            remote_path: 设备端临时文件；None 时用默认 ``/sdcard/screenshot_tmp.png``。
                并发截图（如超时后仍在途的探测）须用独立文件，避免互相覆盖/删除。
            save_dir: 本地保存目录；None 时按 ``set_context`` 的当前上下文现算。
                传入快照目录可避免在途截图落进下一条用例的目录。

        Returns:
            Screenshot 对象，包含路径、标签、时间戳和 base64 内容。

        Raises:
            DeviceConnectionError: ADB 命令执行失败时抛出。
        """
        timestamp = datetime.now()
        safe_label = _sanitize_label(label)
        filename = f"{timestamp.strftime('%Y%m%d_%H%M%S')}_{safe_label}.png"

        # 构建存储目录：{output_dir}/screenshots/{case_id}/{step_label}/
        target_dir = Path(save_dir) if save_dir is not None else self._build_save_dir()
        target_dir.mkdir(parents=True, exist_ok=True)
        local_path = target_dir / filename

        # 通过 ADB 截图（默认参数保持原调用形态，兼容只接收 local_path 的替身）
        if remote_path is None:
            self._adb_capture(str(local_path))
        else:
            self._adb_capture(str(local_path), remote_path=remote_path)

        # 读取文件并编码为 base64
        with open(local_path, "rb") as f:
            b64 = base64.b64encode(f.read()).decode("utf-8")

        screenshot = Screenshot(
            path=str(local_path),
            label=label,
            timestamp=timestamp,
            base64_content=b64,
        )
        if update_latest:
            self._latest = screenshot
        return screenshot

    def get_latest(self) -> Screenshot | None:
        """返回最近一次捕获的截图。"""
        return self._latest

    def current_save_dir(self) -> Path:
        """返回按当前上下文计算的截图保存目录（不创建目录）。"""
        return self._build_save_dir()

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

    def _adb_capture(
        self, local_path: str, remote_path: str = "/sdcard/screenshot_tmp.png"
    ) -> None:
        """通过 ADB 截图并拉取到本地。

        流程：adb shell screencap -p <remote_path>（默认 /sdcard/screenshot_tmp.png）
              adb pull <remote_path> <temp_path>  (短路径避免 260 字符限制)
              move temp_path → local_path
              adb shell rm <remote_path>  (尽力而为，失败只告警)

        Raises:
            DeviceConnectionError: screencap / pull 失败或超时时抛出。
        """
        import shutil
        import tempfile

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

        # 4. 清理设备临时文件：尽力而为，失败只告警。
        #    截图此时已落盘，rm 超时不能让它作废 —— 实测 run 5c35d12e：设备 adb 很慢，
        #    rm 超时被转成 DeviceConnectionError，capture 不更新 latest，视觉断言拿
        #    上一步的旧图（桌面）判否 → business_failed 假拦门禁。
        try:
            subprocess.run(
                [*prefix, "shell", "rm", remote_path],
                capture_output=True,
                timeout=10,
            )
        except (subprocess.TimeoutExpired, OSError) as e:
            logger.warning("清理设备临时截图失败（已忽略，截图有效）: %s", e)


def _sanitize_label(label: str) -> str:
    """将标签转换为安全的文件/目录名（仅保留 ASCII 字母数字和下划线）。

    adb pull 在 Windows 上对中文路径支持不佳，因此移除所有非 ASCII 字符。
    """
    # 只保留 ASCII 字母、数字、连字符、下划线
    sanitized = re.sub(r'[^a-zA-Z0-9_\-]', "_", label)
    # 压缩连续下划线
    sanitized = re.sub(r'_+', "_", sanitized)
    return sanitized.strip("_")[:50] or "unnamed"
