"""命令断言（`@adb:` 前缀）：读一个 adb 值就地判定，**不调大模型、不看截图**。

为什么需要
----------
一类断言的判据本来就是**确定值**，不是画面：蓝牙开关的 `settings get global bluetooth_on`、
电量的 `dumpsys battery`、当前 Activity、系统属性……让视觉裁判去"看图猜"这些值，是把
一个 0.01s 的确定性比较换成 0.6~40s 的概率判断，既慢又会引入假失败。

在有本模块之前，用例只能靠 shell 自己判，把判定塞进命令里：

    action: "@adb:shell sh -c 'test \\"$(settings get global bluetooth_on)\\" = 0'"

这个写法有四个真问题，都不是风格问题：

1. **真 bug 被记成平台问题、不拦门禁**。`test` 不成立 → 退出码 1 → `_adb_run` 抛
   RuntimeError → 步骤 ERROR → `failure_classifier.classify_case` 把 ERROR 一律归
   `platform_failure`（owner=module、`blocks_gate=False`）。也就是说蓝牙真的没关上，
   报告里写的却是"平台问题、未有效验证"，MR 照样能合。业务失败必须落到 FAILED。
2. **报告里看不到实际值**。只有 `returncode=1`，不知道读到的是 2 还是空串。
3. **范围、包含、正则判不了**。shell 里拼 `[ $v -ge 20 ]` 还要再套一层引号转义。
4. **YAML 三层引号嵌套**（YAML → sh -c → 命令替换）极易写错，且错在运行期才暴露。

语法
----
写在步骤的 ``assertion`` 字段（不是 action），命令在前、期望在后，用 `` => `` 分隔::

    assertion: "@adb:shell settings get global bluetooth_on => eq 1"
    assertion: "@adb:getprop sys.boot_completed => eq 1"
    assertion: "@adb:shell cmd battery get level => range 20..100"
    assertion: "@adb:shell dumpsys bluetooth_manager => contains STATE_ON"
    assertion: "@adb:shell dumpsys window | grep mCurrentFocus => regex Launcher"
    assertion: "@adb:shell settings get global bluetooth_on => eq 1 within 10"

为什么"命令在前、期望在后"：命令里可能出现任何字符（管道、引号、`$`、`==`），
把期望放末尾、用 `` => `` 分隔（两侧空白可有可无），命令段就不需要任何转义。

支持的 matcher
--------------
==============  ==============  ================================================
matcher         期望参数        判定（对 stdout）
==============  ==============  ================================================
``eq``          值              去空白后相等；两边都是数字时按**数值**比（1 == 1.0）
``ne``          值              不相等
``contains``    子串            子串出现在 stdout 中
``not_contains``子串            子串未出现
``regex``       正则            ``re.search``（带 MULTILINE，``^`` 匹配行首）
``range``       ``lo..hi``      取出数值且 lo ≤ 值 ≤ hi（含端点）
``gt/ge/lt/le`` 数值            数值比较
``empty``       —               stdout 去空白后为空
``not_empty``   —               stdout 去空白后非空
``exit0``       —               命令退出码为 0（只关心命令成不成功）
==============  ==============  ================================================

数值取法（数值类 matcher）：stdout 整体能转数字就直接用；否则从输出里提取数字，
且**必须恰好只有一个**：0 个 → 判不成立（explanation 带原始 stdout）；1 个 → 用它比较
（`  level: 95` → 95）；**≥2 个 → 抛错（步骤 ERROR），不猜**。

为什么不"取第一个"：真机实测 `dumpsys battery` 的首个数字是
`Max charging current: 900000`，不是电量 —— `range 1..100` 会拿 900000 去比，
判定看着执行了、其实比错了对象。这种"静默比错"正是本模块要消灭的失效模式。
宁可报错让作者把命令收窄（`cmd battery get level` → `95`），也不要猜。

``within <秒>``：轮询窗口，缺省 5 秒、间隔 0.5 秒（见 DEFAULT_WITHIN_SECONDS）。
Android 的 settings/属性常在命令返回后才落值（开关动画、异步广播），单次读易抖。
判定成立即返回，**通过路径不产生额外耗时**；只有不成立才会等满窗口。写 `within 0` 关掉轮询。

退出码不参与判定（除 ``exit0``）
-------------------------------
`dumpsys x | grep y` 找不到时退出码是 1 —— 这在 ``empty`` / ``not_contains`` 语义下是
**正常数据**，不是执行失败。所以本模块用不 raise 的 capture 接口，只读 stdout 判定，
退出码仅写进 explanation 供排查。真正的执行链路问题（设备掉线/adb 缺失/超时）由
调用方抛 DeviceConnectionError / StepTimeoutError，归 platform_failure。

置信度固定 1.0
--------------
这是确定性比较，不是模型猜测。必须 ≥ `failure_classifier.MIN_BUSINESS_CONFIDENCE`(0.6)，
否则会被归成 `assert_unresolved`「未有效验证」——那正是本模块要消除的东西。
"""
from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass
from typing import Callable

from autoglm_test.models import AssertResult

logger = logging.getLogger(__name__)

# 命令断言前缀（与 action 侧的 @adb: 直通指令保持同一记法，降低记忆成本）
CMD_ASSERT_PREFIX = "@adb:"
# 命令段与期望段的分隔符。两侧空白可有可无（`x => eq 1` / `x=>eq 1` 都认）——
# 空白写法不统一是必然的，为此报「缺少分隔符」只会让人误以为语法记错了。
EXPECT_SEPARATOR = "=>"
_SEPARATOR_RE = re.compile(r"\s*=>\s*")
# 轮询默认窗口与间隔（秒）
DEFAULT_WITHIN_SECONDS = 5.0
POLL_INTERVAL_SECONDS = 0.5
# 单条 adb 命令的执行超时下限/上限（秒），由调用方按 step.timeout 收敛后传入
MIN_CMD_TIMEOUT = 5
MAX_CMD_TIMEOUT = 30
# 确定性判定的置信度（固定 1.0，见模块 docstring）
DETERMINISTIC_CONFIDENCE = 1.0

# 支持的命令前缀：shell <命令> / getprop <属性>
_CMD_SHELL = "shell"
_CMD_GETPROP = "getprop"
_SUPPORTED_CMDS = (_CMD_SHELL, _CMD_GETPROP)

# 需要期望参数的 matcher
_MATCHERS_WITH_ARG = frozenset({
    "eq", "ne", "contains", "not_contains", "regex", "range", "gt", "ge", "lt", "le",
})
# 不带参数的 matcher
_MATCHERS_NO_ARG = frozenset({"empty", "not_empty", "exit0"})
ALL_MATCHERS = _MATCHERS_WITH_ARG | _MATCHERS_NO_ARG

_NUMBER_RE = re.compile(r"-?\d+(?:\.\d+)?")
_RANGE_RE = re.compile(r"^(-?\d+(?:\.\d+)?)\s*\.\.\s*(-?\d+(?:\.\d+)?)$")

# 设备掉线类特征（出现在 stderr 时按平台问题上抛，不能算业务失败）
_DEVICE_LOST_SIGNS = (
    "device offline", "device not found", "no devices/emulators found",
    "device unauthorized", "device still authorizing", "adb: no devices",
)

class CmdAssertionSyntaxError(ValueError):
    """命令断言写法不合法（在 loader 校验期与运行期都用它报错）。"""


class AmbiguousNumberError(ValueError):
    """数值类 matcher 遇到多个数字：无法确定用哪个，拒绝猜测。

    只能在运行期发现（取决于真机输出），所以走步骤 ERROR 而不是加载期校验。
    """


@dataclass(frozen=True)
class CmdOutput:
    """一次 adb 命令的采集结果（退出码不判成败，见模块 docstring）。"""

    exit_code: int
    stdout: str = ""
    stderr: str = ""

    @property
    def text(self) -> str:
        return (self.stdout or "").strip()


@dataclass(frozen=True)
class CmdAssertion:
    """解析后的命令断言。"""

    raw: str                    # 原始 assertion 文本（写进报告，便于对照用例）
    adb_args: tuple[str, ...]   # 传给 adb 的参数，如 ("shell", "settings get global bluetooth_on")
    matcher: str
    expected: str = ""
    within: float = DEFAULT_WITHIN_SECONDS

    @property
    def command_desc(self) -> str:
        """可读命令描述（写进 explanation）。"""
        return "adb " + " ".join(self.adb_args)


def is_cmd_assertion(text: str | None) -> bool:
    """判断一条 assertion 是否为命令断言（`@adb:` 开头）。"""
    return str(text or "").strip().startswith(CMD_ASSERT_PREFIX)


def parse(text: str) -> CmdAssertion:
    """解析命令断言文本 → CmdAssertion；写法不合法抛 CmdAssertionSyntaxError。"""
    raw = str(text or "").strip()
    if not is_cmd_assertion(raw):
        raise CmdAssertionSyntaxError(
            f"命令断言必须以 {CMD_ASSERT_PREFIX} 开头: {raw!r}"
        )
    body = raw[len(CMD_ASSERT_PREFIX):].strip()
    matches = list(_SEPARATOR_RE.finditer(body))
    if not matches:
        raise CmdAssertionSyntaxError(
            f"缺少期望段分隔符 '{EXPECT_SEPARATOR}'（格式："
            f"{CMD_ASSERT_PREFIX}shell <命令> => <matcher> [期望值] [within 秒]）: {raw!r}"
        )
    # 出现多个分隔符时直接报错，不猜切分点：静默按某一个切开会解析出一个"能跑但判错"的断言，
    # 那种错只有对着报告逐条核对才能发现。
    if len(matches) > 1:
        raise CmdAssertionSyntaxError(
            f"出现多个 '{EXPECT_SEPARATOR}'，无法确定期望段从哪开始: {raw!r}"
        )
    sep = matches[0]
    cmd_part, expect_part = body[:sep.start()], body[sep.end():]

    adb_args = _parse_command(cmd_part.strip(), raw)
    matcher, expected, within = _parse_expectation(expect_part.strip(), raw)
    return CmdAssertion(
        raw=raw, adb_args=adb_args, matcher=matcher, expected=expected, within=within
    )


def _parse_command(cmd_part: str, raw: str) -> tuple[str, ...]:
    """命令段 → adb 参数元组。只放开 shell / getprop 两种。"""
    if not cmd_part:
        raise CmdAssertionSyntaxError(f"命令段不能为空: {raw!r}")
    head, _, rest = cmd_part.partition(" ")
    key = head.lower()
    rest = rest.strip()
    if key not in _SUPPORTED_CMDS:
        raise CmdAssertionSyntaxError(
            f"不支持的命令类型 {head!r}（只支持 {'/'.join(_SUPPORTED_CMDS)}）: {raw!r}"
        )
    if not rest:
        raise CmdAssertionSyntaxError(f"{key} 缺少参数: {raw!r}")
    if key == _CMD_GETPROP:
        # getprop 是 shell 子命令；这里只是让用例少写一个 shell，语义完全一致
        return ("shell", f"getprop {rest}")
    # 整条 shell 命令作为**单个**参数交给 adb：管道/引号/$() 由设备侧 sh 解释，
    # 拆词会把 `dumpsys window | grep x` 里的管道当成 adb 自己的参数。
    return ("shell", rest)


def _parse_expectation(expect_part: str, raw: str) -> tuple[str, str, float]:
    """期望段 → (matcher, expected, within)。"""
    tokens = expect_part.split()
    if not tokens:
        raise CmdAssertionSyntaxError(f"期望段不能为空: {raw!r}")
    matcher = tokens[0].lower()
    if matcher not in ALL_MATCHERS:
        raise CmdAssertionSyntaxError(
            f"未支持的 matcher {tokens[0]!r}（可用: {', '.join(sorted(ALL_MATCHERS))}）: {raw!r}"
        )
    rest = tokens[1:]

    within = DEFAULT_WITHIN_SECONDS
    if len(rest) >= 2 and rest[-2].lower() == "within":
        try:
            within = float(rest[-1])
        except ValueError as exc:
            raise CmdAssertionSyntaxError(
                f"within 的秒数不是数字: {rest[-1]!r}: {raw!r}"
            ) from exc
        if within < 0:
            raise CmdAssertionSyntaxError(f"within 的秒数不能为负: {within}: {raw!r}")
        rest = rest[:-2]
    elif rest and rest[-1].lower() == "within":
        raise CmdAssertionSyntaxError(f"within 后面缺少秒数: {raw!r}")

    expected = " ".join(rest)
    if matcher in _MATCHERS_WITH_ARG and not expected:
        raise CmdAssertionSyntaxError(f"matcher {matcher} 缺少期望值: {raw!r}")
    if matcher in _MATCHERS_NO_ARG and expected:
        raise CmdAssertionSyntaxError(
            f"matcher {matcher} 不接期望值，但写了 {expected!r}: {raw!r}"
        )
    if matcher == "range":
        _parse_range(expected, raw)          # 提前校验，把写错的范围拦在加载期
    elif matcher in ("gt", "ge", "lt", "le"):
        _parse_float(expected, raw)
    elif matcher == "regex":
        try:
            re.compile(expected)
        except re.error as exc:
            raise CmdAssertionSyntaxError(f"正则不合法（{exc}）: {raw!r}") from exc
    return matcher, expected, within


def _parse_range(expected: str, raw: str) -> tuple[float, float]:
    m = _RANGE_RE.match(expected.strip())
    if not m:
        raise CmdAssertionSyntaxError(
            f"range 期望值应写成 lo..hi（如 20..100），当前 {expected!r}: {raw!r}"
        )
    lo, hi = float(m.group(1)), float(m.group(2))
    if lo > hi:
        raise CmdAssertionSyntaxError(f"range 的下界大于上界: {expected!r}: {raw!r}")
    return lo, hi


def _parse_float(expected: str, raw: str) -> float:
    try:
        return float(expected.strip())
    except ValueError as exc:
        raise CmdAssertionSyntaxError(
            f"期望值应为数值，当前 {expected!r}: {raw!r}"
        ) from exc


def extract_numbers(text: str) -> list[float]:
    """提取输出中的所有数值：整体能转数字则返回单元素列表，否则按正则全部提取。"""
    s = str(text or "").strip()
    if not s:
        return []
    try:
        return [float(s)]
    except ValueError:
        pass
    return [float(m.group()) for m in _NUMBER_RE.finditer(s)]


def extract_number(text: str) -> float | None:
    """取唯一数值：恰好一个时返回它，0 个或多个都返回 None（调用方区分处理）。

    不做"取第一个"的兜底：真机实测 `dumpsys battery` 首个数字是
    `Max charging current: 900000` 而不是电量，猜第一个会静默比错对象。
    """
    numbers = extract_numbers(text)
    return numbers[0] if len(numbers) == 1 else None


def check_syntax(text: str) -> str | None:
    """只做语法体检：合法返回 None，不合法返回错误描述（供 loader.validate 汇总）。"""
    try:
        parse(text)
    except CmdAssertionSyntaxError as exc:
        return str(exc)
    return None


def _match(spec: CmdAssertion, out: CmdOutput) -> tuple[bool, str]:
    """按 matcher 判定一次采集结果，返回 (是否成立, 判据描述)。"""
    text = out.text
    m = spec.matcher

    if m == "exit0":
        return out.exit_code == 0, f"退出码={out.exit_code}"
    if m == "empty":
        return not text, f"输出={text!r}"
    if m == "not_empty":
        return bool(text), f"输出={text!r}"
    if m == "contains":
        return spec.expected in (out.stdout or ""), f"输出={_clip(text)!r}"
    if m == "not_contains":
        return spec.expected not in (out.stdout or ""), f"输出={_clip(text)!r}"
    if m == "regex":
        hit = re.search(spec.expected, out.stdout or "", re.MULTILINE)
        return hit is not None, f"输出={_clip(text)!r}"
    if m in ("eq", "ne"):
        equal = _values_equal(text, spec.expected)
        return (equal if m == "eq" else not equal), f"实际={text!r}"

    # 以下都是数值类
    numbers = extract_numbers(text)
    if len(numbers) > 1:
        # 不猜第几个：猜错会得到一个"看着执行了、其实比错对象"的判定，比报错危险得多。
        # 抛错 → 步骤 ERROR（归 platform_failure、不拦门禁），并直接给出收窄命令的建议。
        raise AmbiguousNumberError(
            f"命令输出里有 {len(numbers)} 个数字（{', '.join(_fmt_num(n) for n in numbers[:5])}"
            f"{' ...' if len(numbers) > 5 else ''}），无法确定该用哪个，不做猜测。\n"
            f"    断言: {spec.raw}\n"
            f"    输出: {_clip(text, 200)!r}\n"
            f"    修复: 把命令收窄到只输出目标值，例如 "
            f"`cmd battery get level` 而不是 `dumpsys battery`；"
            f"或用 grep/awk 取出单个字段。"
        )
    value = numbers[0] if numbers else None
    if value is None:
        return False, f"输出中未取到数值，实际={_clip(text)!r}"
    if m == "range":
        lo, hi = _parse_range(spec.expected, spec.raw)
        return lo <= value <= hi, f"实际={_fmt_num(value)}"
    threshold = _parse_float(spec.expected, spec.raw)
    ops: dict[str, Callable[[float, float], bool]] = {
        "gt": lambda a, b: a > b,
        "ge": lambda a, b: a >= b,
        "lt": lambda a, b: a < b,
        "le": lambda a, b: a <= b,
    }
    return ops[m](value, threshold), f"实际={_fmt_num(value)}"


def _values_equal(actual: str, expected: str) -> bool:
    """相等判定：两边都能转数值就按数值比（1 == 1.0 == 01），否则按去空白的字符串比。"""
    a, b = actual.strip(), expected.strip()
    try:
        return float(a) == float(b)
    except ValueError:
        return a == b


def _fmt_num(value: float) -> str:
    return str(int(value)) if float(value).is_integer() else f"{value:g}"


def _clip(text: str, limit: int = 120) -> str:
    return text if len(text) <= limit else text[:limit] + "..."


def evaluate(
    spec: CmdAssertion,
    run: Callable[[tuple[str, ...]], CmdOutput],
    *,
    sleep: Callable[[float], None] | None = None,
    monotonic: Callable[[], float] | None = None,
    poll_interval: float = POLL_INTERVAL_SECONDS,
) -> AssertResult:
    """执行命令并判定，返回 AssertResult（confidence 固定 1.0）。

    Args:
        spec: 解析后的命令断言。
        run: 采集函数 ``run(adb_args) -> CmdOutput``（不因非零退出码 raise；
            设备掉线/超时等平台问题应由它自己抛异常，由上层归 platform_failure）。
        sleep / monotonic / poll_interval: 便于单测注入；缺省在**调用时**取
            time.sleep / time.monotonic —— 不写成默认参数值，否则默认值在导入期就绑定了
            原始函数，测试里 monkeypatch time.sleep 打不中、轮询会真的睡满窗口。

    Returns:
        AssertResult。explanation 里带命令、实际值、期望与轮询轮数，报告可直接读。
    """
    sleep = sleep or time.sleep
    monotonic = monotonic or time.monotonic
    deadline = monotonic() + max(0.0, spec.within)
    attempts = 0
    passed = False
    evidence = ""
    last_out: CmdOutput | None = None

    while True:
        attempts += 1
        last_out = run(spec.adb_args)
        passed, evidence = _match(spec, last_out)
        if passed or monotonic() >= deadline:
            break
        sleep(min(poll_interval, max(0.0, deadline - monotonic())))

    expect_desc = f"{spec.matcher} {spec.expected}".strip()
    poll_desc = f"，轮询 {attempts} 次/{_fmt_num(spec.within)}s" if attempts > 1 else ""
    exit_desc = "" if last_out is None or last_out.exit_code == 0 else \
        f"，退出码={last_out.exit_code}"
    explanation = (
        f"{'成立' if passed else '不成立'}：{spec.command_desc} | "
        f"期望 {expect_desc} | {evidence}{exit_desc}{poll_desc}"
    )
    if not passed and last_out is not None and last_out.stderr.strip():
        explanation = f"{explanation} | stderr={_clip(last_out.stderr.strip())}"

    logger.info("命令断言 %s | %s", "PASS" if passed else "FAIL", explanation)
    return AssertResult(
        passed=passed,
        assertion=spec.raw,
        explanation=explanation,
        confidence=DETERMINISTIC_CONFIDENCE,
    )


def looks_like_device_lost(stderr: str) -> bool:
    """stderr 是否是设备掉线类特征（调用方据此抛 DeviceConnectionError）。"""
    text = str(stderr or "").lower()
    return any(sign in text for sign in _DEVICE_LOST_SIGNS)


def clamp_cmd_timeout(step_timeout: int | float | None) -> int:
    """把 step.timeout 收敛成单条 adb 命令的超时（读一个值不该占用整步预算）。"""
    try:
        value = int(step_timeout or 0)
    except (TypeError, ValueError):
        value = 0
    return max(MIN_CMD_TIMEOUT, min(MAX_CMD_TIMEOUT, value or MAX_CMD_TIMEOUT))
