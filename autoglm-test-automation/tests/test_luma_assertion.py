"""`@luma:` 亮度断言单测。

背景：视觉裁判判不了"变暗/变亮"——它每次只看一张截图，没有前一张做参照，
只能按绝对观感答"这图挺亮的"。实测 Launcher「Wallpaper Dims in Dark Theme」
壁纸预览 150.0→105.2（暗 29.9%）功能正常，却被判 FAIL(conf=0.8)。
本模块把该判据改成确定性数值比较，用例里才能把"变暗"写回 assertion。
"""
from __future__ import annotations

import base64
import io

import pytest

from autoglm_test import luma_assertion as la


# ---------------------------------------------------------------- 辅助
def _png_b64(rgb: tuple[int, int, int], size=(40, 40)) -> str:
    """生成纯色 PNG 的 base64（用于构造已知亮度的截图）。"""
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", size, rgb).save(buf, format="PNG")
    return base64.b64encode(buf.getvalue()).decode("ascii")


def _half_png_b64(top: tuple[int, int, int], bottom: tuple[int, int, int],
                  size=(40, 40)) -> str:
    """上下两半不同颜色，用于验证区域裁剪真的生效。"""
    from PIL import Image

    im = Image.new("RGB", size, top)
    for y in range(size[1] // 2, size[1]):
        for x in range(size[0]):
            im.putpixel((x, y), bottom)
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return base64.b64encode(buf.getvalue()).decode("ascii")


def _luma(rgb: tuple[int, int, int]) -> float:
    r, g, b = rgb
    return 0.299 * r + 0.587 * g + 0.114 * b


# ---------------------------------------------------------------- 识别
class TestIsLumaAssertion:
    def test_recognizes_prefix(self):
        assert la.is_luma_assertion("@luma:0,0,1,1 => darker 15%")
        assert la.is_luma_assertion("  @luma: => brighter 10%  ")

    def test_rejects_other_assertions(self):
        assert not la.is_luma_assertion("开关呈蓝色开启状态")
        assert not la.is_luma_assertion("@adb:shell getprop x => eq 1")
        assert not la.is_luma_assertion(None)
        assert not la.is_luma_assertion("")


# ---------------------------------------------------------------- 解析
class TestParseRegion:
    def test_full_region_when_omitted(self):
        spec = la.parse("@luma: => darker 15%")
        assert spec.region == la.DEFAULT_REGION

    def test_explicit_region(self):
        spec = la.parse("@luma:0.05,0.13,0.95,0.36 => darker 15%")
        assert spec.region == (0.05, 0.13, 0.95, 0.36)

    def test_region_key_buckets_by_region(self):
        """不同区域必须分桶，否则相对比较会互相串基准。"""
        a = la.parse("@luma:0,0,1,0.5 => darker 5%")
        b = la.parse("@luma:0,0.5,1,1 => darker 5%")
        assert a.region_key != b.region_key

    @pytest.mark.parametrize("text", [
        "@luma:0,0,1 => darker 5%",              # 少一个坐标
        "@luma:0,0,1,1,1 => darker 5%",          # 多一个坐标
        "@luma:a,0,1,1 => darker 5%",            # 非数字
        "@luma:0,0,1.5,1 => darker 5%",          # 越界
        "@luma:0.5,0,0.5,1 => darker 5%",        # x2 == x1
        "@luma:0,0.8,1,0.2 => darker 5%",        # y2 < y1
    ])
    def test_illegal_region_rejected(self, text):
        with pytest.raises(la.LumaAssertionSyntaxError):
            la.parse(text)


class TestParseExpectation:
    def test_percent_threshold(self):
        spec = la.parse("@luma:0,0,1,1 => darker 15%")
        assert spec.matcher == la.MATCHER_DARKER
        assert spec.is_percent is True
        assert spec.threshold == pytest.approx(0.15)
        assert spec.is_relative is True

    def test_absolute_threshold(self):
        spec = la.parse("@luma:0,0,1,1 => brighter 40")
        assert spec.is_percent is False
        assert spec.threshold == pytest.approx(40.0)

    def test_range(self):
        spec = la.parse("@luma:0,0,1,1 => range 90..120")
        assert (spec.lo, spec.hi) == (90.0, 120.0)
        assert spec.is_relative is False

    def test_comparison_matchers(self):
        assert la.parse("@luma: => gt 100").lo == 100.0
        assert la.parse("@luma: => le 50").matcher == la.MATCHER_LE

    @pytest.mark.parametrize("text", [
        "@luma:0,0,1,1 darker 15%",              # 缺分隔符
        "@luma:0,0,1,1 => darker 15% => x",      # 多个分隔符
        "@luma:0,0,1,1 => dimmer 15%",           # 未支持 matcher
        "@luma:0,0,1,1 => darker",               # 缺期望值
        "@luma:0,0,1,1 => darker abc",           # 非数字
        "@luma:0,0,1,1 => darker -5%",           # 负幅度
        "@luma:0,0,1,1 => darker 0%",            # 零幅度
        "@luma:0,0,1,1 => range 120..90",        # 上下界反了
        "@luma:0,0,1,1 => range 90",             # 缺 ..
        "@luma:0,0,1,1 => ",                     # 空期望
    ])
    def test_illegal_expectation_rejected(self, text):
        with pytest.raises(la.LumaAssertionSyntaxError):
            la.parse(text)

    def test_non_luma_text_rejected(self):
        with pytest.raises(la.LumaAssertionSyntaxError):
            la.parse("开关呈蓝色开启状态")


class TestCheckSyntax:
    def test_returns_none_for_legal(self):
        assert la.check_syntax("@luma:0,0,1,1 => darker 15%") is None

    def test_returns_message_for_illegal(self):
        msg = la.check_syntax("@luma:0,0,1,1 => dimmer 15%")
        assert msg and "dimmer" in msg


# ---------------------------------------------------------------- 亮度计算
class TestRegionLuma:
    def test_pure_color_luma(self):
        b64 = _png_b64((255, 255, 255))
        assert la.luma_from_base64(b64, (0, 0, 1, 1)) == pytest.approx(255.0, abs=0.5)
        b64 = _png_b64((0, 0, 0))
        assert la.luma_from_base64(b64, (0, 0, 1, 1)) == pytest.approx(0.0, abs=0.5)

    def test_region_crop_actually_applied(self):
        """上半白下半黑：只取上半应接近 255，只取下半应接近 0。"""
        b64 = _half_png_b64((255, 255, 255), (0, 0, 0))
        top = la.luma_from_base64(b64, (0, 0, 1, 0.5))
        bottom = la.luma_from_base64(b64, (0, 0.5, 1, 1))
        assert top > 250 and bottom < 5

    def test_matches_measured_wallpaper_values(self):
        """用实测色值验证 luma 公式与线上统计口径一致。

        线上壁纸预览区 RGB 均值：OFF=(112.3,157.4,210.8) ON=(78.9,110.3,147.8)，
        对应亮度 150.0 / 105.2（暗 29.9%）。
        """
        off = _luma((112, 157, 211))
        on = _luma((79, 110, 148))
        assert off == pytest.approx(150.0, abs=1.0)
        assert on == pytest.approx(105.2, abs=1.5)
        assert (off - on) / off == pytest.approx(0.299, abs=0.02)

    def test_empty_screenshot_raises(self):
        with pytest.raises(RuntimeError):
            la.luma_from_base64("", (0, 0, 1, 1))

    def test_undecodable_screenshot_raises(self):
        with pytest.raises(RuntimeError):
            la.luma_from_base64(base64.b64encode(b"not-a-png").decode(), (0, 0, 1, 1))


# ---------------------------------------------------------------- 判定
class TestEvaluateAbsolute:
    def test_range_pass_and_fail(self):
        spec = la.parse("@luma:0,0,1,1 => range 90..120")
        assert la.evaluate(spec, 105.0, None).passed is True
        assert la.evaluate(spec, 150.0, None).passed is False

    def test_range_boundaries_inclusive(self):
        spec = la.parse("@luma: => range 90..120")
        assert la.evaluate(spec, 90.0, None).passed is True
        assert la.evaluate(spec, 120.0, None).passed is True

    @pytest.mark.parametrize("matcher,value,expect", [
        ("gt 100", 101.0, True), ("gt 100", 100.0, False),
        ("ge 100", 100.0, True), ("lt 100", 99.0, True),
        ("le 100", 100.0, True), ("le 100", 101.0, False),
    ])
    def test_comparisons(self, matcher, value, expect):
        spec = la.parse("@luma: => " + matcher)
        assert la.evaluate(spec, value, None).passed is expect

    def test_absolute_needs_no_baseline(self):
        """绝对判定不依赖历史，首步就能用。"""
        spec = la.parse("@luma: => range 0..255")
        assert la.evaluate(spec, 123.0, None).passed is True

    def test_confidence_is_one(self):
        """确定性比较必须 conf=1.0，否则会被归成「未有效验证」。"""
        spec = la.parse("@luma: => range 0..255")
        assert la.evaluate(spec, 1.0, None).confidence == 1.0


class TestEvaluateRelative:
    def test_darker_passes_on_measured_drop(self):
        """实测 150.0→105.2（暗 29.9%）应满足 darker 15%。"""
        spec = la.parse("@luma:0.05,0.13,0.95,0.36 => darker 15%")
        r = la.evaluate(spec, 105.2, 150.0)
        assert r.passed is True
        assert "150.00" in r.explanation and "105.20" in r.explanation

    def test_brighter_passes_on_measured_rise(self):
        spec = la.parse("@luma:0.05,0.13,0.95,0.36 => brighter 15%")
        assert la.evaluate(spec, 150.0, 105.2).passed is True

    def test_direction_matters(self):
        """变亮了却断言 darker → 不通过，且 explanation 说清是方向问题。"""
        spec = la.parse("@luma: => darker 15%")
        r = la.evaluate(spec, 150.0, 105.2)
        assert r.passed is False
        assert "方向不符" in r.explanation

    def test_magnitude_below_threshold_fails(self):
        """只暗了 5% < 阈值 15% → 不通过（挡住"几乎没变"被判成变暗）。"""
        spec = la.parse("@luma: => darker 15%")
        r = la.evaluate(spec, 95.0, 100.0)
        assert r.passed is False
        assert "幅度不足" in r.explanation

    def test_absolute_threshold_mode(self):
        spec = la.parse("@luma: => darker 40")
        assert la.evaluate(spec, 105.0, 150.0).passed is True    # Δ=45 ≥ 40
        assert la.evaluate(spec, 120.0, 150.0).passed is False   # Δ=30 < 40

    def test_missing_baseline_fails_loudly(self):
        """首次采样没基准时必须判不成立并说明原因，不能静默放行。

        静默放行会让「第一步就写 darker」的用例看着通过、其实什么都没比。
        """
        spec = la.parse("@luma: => darker 15%")
        r = la.evaluate(spec, 105.0, None)
        assert r.passed is False
        assert "没有可比的上一次采样" in r.explanation
        assert r.confidence == 1.0        # 是确定性结论，不是"未验证"

    def test_zero_baseline_falls_back_to_absolute(self):
        """基准≈0 时相对百分比会除零/放大噪声，退化成绝对差判定。"""
        spec = la.parse("@luma: => brighter 10%")
        r = la.evaluate(spec, 30.0, 0.0)
        assert r.passed is True           # Δ=30 ≥ 0.10*255=25.5
        assert "基准≈0" in r.explanation

    def test_no_change_fails_both_directions(self):
        for matcher in ("darker 5%", "brighter 5%"):
            spec = la.parse("@luma: => " + matcher)
            assert la.evaluate(spec, 100.0, 100.0).passed is False


# ---------------------------------------------------------------- 基准跟踪
class TestLumaTracker:
    def test_set_and_get(self):
        t = la.LumaTracker()
        assert t.get("k") is None
        t.set("k", 150.0)
        assert t.get("k") == 150.0

    def test_regions_isolated(self):
        t = la.LumaTracker()
        t.set("a", 150.0)
        assert t.get("b") is None

    def test_reset_clears(self):
        """跨用例必须清空，否则"变暗"会判到上一条用例的画面上。"""
        t = la.LumaTracker()
        t.set("k", 150.0)
        t.reset()
        assert t.get("k") is None
