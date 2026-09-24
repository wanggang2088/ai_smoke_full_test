"""ScreenshotDiagnostics - 截图质量诊断器（需求 16）。

只读诊断：计算 PNG 质量指标并结合设备亮屏/交互状态区分真实黑屏与截图链路异常。
绝不执行任何设备恢复动作；重新截图仅通过注入的 recapture 回调完成。
"""
from __future__ import annotations

import hashlib
import logging
import struct
from dataclasses import dataclass, field
from typing import Any, Callable

logger = logging.getLogger(__name__)

OK = "OK"
SCREENCAP_LINK_ERROR = "Screencap_Link_Error"
TRUE_BLACK_SCREEN = "True_Black_Screen"
BLACK_FRAME_AMBIGUOUS = "BLACK_FRAME_AMBIGUOUS"
UNCHANGED_FRAME_AFTER_ACTION = "UNCHANGED_FRAME_AFTER_ACTION"

NEAR_BLACK_LUMA = 16
NEAR_BLACK_RATIO = 0.99
AVG_LUMA_MAX = 5
MAX_LUMA_MAX = 16

@dataclass
class ScreenshotDiagnosis:
    """单张截图诊断结果。"""
    classification: str
    width: int | None = None
    height: int | None = None
    file_bytes: int = 0
    avg_luma: float | None = None
    max_luma: int | None = None
    near_black_ratio: float | None = None
    image_hash: str | None = None
    consecutive_identical_frames: int = 0
    failed_stage: str | None = None
    error_type: str | None = None
    needs_manual_analysis: bool = False
    recaptured: bool = False
    # 近黑但**刻意没做**唤醒重拍（调用方传 allow_recovery=False）。
    # 与 recaptured=False 区分开：后者可能是"没注入 recapture 回调"，
    # 这个明确表示"这一步的黑屏是预期的，不该救"。报告里要能看出差别，
    # 否则排查的人会以为恢复机制又没生效。
    recovery_suppressed: bool = False
    screen_on: bool | None = None
    interactive: bool | None = None
    events: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "classification": self.classification,
            "width": self.width,
            "height": self.height,
            "file_bytes": self.file_bytes,
            "avg_luma": self.avg_luma,
            "max_luma": self.max_luma,
            "near_black_ratio": self.near_black_ratio,
            "image_hash": self.image_hash,
            "consecutive_identical_frames": self.consecutive_identical_frames,
            "failed_stage": self.failed_stage,
            "error_type": self.error_type,
            "needs_manual_analysis": self.needs_manual_analysis,
            "recaptured": self.recaptured,
            "recovery_suppressed": self.recovery_suppressed,
            "screen_on": self.screen_on,
            "interactive": self.interactive,
            "events": list(self.events),
        }

@dataclass
class _Metrics:
    """PNG 解码后的质量指标（内部用）。"""
    width: int
    height: int
    avg_luma: float
    max_luma: int
    near_black_ratio: float
    image_hash: str


class ScreencapDecodeError(Exception):
    """PNG 解码 / 元数据校验失败（内部用，携带失败环节与原始错误类型）。"""

    def __init__(self, stage: str, error_type: str, message: str = "") -> None:
        super().__init__(message or f"{stage}: {error_type}")
        self.stage = stage
        self.error_type = error_type

class ScreenshotDiagnostics:
    """截图质量诊断器（需求 16）。可注入 recapture 回调用于 BLACK_FRAME_AMBIGUOUS 重新截图。"""

    def __init__(self, recapture: Callable[[], bytes] | None = None) -> None:
        self._recapture = recapture
        self._prev_hash: str | None = None
        self._consecutive: int = 0
        self._action_since_last_frame: bool = False

    def record_action(self, success: bool = True) -> None:
        """记录一次 adb 动作结果。仅成功动作用于 UNCHANGED_FRAME_AFTER_ACTION 判定。"""
        if success:
            self._action_since_last_frame = True

    def analyze(
        self,
        png_bytes: bytes | None,
        screen_on: bool | None = None,
        interactive: bool | None = None,
        capture_error: BaseException | str | None = None,
        device_state: Callable[[], tuple[bool | None, bool | None]] | None = None,
        allow_recovery: bool = True,
    ) -> ScreenshotDiagnosis:
        """分析一张截图并返回诊断结果。

        Args:
            png_bytes: 截图字节。
            screen_on / interactive: 设备亮屏与可交互状态。**传 None 比传陈旧值更安全**
                —— 见 ``device_state``。
            capture_error: 截图环节的异常（有值直接判链路异常）。
            device_state: 惰性状态读取回调 ``() -> (screen_on, interactive)``，
                **只在判定为近黑时才调用**。

                为什么要惰性而不是让调用方先读好：实时读状态要跑
                ``dumpsys power`` + ``dumpsys display``（实测各 100~165 KB），
                每张截图都读会给每一步加两次重量级 dump；而近黑帧是少数。
                为什么不能沿用套件开场的快照：``runner._diagnose_shot`` 原先就是
                拿 ``_device_readiness_result`` 的开场值，一整个套件所有截图共用
                同一组 screen_on/interactive —— 套件跑 30 分钟，开场那一刻的
                亮屏状态对第 20 分钟的截图毫无参考价值，反而会把"执行途中息屏"
                这个真相盖掉（实测那轮 interactive 恒为 True）。
            allow_recovery: 近黑时是否允许触发"唤醒解锁 + 重拍"的恢复动作。

                **必须能关掉**：恢复动作会把屏幕点亮，而这对**以灭屏为验证目标**的
                用例是破坏性的。实测 run 26635f85（LK7KDEVA17000031）：
                `@adb:shell input keyevent 26` 成功灭屏 → 本诊断判 TRUE_BLACK_SCREEN
                → 回调 runner._recapture_after_wake 发 WAKEUP 把屏幕又点亮
                → 紧接着的状态断言读到 mWakefulness=Awake / mScreenState=ON 判否。
                报告上表现为"灭屏那步 passed，后一步却说屏幕是亮的"，自相矛盾、极难查；
                截图序列里能看到 灭屏 → black_screen_recovery 又亮屏 这一对。
                是否恢复由调用方按"这一步的断言要不要看图"决定（见
                runner._diagnose_shot）。
        """
        if capture_error is not None:
            return self._link_error("adb_capture", _type_name(capture_error),
                                        len(png_bytes) if png_bytes else 0, screen_on, interactive)
        if not png_bytes:
            return self._link_error("empty_png", "EmptyPNG", 0, screen_on, interactive)
        try:
            metrics = self._decode(png_bytes)
        except ScreencapDecodeError as exc:
            return self._link_error(exc.stage, exc.error_type, len(png_bytes), screen_on, interactive)
        consecutive, unchanged_after_action = self._track_frame(metrics.image_hash)
        diag = ScreenshotDiagnosis(
            classification=OK, width=metrics.width, height=metrics.height,
            file_bytes=len(png_bytes), avg_luma=metrics.avg_luma, max_luma=metrics.max_luma,
            near_black_ratio=metrics.near_black_ratio, image_hash=metrics.image_hash,
            consecutive_identical_frames=consecutive, screen_on=screen_on, interactive=interactive,
        )
        if unchanged_after_action:
            diag.events.append(UNCHANGED_FRAME_AFTER_ACTION)
        if _is_near_black(metrics):
            # 近黑才去实时读设备状态（dumpsys 很贵，非黑帧是绝大多数）
            if device_state is not None:
                try:
                    screen_on, interactive = device_state()
                except Exception as exc:  # noqa: BLE001 — 读不到就按未知处理
                    logger.warning("读取设备亮屏状态失败: %s", type(exc).__name__)
                else:
                    diag.screen_on = screen_on
                    diag.interactive = interactive
            device_awake = (screen_on is True) and (interactive is True)
            if not device_awake:
                # 设备没醒着 → 黑屏是"屏幕真的灭了"，不是抓帧问题。
                # **仍然要重拍**：调用方的 recapture 回调会先唤醒解锁再抓
                # （见 runner._recover_black_screen），这是唯一能把设备从
                # "执行途中息屏"里救回来的路径。原先这里直接定性、不重拍，
                # 结果 run 3bb0a65e 的 61 张全黑图 recaptured 全是 false，
                # 黑图被原样喂给视觉裁判、以 confidence=1.0 判否、归成业务失败。
                diag.classification = TRUE_BLACK_SCREEN
            else:
                diag.classification = BLACK_FRAME_AMBIGUOUS
            self._maybe_recapture(diag, screen_on, interactive, allow_recovery)
        return diag

    def _maybe_recapture(
        self,
        diag: ScreenshotDiagnosis,
        screen_on: bool | None,
        interactive: bool | None,
        allow_recovery: bool = True,
    ) -> None:
        """近黑帧：触发一次重新截图，仍近黑则 needs_manual_analysis=True。

        对 TRUE_BLACK_SCREEN 与 BLACK_FRAME_AMBIGUOUS **都做**：
        前者意味着屏幕真的灭了，而调用方注入的 recapture 会先唤醒解锁再抓
        —— 那正是要恢复的场景，跳过它等于放着设备躺在黑屏上继续跑完整条用例。

        ``needs_manual_analysis=True`` 是"恢复也没救回来"的标记，
        runner 据此把该步判 ERROR（platform_failure），不把黑图交给视觉裁判。

        ``allow_recovery=False`` **只对 TRUE_BLACK_SCREEN 生效**，记
        ``recovery_suppressed`` 后直接返回：那是"屏幕真的灭了"，恢复动作
        （WAKEUP）会把它点亮，对灭屏类用例是破坏性的。
        此时 ``needs_manual_analysis`` 保持 False —— 预期的黑屏不该判 ERROR。

        BLACK_FRAME_AMBIGUOUS **一律照常恢复**，不受 allow_recovery 影响：
        它是"屏幕亮着却抓到黑图"，属于截图链路/合成层故障，重拍是唯一的识别手段；
        而且此时屏幕本就是亮的，WAKEUP 幂等、没有副作用。把它一起豁免会让
        截图链路问题彻底失去检出口（那才是最该被看见的环境故障）。
        """
        if not allow_recovery and diag.classification == TRUE_BLACK_SCREEN:
            diag.recovery_suppressed = True
            logger.debug("屏幕已灭且本步断言不看图，跳过唤醒重拍（黑屏是预期结果）")
            return
        if self._recapture is None:
            return
        try:
            png2 = self._recapture()
        except Exception as exc: # noqa: BLE001
            logger.warning("BLACK_FRAME_AMBIGUOUS 重新截图失败: %s", exc)
            return
        diag.recaptured = True
        if not png2:
            return
        try:
            metrics2 = self._decode(png2)
        except ScreencapDecodeError as exc:
            logger.warning("重新截图解码失败: %s", exc)
            return
        if _is_near_black(metrics2):
            diag.needs_manual_analysis = True

    def _track_frame(self, image_hash: str) -> tuple[int, bool]:
        """更新连续相同帧计数，返回 (连续相同帧数量, 是否 UNCHANGED_FRAME_AFTER_ACTION)。"""
        unchanged_after_action = False
        if self._prev_hash is not None and image_hash == self._prev_hash:
            self._consecutive += 1
            if self._action_since_last_frame:
                unchanged_after_action = True
        else:
            self._consecutive = 0
        self._prev_hash = image_hash
        self._action_since_last_frame = False
        return self._consecutive, unchanged_after_action

    def _link_error(
        self, stage: str, error_type: str, file_bytes: int,
        screen_on: bool | None, interactive: bool | None,
    ) -> ScreenshotDiagnosis:
        """构造 Screencap_Link_Error 诊断结果。链路失败不参与连续帧追踪。"""
        logger.warning("截图链路异常: stage=%s error_type=%s", stage, error_type)
        return ScreenshotDiagnosis(
            classification=SCREENCAP_LINK_ERROR, file_bytes=file_bytes,
            failed_stage=stage, error_type=error_type,
            screen_on=screen_on, interactive=interactive,
        )

    @staticmethod
    def _decode(png_bytes: bytes) -> _Metrics:
        """用 Pillow 解码 PNG 为灰度算指标；校验解码尺寸与 PNG IHDR 元数据一致。"""
        meta_size = _read_ihdr_size(png_bytes)
        try:
            import io
            from PIL import Image
            with Image.open(io.BytesIO(png_bytes)) as im:
                im.load()
                width, height = im.size
                gray = im.convert("L")
                raw = gray.tobytes()
        except ScreencapDecodeError:
            raise
        except Exception as exc: # noqa: BLE001
            raise ScreencapDecodeError("decode", _type_name(exc), str(exc)) from exc
        if meta_size is not None and meta_size != (width, height):
            raise ScreencapDecodeError("metadata_mismatch", "SizeMismatch",
                f"IHDR 尺寸 {meta_size} 与解码尺寸 {(width, height)} 不一致")
        total = len(raw)
        if total == 0:
            raise ScreencapDecodeError("decode", "EmptyPixels", "解码后无像素")
        near_black = 0
        max_luma = 0
        luma_sum = 0
        for b in raw:
            luma_sum += b
            if b > max_luma:
                max_luma = b
            if b <= NEAR_BLACK_LUMA:
                near_black += 1
        avg_luma = luma_sum / total
        near_black_ratio = near_black / total
        image_hash = hashlib.sha256(raw).hexdigest()
        return _Metrics(width=width, height=height, avg_luma=avg_luma,
                                max_luma=max_luma, near_black_ratio=near_black_ratio, image_hash=image_hash)


def _is_near_black(metrics: _Metrics) -> bool:
    """图像质量指标是否满足近黑条件（需求 16.5）。"""
    return (
        metrics.avg_luma <= AVG_LUMA_MAX
        and metrics.max_luma <= MAX_LUMA_MAX
        and metrics.near_black_ratio >= NEAR_BLACK_RATIO
    )


def _read_ihdr_size(png_bytes: bytes) -> tuple[int, int] | None:
    """从 PNG 字节的 IHDR 块解析 (width, height)。非法/非 PNG 返回 None。"""
    sig = b"\x89PNG\r\n\x1a\n"
    if len(png_bytes) < 24 or png_bytes[:8] != sig:
        return None
    if png_bytes[12:16] != b"IHDR":
        return None
    try:
        width, height = struct.unpack(">II", png_bytes[16:24])
    except struct.error:
        return None
    return width, height


def _type_name(err: BaseException | str | None) -> str:
    """取异常类型名（脱敏：只记类型，不记消息里的敏感值）。"""
    if err is None:
        return "Unknown"
    if isinstance(err, str):
        return err
    return type(err).__name__
