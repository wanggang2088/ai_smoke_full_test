"""区域亮度断言（`@luma:`）—— 把"变暗/变亮"这类判据从视觉猜测改成确定性比较。

为什么需要
----------
有一类预期结果本质是**画面亮度的变化**，但视觉裁判判不了它，原因是结构性的：
裁判每次只看**一张**截图，而"变暗/变亮"是**相对**判断，没有前一张做参照。

线上实测（Launcher「Wallpaper Dims in Dark Theme」开关）：
壁纸预览区亮度 OFF=150.0 → ON=105.2（暗 29.9%），肉眼并排看差异明显；
但压暗后仍是一张挺亮的蓝天图，裁判据实判成「正常亮色」→ 断言 FAIL(conf=0.8)，
而功能其实完全正常。这是**假失败**。

绕开的办法曾是把"变暗"写进 action 描述、断言只判开关颜色。那等于把一条预期结果
降级成注释：报告里看着通过，实际没验证壁纸有没有真的变暗。本模块把它变回可判定。

为什么不能用 `@adb:` 命令断言代替
--------------------------------
`@adb:` 只能比较命令 stdout。这个开关**没有 adb 可读的持久化值**：切换前后 dump
`system`/`secure`/`global` 共 1505 项设置，只有主板温度在变（噪声）；设备非
debuggable，`run-as` 读不到 Launcher 私有 SharedPreferences。判据只存在于画面里。

语法
----
写在步骤的 ``assertion`` 字段，区域在前、期望在后，用 `` => `` 分隔（同 `@adb:` 记法）::

    # 相对上一次采样：本步区域亮度至少下降 15%
    assertion: "@luma:0.05,0.13,0.95,0.36 => darker 15%"
    # 至少上升 15%
    assertion: "@luma:0.05,0.13,0.95,0.36 => brighter 15%"
    # 绝对亮度区间（0~255），不依赖历史
    assertion: "@luma:0,0,1,1 => range 90..120"

区域用**归一化比例** ``x1,y1,x2,y2``（0~1，左上原点），分辨率无关：换机型不用改用例。
省略区域（``@luma: => darker 15%``）等价于全屏 ``0,0,1,1``。

支持的 matcher
--------------
==============  ==========  ==============================================
matcher         期望参数    判定
==============  ==========  ==============================================
``darker``      百分比/值   相对**上一次采样**下降 ≥ 该幅度
``brighter``    百分比/值   相对**上一次采样**上升 ≥ 该幅度
``range``       ``lo..hi``  绝对亮度落在 [lo, hi]
``gt/ge/lt/le`` 数值        绝对亮度比较
==============  ==========  ==============================================

``darker/brighter`` 的期望值写 ``15%`` 按相对百分比算（|Δ| / 基准 ≥ 15%），
写 ``40`` 按绝对亮度差算（|Δ| ≥ 40）。百分比更适合跨壁纸/跨机型复用。

相对比较的基准从哪来
------------------
同一条用例内，**同一区域**上一次 `@luma:` 采样值（由 runner 通过 `LumaTracker`
在用例开始时清空）。所以"变暗"必须成对写：先有一步采到亮态，下一步才能判变暗。
首次采样没有基准时判**不成立**并在 explanation 里写明——不静默放行，避免
"第一步就写 darker" 这种写法看着通过、其实什么都没比。

置信度固定 1.0
--------------
与 `cmd_assertion` 同理：这是确定性数值比较，不是模型猜测，必须 ≥
`failure_classifier.MIN_BUSINESS_CONFIDENCE`(0.6)，否则会被归成「未有效验证」。

与屏幕亮度设置无关（不必在用例里锁亮度）
------------------------------------
判据叫"亮度"，很容易担心它被**背光亮度/自动亮度**带着走。实测不会
（2026-09-10，真机 16306705AR100136）：

  · 不动任何设置连拍 8 次（自动亮度 `screen_brightness_mode=1` 开着）：
    区域 luma 恒 103.964，全屏 103.307~103.313，**0 漂移**。
  · 关掉自动亮度后把 `screen_brightness` 在 10 ↔ 255 来回切 9 次：
    全屏 luma 103.522~103.561，**极差 0.04**（噪声级）。

原因：`adb shell screencap` 取的是**合成后的 framebuffer**；背光亮度作用在
显示面板上、位于 framebuffer 之后，不参与像素值。故 `@luma:` 天然免疫背光亮度
与自动亮度调节，用例**不需要**在 setup 里锁定亮度。

真正会改 screencap 像素的是**进入合成链路的颜色变换** —— 深色模式
（`ui_night_mode`）、夜间/护眼模式（`night_display_activated`）、
壁纸压暗等。深色模式通常本身就是被测功能；但挂测机若被人手开了护眼模式，
所有 `@luma:` 基线都会整体偏移，这属于环境预检该挡掉的变量。

排查提示：`@luma:` 数值异常**先怀疑画面内容变了**（页面切换/弹窗/列表滚动位置），
别先怀疑亮度。实测踩过：循环采样时忘了每轮先回桌面，桌面停在别的屏，
拍到 85.39 / 245.56 这种离谱值，看着极像"亮度影响了结果"。
采样脚本里一并打印 `dumpsys window | grep mCurrentFocus` 能立刻定位。
"""
from __future__ import annotations

import base64
import io
import logging
import re
from dataclasses import dataclass

from autoglm_test.models import AssertResult

logger = logging.getLogger(__name__)

LUMA_ASSERT_PREFIX = "@luma:"
EXPECT_SEPARATOR = "=>"
_SEPARATOR_RE = re.compile(r"\s*=>\s*")

MATCHER_DARKER = "darker"
MATCHER_BRIGHTER = "brighter"
MATCHER_RANGE = "range"
MATCHER_GT = "gt"
MATCHER_GE = "ge"
MATCHER_LT = "lt"
MATCHER_LE = "le"

_RELATIVE_MATCHERS = frozenset({MATCHER_DARKER, MATCHER_BRIGHTER})
_ABSOLUTE_MATCHERS = frozenset(
    {MATCHER_RANGE, MATCHER_GT, MATCHER_GE, MATCHER_LT, MATCHER_LE}
)
_VALID_MATCHERS = _RELATIVE_MATCHERS | _ABSOLUTE_MATCHERS

# 默认区域：全屏
DEFAULT_REGION = (0.0, 0.0, 1.0, 1.0)


class LumaAssertionSyntaxError(ValueError):
    """`@luma:` 断言写法不合法（应在 loader 校验期就被拦住）。"""


@dataclass(frozen=True)
class LumaAssertion:
    """解析后的亮度断言。"""

    raw: str
    region: tuple[float, float, float, float]
    matcher: str
    expected: str
    #: 相对 matcher 的阈值；is_percent 为 True 时表示相对百分比（0.15 = 15%）
    threshold: float = 0.0
    is_percent: bool = False
    #: 绝对 matcher 的界（range 用 lo/hi，其余只用 lo）
    lo: float = 0.0
    hi: float = 0.0

    @property
    def is_relative(self) -> bool:
        return self.matcher in _RELATIVE_MATCHERS

    @property
    def region_key(self) -> str:
        """区域标识：相对比较按区域分桶，避免不同区域互相串基准。"""
        return "%.4f,%.4f,%.4f,%.4f" % self.region


def is_luma_assertion(text: str | None) -> bool:
    """判断一条 assertion 是否为亮度断言（`@luma:` 开头）。"""
    return str(text or "").strip().startswith(LUMA_ASSERT_PREFIX)


def parse(text: str) -> LumaAssertion:
    """解析亮度断言文本 → LumaAssertion；写法不合法抛 LumaAssertionSyntaxError。"""
    raw = str(text or "").strip()
    if not is_luma_assertion(raw):
        raise LumaAssertionSyntaxError(
            f"亮度断言必须以 {LUMA_ASSERT_PREFIX} 开头: {raw!r}"
        )
    body = raw[len(LUMA_ASSERT_PREFIX):].strip()
    matches = list(_SEPARATOR_RE.finditer(body))
    if not matches:
        raise LumaAssertionSyntaxError(
            f"缺少期望段分隔符 '{EXPECT_SEPARATOR}'（格式："
            f"{LUMA_ASSERT_PREFIX}x1,y1,x2,y2 => darker 15%）: {raw!r}"
        )
    # 与 cmd_assertion 一致：多个分隔符不猜切分点，直接报错
    if len(matches) > 1:
        raise LumaAssertionSyntaxError(
            f"出现多个 '{EXPECT_SEPARATOR}'，无法确定期望段从哪开始: {raw!r}"
        )
    sep = matches[0]
    region_part, expect_part = body[:sep.start()].strip(), body[sep.end():].strip()

    region = _parse_region(region_part, raw)
    return _build(raw, region, expect_part)


def _parse_region(region_part: str, raw: str) -> tuple[float, float, float, float]:
    """区域段 → 归一化 (x1, y1, x2, y2)；为空则用全屏。"""
    if not region_part:
        return DEFAULT_REGION
    parts = [p.strip() for p in region_part.split(",") if p.strip()]
    if len(parts) != 4:
        raise LumaAssertionSyntaxError(
            f"区域必须是 4 个归一化坐标 x1,y1,x2,y2（0~1），当前 {len(parts)} 个: {raw!r}"
        )
    try:
        vals = [float(p) for p in parts]
    except ValueError as exc:
        raise LumaAssertionSyntaxError(f"区域坐标必须是数字: {raw!r}") from exc
    for name, v in zip(("x1", "y1", "x2", "y2"), vals):
        if not (0.0 <= v <= 1.0):
            raise LumaAssertionSyntaxError(
                f"区域坐标 {name}={v} 须在 [0,1] 区间: {raw!r}"
            )
    x1, y1, x2, y2 = vals
    if x2 <= x1 or y2 <= y1:
        raise LumaAssertionSyntaxError(
            f"区域必须满足 x2>x1 且 y2>y1（当前 {vals}）: {raw!r}"
        )
    return (x1, y1, x2, y2)


def _build(raw: str, region: tuple[float, float, float, float],
           expect_part: str) -> LumaAssertion:
    """期望段 → LumaAssertion。"""
    if not expect_part:
        raise LumaAssertionSyntaxError(f"期望段不能为空: {raw!r}")
    head, _, rest = expect_part.partition(" ")
    matcher = head.lower()
    rest = rest.strip()
    if matcher not in _VALID_MATCHERS:
        raise LumaAssertionSyntaxError(
            f"不支持的 matcher {head!r}（支持 "
            f"{'/'.join(sorted(_VALID_MATCHERS))}）: {raw!r}"
        )
    if not rest:
        raise LumaAssertionSyntaxError(f"matcher {matcher} 缺少期望值: {raw!r}")

    if matcher in _RELATIVE_MATCHERS:
        is_percent = rest.endswith("%")
        num_text = rest[:-1].strip() if is_percent else rest
        try:
            num = float(num_text)
        except ValueError as exc:
            raise LumaAssertionSyntaxError(
                f"{matcher} 的期望值必须是数字或百分比（如 15%）: {raw!r}"
            ) from exc
        if num <= 0:
            raise LumaAssertionSyntaxError(
                f"{matcher} 的幅度必须为正数（当前 {num}）: {raw!r}"
            )
        threshold = num / 100.0 if is_percent else num
        return LumaAssertion(
            raw=raw, region=region, matcher=matcher, expected=rest,
            threshold=threshold, is_percent=is_percent,
        )

    if matcher == MATCHER_RANGE:
        if ".." not in rest:
            raise LumaAssertionSyntaxError(
                f"range 期望值格式应为 lo..hi（当前 {rest!r}）: {raw!r}"
            )
        lo_text, _, hi_text = rest.partition("..")
        try:
            lo, hi = float(lo_text.strip()), float(hi_text.strip())
        except ValueError as exc:
            raise LumaAssertionSyntaxError(
                f"range 的上下界必须是数字: {raw!r}"
            ) from exc
        if lo > hi:
            raise LumaAssertionSyntaxError(
                f"range 下界 {lo} 大于上界 {hi}: {raw!r}"
            )
        return LumaAssertion(
            raw=raw, region=region, matcher=matcher, expected=rest, lo=lo, hi=hi
        )

    try:
        lo = float(rest)
    except ValueError as exc:
        raise LumaAssertionSyntaxError(
            f"{matcher} 的期望值必须是数字: {raw!r}"
        ) from exc
    return LumaAssertion(
        raw=raw, region=region, matcher=matcher, expected=rest, lo=lo
    )


def region_luma(png_bytes: bytes, region: tuple[float, float, float, float]) -> float:
    """计算 PNG 指定归一化区域的平均亮度（ITU-R 601 luma，0~255）。

    Raises:
        RuntimeError: Pillow 未安装或图片无法解析（归 platform_failure，不误报业务失败）。
    """
    try:
        from PIL import Image, ImageStat
    except ImportError as exc:  # pragma: no cover - 依赖缺失属环境问题
        raise RuntimeError(
            "@luma: 断言需要 Pillow（pip install pillow）"
        ) from exc

    try:
        im = Image.open(io.BytesIO(png_bytes)).convert("RGB")
    except Exception as exc:  # noqa: BLE001 - 任何解码失败都归执行环境问题
        raise RuntimeError(f"@luma: 截图解析失败: {exc}") from exc

    w, h = im.size
    x1, y1, x2, y2 = region
    box = (
        max(0, min(w - 1, int(round(x1 * w)))),
        max(0, min(h - 1, int(round(y1 * h)))),
        max(1, min(w, int(round(x2 * w)))),
        max(1, min(h, int(round(y2 * h)))),
    )
    # clamp 后仍可能退化成 0 宽/高（极端比例 + 小图），补成至少 1px 避免 crop 抛错
    if box[2] <= box[0]:
        box = (box[0], box[1], box[0] + 1, box[3])
    if box[3] <= box[1]:
        box = (box[0], box[1], box[2], box[1] + 1)

    r, g, b = ImageStat.Stat(im.crop(box)).mean
    return 0.299 * r + 0.587 * g + 0.114 * b


def luma_from_base64(b64: str, region: tuple[float, float, float, float]) -> float:
    """从 base64 截图算区域亮度（runner 手里的截图就是 base64）。"""
    try:
        raw = base64.b64decode(b64 or "", validate=False)
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(f"@luma: base64 截图解码失败: {exc}") from exc
    if not raw:
        raise RuntimeError("@luma: 截图为空，无法计算亮度")
    return region_luma(raw, region)


class LumaTracker:
    """按区域记住上一次亮度采样，供相对 matcher 取基准。

    runner 在**每条用例开始时** reset()：跨用例串基准会让"变暗"判到上一条用例的画面上。
    """

    def __init__(self) -> None:
        self._last: dict[str, float] = {}

    def reset(self) -> None:
        self._last.clear()

    def get(self, region_key: str) -> float | None:
        return self._last.get(region_key)

    def set(self, region_key: str, value: float) -> None:
        self._last[region_key] = value


def _result(spec: LumaAssertion, passed: bool, explanation: str) -> AssertResult:
    """统一构造 AssertResult：confidence 固定 1.0（确定性比较，非模型猜测）。"""
    return AssertResult(
        passed=passed,
        assertion=spec.raw,
        explanation=explanation,
        confidence=1.0,
    )


def evaluate(spec: LumaAssertion, current: float,
             baseline: float | None) -> AssertResult:
    """按 spec 判定当前亮度，返回 AssertResult（confidence 固定 1.0）。"""
    if spec.matcher == MATCHER_RANGE:
        passed = spec.lo <= current <= spec.hi
        expl = "区域平均亮度 %.2f %s [%.2f, %.2f]" % (
            current, "落在" if passed else "不在", spec.lo, spec.hi,
        )
        return _result(spec, passed, expl)

    if spec.matcher in (MATCHER_GT, MATCHER_GE, MATCHER_LT, MATCHER_LE):
        ops = {
            MATCHER_GT: (lambda a, b: a > b, ">"),
            MATCHER_GE: (lambda a, b: a >= b, ">="),
            MATCHER_LT: (lambda a, b: a < b, "<"),
            MATCHER_LE: (lambda a, b: a <= b, "<="),
        }
        fn, sym = ops[spec.matcher]
        passed = fn(current, spec.lo)
        expl = "区域平均亮度 %.2f %s %s %.2f" % (
            current, "满足" if passed else "不满足", sym, spec.lo,
        )
        return _result(spec, passed, expl)

    # 相对比较：必须有基准
    if baseline is None:
        return _result(
            spec,
            False,
            "区域平均亮度 %.2f，但没有可比的上一次采样 —— `%s` 是相对判定，"
            "需要前一步先对同一区域做一次 @luma: 采样作基准"
            "（例如先断言亮态 range，再在下一步断言 %s）"
            % (current, spec.matcher, spec.matcher),
        )

    delta = current - baseline
    if spec.is_percent:
        # 基准接近 0 时相对百分比没有意义（除零/放大噪声），退化成绝对差比较
        if baseline <= 1e-6:
            actual = abs(delta)
            need = spec.threshold * 255.0
            unit = "绝对差（基准≈0，按绝对值判）"
        else:
            actual = abs(delta) / baseline
            need = spec.threshold
            unit = "相对幅度"
    else:
        actual = abs(delta)
        need = spec.threshold
        unit = "绝对差"

    direction_ok = delta < 0 if spec.matcher == MATCHER_DARKER else delta > 0
    magnitude_ok = actual >= need
    passed = direction_ok and magnitude_ok

    def _fmt(v: float) -> str:
        return ("%.1f%%" % (v * 100)) if (spec.is_percent and baseline > 1e-6) else "%.2f" % v

    if not direction_ok:
        why = "方向不符（期望%s，实际%s）" % (
            "变暗" if spec.matcher == MATCHER_DARKER else "变亮",
            "变亮" if delta > 0 else ("变暗" if delta < 0 else "无变化"),
        )
    elif not magnitude_ok:
        why = "幅度不足（%s %s < 阈值 %s）" % (unit, _fmt(actual), _fmt(need))
    else:
        why = "%s %s ≥ 阈值 %s" % (unit, _fmt(actual), _fmt(need))

    expl = "区域平均亮度 %.2f → %.2f（Δ%+.2f），%s：%s" % (
        baseline, current, delta, "通过" if passed else "不通过", why,
    )
    return _result(spec, passed, expl)


def check_syntax(text: str) -> str | None:
    """只做语法体检：合法返回 None，不合法返回错误描述（供 loader.validate 汇总）。"""
    try:
        parse(text)
    except LumaAssertionSyntaxError as exc:
        return str(exc)
    return None
