"""命令断言（@adb: 前缀）单测：解析、判定、轮询、归因。

重点守住三件事（都是踩过的坑）：
  1. 判定不成立 → StepStatus.FAILED（业务失败、可拦门禁），
     不是 ERROR（会被 failure_classifier 归成 platform_failure、门禁放行）；
  2. 非零退出码不算执行失败（`dumpsys | grep` 找不到就退出 1，是正常数据）；
  3. confidence 必须 ≥ 0.6，否则被归 assert_unresolved「未有效验证」。
"""
from __future__ import annotations

import pytest

from autoglm_test import cmd_assertion as ca
from autoglm_test.cmd_assertion import CmdAssertionSyntaxError, CmdOutput


# ---------------------------------------------------------------- 解析

def test_is_cmd_assertion_识别前缀():
    assert ca.is_cmd_assertion("@adb:shell settings get global bluetooth_on => eq 1")
    assert ca.is_cmd_assertion("  @adb:getprop x => eq 1  ")
    assert not ca.is_cmd_assertion("蓝牙开关已关闭")
    assert not ca.is_cmd_assertion(None)
    assert not ca.is_cmd_assertion("")


def test_parse_shell_命令整条不拆词():
    """管道必须整条交给设备侧 sh，拆词会让 adb 把 | 当自己的参数。"""
    spec = ca.parse("@adb:shell dumpsys window | grep mCurrentFocus => regex Launcher")
    assert spec.adb_args == ("shell", "dumpsys window | grep mCurrentFocus")
    assert spec.matcher == "regex"
    assert spec.expected == "Launcher"


def test_parse_getprop_是shell的语法糖():
    spec = ca.parse("@adb:getprop sys.boot_completed => eq 1")
    assert spec.adb_args == ("shell", "getprop sys.boot_completed")


def test_parse_within_覆盖轮询窗口():
    spec = ca.parse("@adb:shell settings get global bluetooth_on => eq 1 within 12.5")
    assert spec.within == 12.5
    assert spec.expected == "1"


def test_parse_缺省within为默认值():
    spec = ca.parse("@adb:shell x => eq 1")
    assert spec.within == ca.DEFAULT_WITHIN_SECONDS


def test_parse_范围与数值matcher():
    spec = ca.parse("@adb:shell dumpsys battery => range 20..100")
    assert (spec.matcher, spec.expected) == ("range", "20..100")
    assert ca.parse("@adb:shell x => ge 34").matcher == "ge"


def test_parse_无参matcher():
    spec = ca.parse("@adb:shell pm list packages com.foo => not_empty")
    assert spec.matcher == "not_empty"
    assert spec.expected == ""


@pytest.mark.parametrize(
    "text, keyword",
    [
        ("蓝牙已关闭", "@adb:"),                                  # 不是命令断言
        ("@adb:shell settings get global bluetooth_on", "=>"),    # 缺期望段
        ("@adb: => eq 1", "命令段不能为空"),
        ("@adb:push a b => eq 1", "不支持的命令类型"),
        ("@adb:shell => eq 1", "缺少参数"),
        ("@adb:shell x => ", "期望段不能为空"),
        ("@adb:shell x => equals 1", "未支持的 matcher"),
        ("@adb:shell x => eq", "缺少期望值"),
        ("@adb:shell x => not_empty 1", "不接期望值"),
        ("@adb:shell x => range 20-100", "lo..hi"),
        ("@adb:shell x => range 100..20", "下界大于上界"),
        ("@adb:shell x => ge abc", "应为数值"),
        ("@adb:shell x => regex [unclosed", "正则不合法"),
        ("@adb:shell x => eq 1 within abc", "不是数字"),
        ("@adb:shell x => eq 1 within -1", "不能为负"),
        ("@adb:shell x => eq 1 within", "缺少秒数"),
        ("@adb:shell a => eq 1 => eq 2", "多个"),
    ],
)
def test_parse_非法写法一律报错(text, keyword):
    with pytest.raises(CmdAssertionSyntaxError) as exc:
        ca.parse(text)
    assert keyword in str(exc.value)


def test_check_syntax_返回描述而不抛():
    assert ca.check_syntax("@adb:shell x => eq 1") is None
    assert "未支持的 matcher" in ca.check_syntax("@adb:shell x => equals 1")


# ---------------------------------------------------------------- 数值提取

@pytest.mark.parametrize(
    "text, expected",
    [
        ("85", 85.0),
        ("  85  ", 85.0),
        ("level: 85", 85.0),
        ("-3", -3.0),
        ("1.5", 1.5),
        ("", None),
        ("null", None),
        # 多个数字 → None（不猜第一个）。真机实测 dumpsys battery 首个数字是
        # Max charging current: 900000 而不是电量，猜第一个会静默比错对象。
        ("  level: 85\n  scale: 100", None),
        ("Max charging current: 900000\n  level: 95", None),
    ],
)
def test_extract_number_只认唯一数值(text, expected):
    assert ca.extract_number(text) == expected


@pytest.mark.parametrize(
    "text, expected",
    [
        ("85", [85.0]),
        ("  level: 85\n  scale: 100", [85.0, 100.0]),
        ("", []),
        ("null", []),
    ],
)
def test_extract_numbers(text, expected):
    assert ca.extract_numbers(text) == expected


# ---------------------------------------------------------------- 判定

def _evaluate(text: str, outputs, *, poll_interval=0.5):
    """用假 adb 采集器跑一次判定；outputs 为 CmdOutput 序列（模拟轮询多次读到的值）。"""
    seq = list(outputs)
    calls: list[tuple[str, ...]] = []

    def run(args):
        calls.append(args)
        return seq[min(len(calls) - 1, len(seq) - 1)]

    clock = {"t": 0.0}

    def monotonic():
        return clock["t"]

    def sleep(seconds):
        clock["t"] += max(seconds, 0.01)   # 保证时钟推进，不然轮询会死循环

    spec = ca.parse(text)
    result = ca.evaluate(
        spec, run, sleep=sleep, monotonic=monotonic, poll_interval=poll_interval
    )
    return result, calls


def test_eq_成立():
    result, calls = _evaluate("@adb:shell settings get global bluetooth_on => eq 1",
                             [CmdOutput(0, "1\n")])
    assert result.passed
    assert result.confidence == 1.0
    assert len(calls) == 1                       # 一次就成立，不多读
    assert "期望 eq 1" in result.explanation


def test_eq_不成立时把实际值写进explanation():
    """报告里必须看得到读到的到底是什么，这是原来 returncode=1 写法最缺的东西。"""
    result, _ = _evaluate("@adb:shell settings get global bluetooth_on => eq 0 within 0",
                          [CmdOutput(0, "2\n")])
    assert not result.passed
    assert "实际='2'" in result.explanation


def test_eq_数值等价():
    """1 == 1.0 == 01：settings/getprop 的返回格式不该让用例失败。"""
    for actual in ("1", "1.0", "01", " 1 "):
        result, _ = _evaluate("@adb:shell x => eq 1", [CmdOutput(0, actual)])
        assert result.passed, actual


def test_eq_字符串比较():
    result, _ = _evaluate("@adb:getprop ro.product.brand => eq TECNO",
                          [CmdOutput(0, "TECNO\n")])
    assert result.passed


def test_ne():
    ok, _ = _evaluate("@adb:shell x => ne 0", [CmdOutput(0, "1")])
    assert ok.passed
    bad, _ = _evaluate("@adb:shell x => ne 0 within 0", [CmdOutput(0, "0")])
    assert not bad.passed


def test_contains_与not_contains():
    ok, _ = _evaluate("@adb:shell dumpsys bluetooth_manager => contains STATE_ON",
                      [CmdOutput(0, "  state: STATE_ON\n")])
    assert ok.passed
    bad, _ = _evaluate("@adb:shell dumpsys bluetooth_manager => not_contains STATE_ON within 0",
                       [CmdOutput(0, "  state: STATE_ON\n")])
    assert not bad.passed


def test_regex_多行时_行首锚点可用():
    """dumpsys 输出是多行，^ 应能匹配行首（用 re.MULTILINE）。"""
    out = CmdOutput(0, "header\n  mCurrentFocus=Window{u0 Launcher}\n")
    ok, _ = _evaluate("@adb:shell dumpsys window => regex ^\\s+mCurrentFocus=.*Launcher", [out])
    assert ok.passed


def test_range_含端点():
    for value in ("20", "50", "100"):
        result, _ = _evaluate("@adb:shell dumpsys battery => range 20..100",
                              [CmdOutput(0, f"level: {value}")])
        assert result.passed, value
    for value in ("19", "101"):
        result, _ = _evaluate("@adb:shell dumpsys battery => range 20..100 within 0",
                              [CmdOutput(0, f"level: {value}")])
        assert not result.passed, value


def test_range_从带标签的单值输出取数并回显():
    result, _ = _evaluate("@adb:shell cmd battery get level => range 20..100 within 0",
                          [CmdOutput(0, "  level: 7\n")])
    assert not result.passed
    assert "实际=7" in result.explanation


def test_range_多个数字时抛错而不是猜第一个():
    """真机实测：dumpsys battery 首个数字是 Max charging current: 900000，不是电量。

    猜第一个 → range 1..100 拿 900000 去比，判定看着执行了其实比错了对象。
    这种静默比错比报错危险得多，所以抛错（步骤 ERROR）并给出收窄命令的建议。
    """
    real_output = (
        "Current Battery Service state:\n"
        "  AC powered: false\n"
        "  Max charging current: 900000\n"
        "  level: 95\n"
    )
    with pytest.raises(ca.AmbiguousNumberError) as exc:
        _evaluate("@adb:shell dumpsys battery => range 1..100 within 0",
                  [CmdOutput(0, real_output)])
    msg = str(exc.value)
    assert "无法确定该用哪个" in msg
    assert "cmd battery get level" in msg       # 必须给出可直接照做的修复
    assert "900000" in msg


def test_range_取不到数值判不成立且回显原文():
    result, _ = _evaluate("@adb:shell dumpsys battery => range 20..100 within 0",
                          [CmdOutput(0, "null")])
    assert not result.passed
    assert "未取到数值" in result.explanation


@pytest.mark.parametrize(
    "matcher, actual, passed",
    [("gt 30", "34", True), ("gt 30", "30", False),
     ("ge 30", "30", True), ("ge 30", "29", False),
     ("lt 30", "29", True), ("lt 30", "30", False),
     ("le 30", "30", True), ("le 30", "31", False)],
)
def test_数值比较matcher(matcher, actual, passed):
    result, _ = _evaluate(f"@adb:getprop ro.build.version.sdk => {matcher} within 0",
                          [CmdOutput(0, actual)])
    assert result.passed is passed


def test_empty_与not_empty():
    ok, _ = _evaluate("@adb:shell pm list packages com.absent => empty",
                      [CmdOutput(1, "")])
    assert ok.passed
    bad, _ = _evaluate("@adb:shell pm list packages com.absent => not_empty within 0",
                       [CmdOutput(1, "")])
    assert not bad.passed


def test_exit0_只看退出码():
    ok, _ = _evaluate("@adb:shell ls /sdcard => exit0", [CmdOutput(0, "")])
    assert ok.passed
    bad, _ = _evaluate("@adb:shell ls /nope => exit0 within 0", [CmdOutput(1, "", "No such file")])
    assert not bad.passed
    assert "stderr=" in bad.explanation


def test_非零退出码不影响其它matcher判定():
    """`dumpsys x | grep y` 找不到时退出 1 —— 这是数据不是执行失败，不能让它污染判定。"""
    result, _ = _evaluate("@adb:shell dumpsys x | grep y => empty", [CmdOutput(1, "")])
    assert result.passed
    assert "退出码=1" in result.explanation


# ---------------------------------------------------------------- 轮询

def test_轮询到成立即返回():
    """Android 的 settings 常在命令返回后才落值；前两次读到旧值，第三次读到新值。"""
    result, calls = _evaluate(
        "@adb:shell settings get global bluetooth_on => eq 1 within 5",
        [CmdOutput(0, "0"), CmdOutput(0, "0"), CmdOutput(0, "1")],
    )
    assert result.passed
    assert len(calls) == 3
    assert "轮询 3 次" in result.explanation


def test_within0只读一次():
    result, calls = _evaluate("@adb:shell x => eq 1 within 0", [CmdOutput(0, "0")])
    assert not result.passed
    assert len(calls) == 1
    assert "轮询" not in result.explanation


def test_轮询到窗口用尽仍不成立():
    result, calls = _evaluate("@adb:shell x => eq 1 within 2", [CmdOutput(0, "0")])
    assert not result.passed
    assert len(calls) > 1


# ---------------------------------------------------------------- 辅助

def test_looks_like_device_lost():
    assert ca.looks_like_device_lost("error: device offline")
    assert ca.looks_like_device_lost("adb: no devices/emulators found")
    assert not ca.looks_like_device_lost("No such file or directory")
    assert not ca.looks_like_device_lost("")


def test_clamp_cmd_timeout():
    """读一个值不该占用整步预算，也不该短到读不完。"""
    assert ca.clamp_cmd_timeout(180) == ca.MAX_CMD_TIMEOUT
    assert ca.clamp_cmd_timeout(1) == ca.MIN_CMD_TIMEOUT
    assert ca.clamp_cmd_timeout(0) == ca.MAX_CMD_TIMEOUT
    assert ca.clamp_cmd_timeout(None) == ca.MAX_CMD_TIMEOUT
    assert ca.clamp_cmd_timeout(20) == 20
