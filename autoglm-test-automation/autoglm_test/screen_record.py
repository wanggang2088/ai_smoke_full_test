"""AutoGLM 测试系统录屏管理器

通过 ADB screenrecord 录制用例执行过程视频，按用例组织存储。
与 ScreenshotManager 平级，互不干扰：
- ScreenshotManager：每step触发，给AI断言用
- ScreenRecordManager：每case触发，给人回放用
"""

from __future__ import annotations

import logging
import os
import re
import subprocess
import threading
import time
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import NamedTuple

from autoglm_test.exceptions import DeviceConnectionError

logger = logging.getLogger(__name__)


class RecordRetention(Enum):
    """录屏保留策略。"""

    ALL = "all"  # 保留所有用例录屏
    FAILED_ONLY = "failed_only"  # 仅保留失败用例录屏（默认）
    NONE = "none"  # 不录屏


class RecordInfo(NamedTuple):
    """录屏信息。"""

    path: str  # 本地文件路径
    case_id: str  # 关联用例ID
    duration: float  # 录制时长（秒）
    started_at: datetime  # 开始时间
    file_size: int  # 文件大小（字节）


class ScreenRecordManager:
    """测试录屏管理器，负责通过 ADB screenrecord 录制用例执行视频。

    设计原则：
    - 每个用例一段录屏，用例开始时启动，用例结束时停止
    - 与 ScreenshotManager 独立运行，互不干扰
    - 默认仅保留失败用例录屏（节省存储），可配置为全量保留
    - screenrecord 单次最长180秒，超时自动分段

    用法：
        recorder = ScreenRecordManager(output_dir="test_results")
        recorder.start("TC001", module="Settings")
        # ... 用例执行 ...
        info = recorder.stop(passed=False)  # 失败用例，保留录屏
    """

    # ADB screenrecord 单次最长录制时间（秒）
    MAX_SEGMENT_DURATION = 180

    # 设备端临时录屏路径
    REMOTE_PATH_TEMPLATE = "/sdcard/test_record_{segment}.mp4"

    def __init__(
        self,
        output_dir: str,
        device_id: str | None = None,
        retention: RecordRetention = RecordRetention.FAILED_ONLY,
        enabled: bool = True,
    ) -> None:
        """初始化录屏管理器。

        Args:
            output_dir: 输出根目录。
            device_id: ADB 设备 ID，None 为自动检测。
            retention: 录屏保留策略，默认仅保留失败用例。
            enabled: 是否启用录屏，默认启用。
        """
        self._output_dir = Path(output_dir) / "recordings"
        self._device_id = device_id
        self._retention = retention
        self._enabled = enabled

        # 录制状态
        self._recording = False
        self._current_case_id: str | None = None
        self._current_module: str = ""
        self._started_at: datetime | None = None
        self._record_process: subprocess.Popen | None = None
        self._segment_index: int = 0
        self._segment_timer: threading.Timer | None = None

    @property
    def is_recording(self) -> bool:
        """当前是否正在录制。"""
        return self._recording

    def start(self, case_id: str, module: str = "") -> None:
        """开始录制用例执行过程。

        Args:
            case_id: 用例ID，用于文件命名和目录组织。
            module: 所属模块，用于目录组织。
        """
        if not self._enabled or self._retention == RecordRetention.NONE:
            return

        if self._recording:
            logger.warning("录屏已在进行中（%s），先停止再启动", self._current_case_id)
            self._force_stop()

        self._current_case_id = case_id
        self._current_module = module
        self._started_at = datetime.now()
        self._segment_index = 0
        self._recording = True

        self._start_segment()
        logger.info("开始录屏: %s", case_id)

    def stop(self, passed: bool = True) -> RecordInfo | None:
        """停止录制并根据保留策略决定是否保留。

        Args:
            passed: 用例是否通过。retention=FAILED_ONLY 时，通过的用例录屏会被删除。

        Returns:
            RecordInfo 如果录屏被保留，None 如果未录制或被删除。
        """
        if not self._recording:
            return None

        self._stop_segment()
        self._recording = False

        duration = (datetime.now() - self._started_at).total_seconds() if self._started_at else 0

        # 拉取所有分段到本地
        local_paths = self._pull_segments()

        if not local_paths:
            logger.warning("录屏文件拉取失败: %s", self._current_case_id)
            return None

        # 合并分段（如果只有一段则直接重命名）
        final_path = self._merge_segments(local_paths)

        # 根据保留策略决定是否保留
        if self._retention == RecordRetention.FAILED_ONLY and passed:
            # 通过的用例，删除录屏
            try:
                os.remove(final_path)
                logger.debug("用例通过，删除录屏: %s", final_path)
            except OSError:
                pass
            # 清理空目录（避免残留空的 recordings/Module/CaseId/ 目录）
            try:
                save_dir = Path(final_path).parent
                if save_dir.exists() and not any(save_dir.iterdir()):
                    save_dir.rmdir()
                    # 尝试清理上一级模块目录（如果也空了）
                    module_dir = save_dir.parent
                    if module_dir.exists() and not any(module_dir.iterdir()):
                        module_dir.rmdir()
            except OSError:
                pass
            return None

        file_size = os.path.getsize(final_path) if os.path.exists(final_path) else 0

        info = RecordInfo(
            path=final_path,
            case_id=self._current_case_id or "",
            duration=duration,
            started_at=self._started_at or datetime.now(),
            file_size=file_size,
        )

        logger.info(
            "录屏保存: %s (%.1fs, %.1fMB)",
            final_path,
            duration,
            file_size / 1024 / 1024,
        )
        return info

    def cleanup_device(self) -> None:
        """清理设备端残留的临时录屏文件。"""
        prefix = self._build_adb_prefix()
        try:
            subprocess.run(
                [*prefix, "shell", "rm", "-f", "/sdcard/test_record_*.mp4"],
                capture_output=True,
                timeout=10,
            )
        except Exception as exc:
            logger.debug("清理设备录屏文件失败: %s", exc)

    # ------------------------------------------------------------------
    # 内部方法：分段录制
    # ------------------------------------------------------------------

    def _start_segment(self) -> None:
        """启动一个录屏分段（后台进程）。"""
        remote_path = self.REMOTE_PATH_TEMPLATE.format(segment=self._segment_index)
        prefix = self._build_adb_prefix()

        try:
            # screenrecord 在后台运行，通过 Popen 管理
            cmd = [
                *prefix,
                "shell",
                "screenrecord",
                "--time-limit",
                str(self.MAX_SEGMENT_DURATION),
                "--size",
                "720x1280",  # 降低分辨率节省空间
                "--bit-rate",
                "2000000",  # 2Mbps，平衡质量和大小
                remote_path,
            ]
            self._record_process = subprocess.Popen(
                cmd,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
            )

            # 设置定时器，在接近最大时长时自动切换到下一段
            self._segment_timer = threading.Timer(
                self.MAX_SEGMENT_DURATION - 2,  # 提前2秒切换
                self._rotate_segment,
            )
            self._segment_timer.daemon = True
            self._segment_timer.start()

        except FileNotFoundError:
            logger.error("未找到 adb 命令")
            self._recording = False
        except Exception as exc:
            logger.error("启动录屏失败: %s", exc)
            self._recording = False

    def _stop_segment(self) -> None:
        """停止当前录屏分段。"""
        # 取消定时器
        if self._segment_timer:
            self._segment_timer.cancel()
            self._segment_timer = None

        # 终止录屏进程
        if self._record_process and self._record_process.poll() is None:
            try:
                # 发送 SIGINT 让 screenrecord 正常结束（保证文件完整）
                prefix = self._build_adb_prefix()
                subprocess.run(
                    [*prefix, "shell", "pkill", "-INT", "screenrecord"],
                    capture_output=True,
                    timeout=5,
                )
            except Exception:
                pass

            # 等待进程结束（硬超时 5s，防止 Windows 上管道挂起）
            try:
                self._record_process.communicate(timeout=5)
            except Exception:
                pass

            # 无论如何都强制终止本地进程
            try:
                self._record_process.kill()
            except Exception:
                pass
            try:
                self._record_process.terminate()
            except Exception:
                pass

            # 短暂等待文件写入完成
            time.sleep(1)

        self._record_process = None

    def _rotate_segment(self) -> None:
        """分段轮转：停止当前段，启动下一段。"""
        if not self._recording:
            return
        self._stop_segment()
        self._segment_index += 1
        self._start_segment()

    def _force_stop(self) -> None:
        """强制停止录制（不保存）。"""
        self._stop_segment()
        self._recording = False
        self.cleanup_device()

    # ------------------------------------------------------------------
    # 内部方法：文件管理
    # ------------------------------------------------------------------

    def _pull_segments(self) -> list[str]:
        """从设备拉取所有录屏分段到本地。"""
        import shutil
        import tempfile

        local_paths: list[str] = []
        save_dir = self._build_save_dir()
        save_dir.mkdir(parents=True, exist_ok=True)

        prefix = self._build_adb_prefix()

        for i in range(self._segment_index + 1):
            remote_path = self.REMOTE_PATH_TEMPLATE.format(segment=i)
            local_name = f"{_sanitize(self._current_case_id or 'unknown')}_seg{i}.mp4"
            local_path = str(save_dir / local_name)

            # 使用临时文件避免 Windows 长路径问题
            temp_fd, temp_path = tempfile.mkstemp(suffix=".mp4")
            os.close(temp_fd)

            try:
                result = subprocess.run(
                    [*prefix, "pull", remote_path, temp_path],
                    capture_output=True,
                    timeout=60,
                )
                if result.returncode == 0 and os.path.exists(temp_path) and os.path.getsize(temp_path) > 0:
                    shutil.move(temp_path, local_path)
                    local_paths.append(local_path)
                else:
                    try:
                        os.remove(temp_path)
                    except OSError:
                        pass

                # 清理设备端文件
                subprocess.run(
                    [*prefix, "shell", "rm", "-f", remote_path],
                    capture_output=True,
                    timeout=10,
                )
            except Exception as exc:
                logger.warning("拉取录屏分段 %d 失败: %s", i, exc)
                try:
                    os.remove(temp_path)
                except OSError:
                    pass

        return local_paths

    def _merge_segments(self, local_paths: list[str]) -> str:
        """合并多个分段为一个文件。单段时直接重命名。"""
        save_dir = self._build_save_dir()
        ts = self._started_at.strftime("%Y%m%d_%H%M%S") if self._started_at else "unknown"
        final_name = f"{_sanitize(self._current_case_id or 'unknown')}_{ts}.mp4"
        final_path = str(save_dir / final_name)

        if len(local_paths) == 1:
            # 单段，直接重命名
            os.rename(local_paths[0], final_path)
            return final_path

        # 多段，用 ffmpeg 合并（如果可用），否则保留第一段
        try:
            # 创建 ffmpeg concat 文件列表
            list_file = str(save_dir / "concat_list.txt")
            with open(list_file, "w") as f:
                for p in local_paths:
                    f.write(f"file '{os.path.abspath(p)}'\n")

            subprocess.run(
                [
                    "ffmpeg",
                    "-f",
                    "concat",
                    "-safe",
                    "0",
                    "-i",
                    list_file,
                    "-c",
                    "copy",
                    final_path,
                ],
                capture_output=True,
                timeout=120,
                check=True,
            )

            # 清理分段文件和列表文件
            for p in local_paths:
                try:
                    os.remove(p)
                except OSError:
                    pass
            try:
                os.remove(list_file)
            except OSError:
                pass

        except (FileNotFoundError, subprocess.CalledProcessError):
            # ffmpeg 不可用，保留第一段作为最终文件
            logger.warning("ffmpeg 不可用，仅保留第一段录屏")
            os.rename(local_paths[0], final_path)
            for p in local_paths[1:]:
                try:
                    os.remove(p)
                except OSError:
                    pass

        return final_path

    def _build_save_dir(self) -> Path:
        """构建录屏存储目录。"""
        parts: list[str] = []
        if self._current_module:
            parts.append(_sanitize(self._current_module))
        if self._current_case_id:
            parts.append(_sanitize(self._current_case_id))
        return self._output_dir.joinpath(*parts) if parts else self._output_dir

    def _build_adb_prefix(self) -> list[str]:
        """构建 ADB 命令前缀。"""
        cmd = ["adb"]
        if self._device_id:
            cmd.extend(["-s", self._device_id])
        return cmd


def _sanitize(label: str) -> str:
    """将标签转换为安全的文件/目录名。"""
    sanitized = re.sub(r'[\\/:*?"<>|\s]+', "_", label)
    return sanitized.strip("_") or "unnamed"
