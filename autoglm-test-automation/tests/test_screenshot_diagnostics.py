"""ScreenshotDiagnostics 单元测试（需求 16）。"""
from __future__ import annotations

import io

import pytest
from PIL import Image

from autoglm_test.screenshot_diagnostics import (
    BLACK_FRAME_AMBIGUOUS,
    OK,
    SCREENCAP_LINK_ERROR,
    TRUE_BLACK_SCREEN,
    UNCHANGED_FRAME_AFTER_ACTION,
    ScreenshotDiagnostics,
)


def _png(color, size=(16, 24)):
    """生成一张纯色 PNG 字节。"""
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, "PNG")
    return buf.getvalue()


def _corrupt_png():
    """生成一段带 PNG 头但内容损坏的字节（解码失败）。"""
    return b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR" + b"garbagegarbage"


class TestBlackScreenClassification:
    def test_true_black_screen_when_screen_off(self):
        """近黑 + 未亮屏 → True_Black_Screen（需求 16.7）。"""
        d = ScreenshotDiagnostics()
        r = d.analyze(_png((0, 0, 0)), screen_on=False, interactive=False)
        assert r.classification == TRUE_BLACK_SCREEN
        assert r.near_black_ratio == 1.0
        assert r.avg_luma == 0

    def test_true_black_screen_when_not_interactive(self):
        """近黑 + 不可交互 → True_Black_Screen。"""
        d = ScreenshotDiagnostics()
        r = d.analyze(_png((0, 0, 0)), screen_on=True, interactive=False)
        assert r.classification == TRUE_BLACK_SCREEN

    def test_ambiguous_when_awake_but_black(self):
        """近黑 + 亮屏可交互 → BLACK_FRAME_AMBIGUOUS（需求 16.6）。"""
        d = ScreenshotDiagnostics()
        r = d.analyze(_png((0, 0, 0)), screen_on=True, interactive=True)
        assert r.classification == BLACK_FRAME_AMBIGUOUS

    def test_ambiguous_recapture_still_black_needs_manual(self):
        """歧义 + 重新截图仍近黑 → needs_manual_analysis=True。"""
        d = ScreenshotDiagnostics(recapture=lambda: _png((0, 0, 0)))
        r = d.analyze(_png((0, 0, 0)), screen_on=True, interactive=True)
        assert r.classification == BLACK_FRAME_AMBIGUOUS
        assert r.recaptured is True
        assert r.needs_manual_analysis is True

    def test_ambiguous_recapture_bright_not_manual(self):
        """歧义 + 重新截图变亮 → 不需要人工分析。"""
        d = ScreenshotDiagnostics(recapture=lambda: _png((200, 200, 200)))
        r = d.analyze(_png((0, 0, 0)), screen_on=True, interactive=True)
        assert r.recaptured is True
        assert r.needs_manual_analysis is False

    def test_bright_image_ok(self):
        """正常亮图 → OK。"""
        d = ScreenshotDiagnostics()
        r = d.analyze(_png((200, 200, 200)), screen_on=True, interactive=True)
        assert r.classification == OK


class TestScreencapLinkError:
    def test_empty_png_is_link_error(self):
        """空 PNG → Screencap_Link_Error（需求 16.4）。"""
        d = ScreenshotDiagnostics()
        r = d.analyze(b"", screen_on=True, interactive=True)
        assert r.classification == SCREENCAP_LINK_ERROR
        assert r.failed_stage == "empty_png"
        assert r.error_type == "EmptyPNG"

    def test_none_png_is_link_error(self):
        """None PNG → Screencap_Link_Error。"""
        d = ScreenshotDiagnostics()
        r = d.analyze(None)
        assert r.classification == SCREENCAP_LINK_ERROR

    def test_capture_error_is_link_error(self):
        """adb 截图命令异常 → Screencap_Link_Error，记录 error_type。"""
        d = ScreenshotDiagnostics()
        r = d.analyze(None, capture_error=RuntimeError("adb offline"))
        assert r.classification == SCREENCAP_LINK_ERROR
        assert r.failed_stage == "adb_capture"
        assert r.error_type == "RuntimeError"

    def test_corrupt_png_is_link_error(self):
        """损坏 PNG 解码失败 → Screencap_Link_Error（decode 环节）。"""
        d = ScreenshotDiagnostics()
        r = d.analyze(_corrupt_png(), screen_on=True, interactive=True)
        assert r.classification == SCREENCAP_LINK_ERROR


class TestConsecutiveFrames:
    def test_identical_frames_counted(self):
        """连续相同帧被计数（需求 16.3）。"""
        d = ScreenshotDiagnostics()
        png = _png((100, 100, 100))
        r1 = d.analyze(png, screen_on=True, interactive=True)
        r2 = d.analyze(png, screen_on=True, interactive=True)
        r3 = d.analyze(png, screen_on=True, interactive=True)
        assert r1.consecutive_identical_frames == 0
        assert r2.consecutive_identical_frames == 1
        assert r3.consecutive_identical_frames == 2

    def test_different_frame_resets_counter(self):
        """不同帧重置计数。"""
        d = ScreenshotDiagnostics()
        d.analyze(_png((100, 100, 100)), screen_on=True, interactive=True)
        d.analyze(_png((100, 100, 100)), screen_on=True, interactive=True)
        r = d.analyze(_png((150, 150, 150)), screen_on=True, interactive=True)
        assert r.consecutive_identical_frames == 0

    def test_unchanged_frame_after_action_event(self):
        """动作后帧无变化 → UNCHANGED_FRAME_AFTER_ACTION 事件（需求 16.8）。"""
        d = ScreenshotDiagnostics()
        png = _png((100, 100, 100))
        d.analyze(png, screen_on=True, interactive=True)
        d.record_action(success=True)
        r = d.analyze(png, screen_on=True, interactive=True)
        assert UNCHANGED_FRAME_AFTER_ACTION in r.events

    def test_no_event_without_action(self):
        """无动作时相同帧不产生 UNCHANGED_FRAME_AFTER_ACTION。"""
        d = ScreenshotDiagnostics()
        png = _png((100, 100, 100))
        d.analyze(png, screen_on=True, interactive=True)
        r = d.analyze(png, screen_on=True, interactive=True)
        assert UNCHANGED_FRAME_AFTER_ACTION not in r.events
