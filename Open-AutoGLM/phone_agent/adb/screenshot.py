"""Screenshot utilities for capturing Android device screen."""

import base64
import os
import subprocess
import tempfile
import uuid
from dataclasses import dataclass
from io import BytesIO
from typing import Tuple

from PIL import Image


@dataclass
class Screenshot:
    """Represents a captured screenshot."""

    base64_data: str
    width: int
    height: int
    is_sensitive: bool = False


def get_screenshot(device_id: str | None = None, timeout: int = 10) -> Screenshot:
    """
    Capture a screenshot from the connected Android device.

    Args:
        device_id: Optional ADB device ID for multi-device setups.
        timeout: Timeout in seconds for screenshot operations.

    Returns:
        Screenshot object containing base64 data and dimensions.

    Note:
        If the screenshot fails (e.g., on sensitive screens like payment pages),
        a black fallback image is returned with is_sensitive=True.

        截图损坏（image file is truncated）通常源于 adb pull 在设备繁忙时
        未完整拉取大图而被旧的过短超时打断。此处对截图->拉取->校验整体重试，
        仅在多次失败后才退回黑图，避免视觉模型拿到纯黑图而盲点屏幕中心。
    """
    adb_prefix = _get_adb_prefix(device_id)
    last_error: Exception | None = None
    sensitive_detected = False

    # 最多尝试 3 次：截屏 -> 拉取 -> 校验完整性
    for attempt in range(3):
        temp_path = os.path.join(
            tempfile.gettempdir(), f"screenshot_{uuid.uuid4()}.png"
        )
        try:
            # 1. 设备端截屏
            result = subprocess.run(
                adb_prefix + ["shell", "screencap", "-p", "/sdcard/tmp.png"],
                capture_output=True,
                text=True,
                timeout=timeout,
            )

            # 敏感屏幕（支付/密码等）截屏会失败，直接退回敏感兜底图，不重试
            output = result.stdout + result.stderr
            if "Status: -1" in output or "Failed" in output:
                sensitive_detected = True
                break

            # 2. 拉取到本地临时路径
            #    pull 超时与 screencap 对齐（之前固定 5s 过短，大图拉取被打断
            #    会留下半截文件，导致 PIL 报 image file is truncated）
            pull = subprocess.run(
                adb_prefix + ["pull", "/sdcard/tmp.png", temp_path],
                capture_output=True,
                text=True,
                timeout=max(timeout, 15),
            )

            # 3. 完整性校验：文件存在、非空、PNG 头尾完整、PIL 可解码
            if pull.returncode != 0 or not _is_valid_png(temp_path):
                last_error = RuntimeError(
                    f"截图拉取不完整 (attempt {attempt + 1}): "
                    f"rc={pull.returncode}, stderr={pull.stderr.strip()}"
                )
                _safe_remove(temp_path)
                continue

            # 4. 读取并重新编码为 PNG（load() 强制完整解码，提前暴露截断）
            with Image.open(temp_path) as img:
                img.load()
                width, height = img.size
                buffered = BytesIO()
                img.save(buffered, format="PNG")

            base64_data = base64.b64encode(buffered.getvalue()).decode("utf-8")
            _safe_remove(temp_path)

            return Screenshot(
                base64_data=base64_data,
                width=width,
                height=height,
                is_sensitive=False,
            )

        except Exception as e:  # noqa: BLE001 - 单次尝试失败则重试
            last_error = e
            _safe_remove(temp_path)
            continue

    if sensitive_detected:
        return _create_fallback_screenshot(is_sensitive=True)

    # 多次重试仍失败：打印根因后退回黑图（保持原有不中断的行为）
    print(f"Screenshot error (after retries): {last_error}")
    return _create_fallback_screenshot(is_sensitive=False)


def _is_valid_png(path: str) -> bool:
    """校验 PNG 文件是否完整：存在、非空、含 PNG 魔数与 IEND 结束块。"""
    try:
        if not os.path.exists(path) or os.path.getsize(path) < 100:
            return False
        with open(path, "rb") as f:
            head = f.read(8)
            if head != b"\x89PNG\r\n\x1a\n":
                return False
            f.seek(-8, os.SEEK_END)
            tail = f.read(8)
        # PNG 以 IEND 块结尾（最后 8 字节为 'IEND' + CRC）
        return b"IEND" in tail
    except OSError:
        return False


def _safe_remove(path: str) -> None:
    """安全删除临时文件，忽略不存在或占用错误。"""
    try:
        if os.path.exists(path):
            os.remove(path)
    except OSError:
        pass


def _get_adb_prefix(device_id: str | None) -> list:
    """Get ADB command prefix with optional device specifier."""
    if device_id:
        return ["adb", "-s", device_id]
    return ["adb"]


def _create_fallback_screenshot(is_sensitive: bool) -> Screenshot:
    """Create a black fallback image when screenshot fails."""
    default_width, default_height = 1080, 2400

    black_img = Image.new("RGB", (default_width, default_height), color="black")
    buffered = BytesIO()
    black_img.save(buffered, format="PNG")
    base64_data = base64.b64encode(buffered.getvalue()).decode("utf-8")

    return Screenshot(
        base64_data=base64_data,
        width=default_width,
        height=default_height,
        is_sensitive=is_sensitive,
    )
