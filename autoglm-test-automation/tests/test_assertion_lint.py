"""assertion_lint 单测：拦过度具体的断言，同时不能误报好断言。

基准用例来自线上真实假失败：

    assertion: 成功进入系统设置主界面，显示网络、显示、电池等设置项列表
    → 判否 conf=0.9（功能其实正常，只因首屏滚动不到"电池"）

误报防线同样重要：lint 只警告不阻断，但如果好断言天天被警告，研发就会忽略它，
等于白做。所以「好断言零误报」和「坏断言被抓到」是同等强度的要求。
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from autoglm_test import assertion_lint as L  # noqa: E402


# 线上那条真实导致假失败的断言
ONLINE_BAD = "成功进入系统设置主界面，显示网络、显示、电池等设置项列表"


def _rules(text: str) -> set[str]:
    return {i.rule for i in L.lint_assertion(text)}


# ---------------- 基准回归：线上真实假失败必须被抓到 ----------------

def test_online_false_failure_assertion_is_flagged():
    """核心回归：这条断言导致过线上假失败，lint 必须抓到。"""
    rules = _rules(ONLINE_BAD)
    assert L.RULE_TOO_MANY_PARALLEL in rules
    assert L.RULE_OPEN_ENUMERATION in rules


def test_online_bad_issue_carries_actionable_suggestion():
    """报告要给出可执行的改写方向，否则研发不知道怎么改。"""
    issues = L.lint_assertion(ONLINE_BAD, case_id="SF-202607-000001-01", step_index=0)
    assert issues
    for issue in issues:
        assert issue.suggestion
        assert issue.text == ONLINE_BAD
    desc = issues[0].describe()
    assert "SF-202607-000001-01" in desc
    assert "step[1]" in desc          # 展示为 1-based，便于对照 YAML


def test_my_earlier_fix_is_also_flagged():
    """我先前在本会话里"改好"的版本其实仍过度具体 —— lint 也应抓到。

    `顶部显示"Settings"标题与搜索框，列表包含Wi-Fi、蓝牙等常见设置项`
    虽比原版好，但仍要求多项同时可见 + 开放列举 + 超长。
    """
    text = '成功进入系统设置主界面，顶部显示"Settings"标题与搜索框，列表包含Wi-Fi、蓝牙等常见设置项'
    rules = _rules(text)
    assert L.RULE_NEEDS_SCROLL in rules
    assert L.RULE_TOO_LONG in rules
    assert L.RULE_OPEN_ENUMERATION in rules


# ---------------- 规则 1：并列项过多 ----------------

@pytest.mark.parametrize("text,expect", [
    ("显示A", False),
    ("显示A、B", False),                      # 2 项 = 上限，放行
    ("显示A、B、C", True),                    # 3 项 → 拦
    ("显示A，B，C，D", True),
    ("显示A,B,C", True),                      # 英文逗号同样算
])
def test_parallel_items_threshold(text, expect):
    assert (L.RULE_TOO_MANY_PARALLEL in _rules(text)) is expect


def test_quoted_text_not_counted_as_parallel_items():
    """引号内是界面原文（单个锚点），不该被当成多个校验点。

    没有这条豁免，`点击"网络、蓝牙"入口` 会被误判成 2 个校验点。
    """
    assert L.RULE_TOO_MANY_PARALLEL not in _rules('页面显示"网络、蓝牙、更多"入口')


def test_semicolon_is_not_a_parallel_separator():
    """分号常分隔完整子句而非并列项，不计入并列计数（避免误报）。"""
    assert L.RULE_TOO_MANY_PARALLEL not in _rules("进入设置；标题为Settings")


# ---------------- 规则 2：开放列举 ----------------

@pytest.mark.parametrize("text,expect", [
    ("显示网络、显示、电池等设置项", True),
    ("显示网络、蓝牙等选项", True),
    ("显示网络等选项", False),                # 只枚举 1 项，属常见简写，放行
    ("显示网络与蓝牙", False),                 # 无「等」
])
def test_open_enumeration(text, expect):
    assert (L.RULE_OPEN_ENUMERATION in _rules(text)) is expect


# ---------------- 规则 3：需滚动 / 完整列表 ----------------

@pytest.mark.parametrize("word", [
    "列表包含", "列表中包含", "均可见", "全部显示", "完整显示", "依次显示", "所有设置项",
])
def test_scroll_hint_words_flagged(word):
    assert L.RULE_NEEDS_SCROLL in _rules(f"页面{word}目标元素")


def test_plain_display_not_flagged_as_scroll():
    assert L.RULE_NEEDS_SCROLL not in _rules("页面显示搜索框")


# ---------------- 规则 4：过长 ----------------

def test_长断言被拦():
    text = "这是一条非常冗长的断言" * 5      # 55 字
    assert L.RULE_TOO_LONG in _rules(text)


def test_40字边界不拦():
    text = "国" * L.MAX_ASSERTION_CHARS
    assert L.RULE_TOO_LONG not in _rules(text)
    assert L.RULE_TOO_LONG in _rules(text + "国")


# ---------------- 零误报：好断言不能被打扰 ----------------

@pytest.mark.parametrize("good", [
    "应用抽屉已打开，顶部显示搜索框",
    "计算器界面已打开，显示0-9数字按键",
    "当前处于桌面主屏",
    "通知栏展开",
    '页面顶部显示标题"图标风格"',
    "回到桌面主屏",
    "成功进入系统设置主界面",
    "屏幕旋转为横屏",
    '"XOS"菜单项显示选中态',
])
def test_good_assertions_have_no_issues(good):
    assert L.lint_assertion(good) == [], f"误报: {good}"


def test_empty_assertion_is_skipped():
    """没写断言的步骤（如纯操作 setup）不该产生噪音。"""
    assert L.lint_assertion("") == []
    assert L.lint_assertion(None) == []
    assert L.lint_assertion("   ") == []


# ---------------- 用例 / 套件级 ----------------

def _case(assertions, case_id="C1"):
    return {
        "id": case_id,
        "name": "n",
        "steps": [{"action": "act", "assertion": a} for a in assertions],
    }


def test_lint_case_reports_step_index():
    issues = L.lint_case(_case(["页面显示搜索框", ONLINE_BAD]))
    assert issues
    assert all(i.step_index == 1 for i in issues)      # 只有第 2 步有问题


def test_lint_case_checks_setup_and_teardown():
    case = {
        "id": "C1", "name": "n",
        "steps": [{"action": "a", "assertion": "页面显示搜索框"}],
        "setup": [{"action": "s", "assertion": ONLINE_BAD}],
        "teardown": [{"action": "t", "assertion": ONLINE_BAD}],
    }
    issues = L.lint_case(case)
    fields = {i.field for i in issues}
    assert "setup[].assertion" in fields
    assert "teardown[].assertion" in fields
    # Each phase now has its own stable, zero-based step location.
    assert all(i.step_index == 0 for i in issues)
    assert {i.phase for i in issues} == {"setup", "teardown"}


def test_lint_cases_counts_and_summary():
    report = L.lint_cases([_case([ONLINE_BAD], "C1"), _case(["页面显示搜索框"], "C2")])
    assert report.checked == 2
    assert not report.ok
    assert report.affected_cases == ["C1"]
    assert L.RULE_TOO_MANY_PARALLEL in report.counts_by_rule()
    assert "涉及 1 条用例" in report.summary()


def test_clean_suite_summary_says_pass():
    report = L.lint_cases([_case(["页面显示搜索框"])])
    assert report.ok
    assert "通过" in report.summary()


def test_lint_suite_dict_accepts_both_shapes():
    cases = [_case([ONLINE_BAD])]
    assert not L.lint_suite_dict({"cases": cases}).ok
    assert not L.lint_suite_dict(cases).ok          # 裸列表
    assert L.lint_suite_dict({}).ok
    assert L.lint_suite_dict(None).ok


def test_non_dict_entries_are_ignored():
    """YAML 里混入非法条目时不能崩（loader 会另行报错）。"""
    report = L.lint_cases(["not a dict", None, _case([ONLINE_BAD])])
    assert len(report.affected_cases) == 1


# ---------------- 文件级与容错 ----------------

def test_lint_yaml_file_end_to_end(tmp_path):
    p = tmp_path / "cases.yaml"
    p.write_text(
        yaml.dump({"suite": {"name": "s"}, "cases": [_case([ONLINE_BAD])]},
                  allow_unicode=True),
        encoding="utf-8",
    )
    report = L.lint_yaml_file(p)
    assert not report.ok
    assert report.checked == 1


def test_lint_yaml_file_tolerates_broken_file(tmp_path):
    """lint 是辅助能力，绝不能因自身出错而中断生成/校验主流程。"""
    p = tmp_path / "bad.yaml"
    p.write_text("{ not: [valid", encoding="utf-8")
    assert L.lint_yaml_file(p).ok          # 空报告，不抛异常


def test_lint_yaml_file_missing_path():
    assert L.lint_yaml_file(Path("/nope/nothing.yaml")).ok


def test_format_report_limits_output():
    many = [_case([ONLINE_BAD], f"C{i}") for i in range(30)]
    text = L.format_report(L.lint_cases(many), limit=5)
    assert "另有" in text and "未列出" in text


def test_format_report_says_advisory_only():
    """必须写明"不阻断"，否则研发会以为生成失败了。"""
    text = L.format_report(L.lint_cases([_case([ONLINE_BAD])]))
    assert "不阻断" in text


# ---------------- CLI ----------------

def test_cli_returns_1_on_findings(tmp_path, capsys):
    p = tmp_path / "cases.yaml"
    p.write_text(yaml.dump({"cases": [_case([ONLINE_BAD])]}, allow_unicode=True),
                 encoding="utf-8")
    assert L.main([str(p)]) == 1
    assert "可优化" in capsys.readouterr().out


def test_cli_returns_0_when_clean(tmp_path, capsys):
    p = tmp_path / "cases.yaml"
    p.write_text(yaml.dump({"cases": [_case(["页面显示搜索框"])]}, allow_unicode=True),
                 encoding="utf-8")
    assert L.main([str(p)]) == 0


def test_cli_scans_directory_recursively(tmp_path, capsys):
    (tmp_path / "m1").mkdir()
    (tmp_path / "m1" / "cases.yaml").write_text(
        yaml.dump({"cases": [_case([ONLINE_BAD])]}, allow_unicode=True), encoding="utf-8")
    (tmp_path / "m2").mkdir()
    (tmp_path / "m2" / "cases.yaml").write_text(
        yaml.dump({"cases": [_case(["页面显示搜索框"])]}, allow_unicode=True),
        encoding="utf-8")
    assert L.main([str(tmp_path)]) == 1
    out = capsys.readouterr().out
    assert "文件 2 份" in out


def test_cli_handles_missing_path(capsys):
    assert L.main(["/nope/nothing"]) == 0
    assert "跳过不存在的路径" in capsys.readouterr().out


# ---------------- 规则 5：断言里禁止用 uiautomator dump ----------------
#
# 背景：13 号用例（修改桌面字体颜色）第一版把「弹窗有 4 个选项」「某项被选中」
# 都写成 `uiautomator dump` + grep 计数。真机是跑过了，但那等于绕开视觉裁判 ——
# 控件树里有的节点未必真画在屏幕上（能假通过），计数式判据也与界面语义无对应关系。
# 定为硬规则后用 AI 自然语言断言重写，同样全绿且耗时相当。
# 这一组测试同时守住"该拦的拦住"和"不该连坐的别拦"（focus / settings 类要放过）。

DUMP_BAD_ASSERTIONS = [
    # 13 号第一版：数弹窗里的 4 个选项
    "@adb:shell uiautomator dump /sdcard/_tc.xml >/dev/null 2>&1; "
    "grep -oE 'text=\"(Auto|White|Black|Custom)\"' /sdcard/_tc.xml | wc -l => eq 4",
    # 13 号第一版：判某项 selected
    "@adb:shell uiautomator dump /sdcard/_tc.xml >/dev/null 2>&1; "
    "grep -oE 'text=\"White\"[^>]*selected=\"true\"' /sdcard/_tc.xml | wc -l => eq 1",
    # 09 号在用的写法：数桌面上非空 text 节点个数
    '@adb:shell uiautomator dump /sdcard/_lb.xml >/dev/null 2>&1; '
    'grep -o "text=\\"[^\\"]" /sdcard/_lb.xml | wc -l => gt 8 within 10',
    # 大小写与多空格变体也要抓到（别让人靠改写法绕过）
    "@adb:shell UiAutomator   DUMP /sdcard/a.xml; cat /sdcard/a.xml => contains Foo",
]


@pytest.mark.parametrize("bad", DUMP_BAD_ASSERTIONS)
def test_uiautomator_dump_assertion_is_flagged(bad):
    """控件树 dump 类断言必须被拦。"""
    assert L.RULE_UIAUTOMATOR_DUMP in _rules(bad), f"漏拦: {bad}"


@pytest.mark.parametrize("bad", DUMP_BAD_ASSERTIONS)
def test_uiautomator_dump_issue_tells_how_to_rewrite(bad):
    """报告要说清改写方向，否则研发只知道"不许用"、不知道换成什么。"""
    issues = [i for i in L.lint_assertion(bad) if i.rule == L.RULE_UIAUTOMATOR_DUMP]
    assert len(issues) == 1
    suggestion = issues[0].suggestion
    assert "自然语言" in suggestion
    assert "settings get" in suggestion or "mCurrentFocus" in suggestion


@pytest.mark.parametrize("ok", [
    # 系统状态类：不读控件树，应放过
    "@adb:shell settings get global xos_launcher_text_color => eq -1 within 10",
    "@adb:shell dumpsys window | grep mCurrentFocus => contains TrSettingActivity",
    "@adb:shell dumpsys window | grep mCurrentFocus => contains Color Picker",
    "@luma:0.05,0.385,0.95,0.418 => darker 20%",
    # 纯 AI 断言里出现"dump"字样也不该误伤（这里没有 uiautomator dump 组合）
    "页面中显示 Text Color 一行",
])
def test_non_dump_assertions_not_flagged(ok):
    """@adb:/@luma: 的正常用法与 AI 断言都不能被这条规则连坐。"""
    assert L.RULE_UIAUTOMATOR_DUMP not in _rules(ok), f"误报: {ok}"


def test_dump_assertion_short_circuits_other_rules():
    """命中 dump 规则时只报这一条：命令文本又长又带逗号，
    若继续跑 too_long / too_many_parallel 会刷出一堆对研发无用的噪声。"""
    issues = L.lint_assertion(DUMP_BAD_ASSERTIONS[0])
    assert {i.rule for i in issues} == {L.RULE_UIAUTOMATOR_DUMP}


def test_dump_assertion_is_counted_as_checked():
    """含 dump 的 @adb: 断言要计入"检查了 N 条" ——
    否则会出现"有 issue 却说检查了 0 条"的自相矛盾报告。"""
    report = L.lint_cases([_case([DUMP_BAD_ASSERTIONS[0]], "C1")])
    assert report.checked == 1
    assert not report.ok


def test_uses_uiautomator_dump_helper():
    """对外暴露的判定函数（生成端/校验端可直接复用）。"""
    assert L.uses_uiautomator_dump("@adb:shell uiautomator dump /sdcard/a.xml => exit0")
    assert L.uses_uiautomator_dump("uiautomator\tdump")
    assert not L.uses_uiautomator_dump("@adb:shell dumpsys window => contains X")
    assert not L.uses_uiautomator_dump("")
    assert not L.uses_uiautomator_dump(None)


# ---------------- 规则 6：断言里禁止用窗口焦点判页面归属 ----------------
#
# 背景：14 号用例（负一屏 + 全局搜索入口）第一版用
# `dumpsys window | grep mCurrentFocus => contains ZeroScreen` 判"是否划出负一屏"、
# 用 `contains globalsearch` 判"是否进了搜索设置页"。真机全绿，但那是把
# 「用户看到什么页面」换成「系统认为哪个窗口有焦点」——
#   · 焦点在前台不等于页面渲染正常：白屏 / 内容加载失败照样通过（假通过）；
#   · 判据绑死 Activity 类名与包名，换品牌或重构即失效。
# 定为硬规则后改成 AI 自然语言断言（「页面标题为 Search Settings」
# 「已退出设置应用，当前是桌面」），同样跑通。
# 这一组测试同时守住"该拦的拦住"和"不该连坐的别拦"（settings get / getprop 要放过）。

FOCUS_BAD_ASSERTIONS = [
    "@adb:shell dumpsys window | grep mCurrentFocus => contains ZeroScreen within 10",
    "@adb:shell dumpsys window | grep mCurrentFocus => contains globalsearch within 10",
    "@adb:shell dumpsys window | grep mCurrentFocus => not_contains TrSettingActivity",
    "@adb:shell dumpsys window | grep mCurrentFocus => contains Color Picker within 10",
    # 12 号用过的写法
    "@adb:shell dumpsys window | grep mCurrentFocus => contains IconStyleSettingActivityV2",
    # 同类的另两个键名，以及大小写变体（别让人靠换键名绕过）
    "@adb:shell dumpsys activity activities | grep mResumedActivity => contains Launcher",
    "@adb:shell dumpsys window | grep mFocusedApp => contains Launcher",
    "@adb:shell dumpsys window | grep MCURRENTFOCUS => contains Launcher",
]


@pytest.mark.parametrize("bad", FOCUS_BAD_ASSERTIONS)
def test_window_focus_assertion_is_flagged(bad):
    """窗口焦点类断言必须被拦。"""
    assert L.RULE_WINDOW_FOCUS in _rules(bad), f"漏拦: {bad}"


@pytest.mark.parametrize("bad", FOCUS_BAD_ASSERTIONS)
def test_window_focus_issue_tells_how_to_rewrite(bad):
    """报告要说清改写方向，并点明"焦点在前台≠页面渲染正常"这个真实危害。"""
    issues = [i for i in L.lint_assertion(bad) if i.rule == L.RULE_WINDOW_FOCUS]
    assert len(issues) == 1
    suggestion = issues[0].suggestion
    assert "自然语言" in suggestion
    assert "白屏" in suggestion


@pytest.mark.parametrize("ok", [
    # 系统状态类：不判页面归属，应放过
    "@adb:shell settings get global xos_launcher_text_color => eq -1 within 10",
    "@adb:shell settings get system tr_global_icon_coloring_mode => eq DEFAULT",
    "@adb:getprop ro.build.version.release => not_empty",
    "@luma:0.05,0.385,0.95,0.418 => darker 20%",
    # AI 断言：这才是本规则推荐的改写方向，绝不能误伤
    "页面标题为 Search Settings",
    "已退出设置应用，当前是桌面",
    "页面仍是常规桌面，可见成排的应用图标网格",
])
def test_non_focus_assertions_not_flagged(ok):
    assert L.RULE_WINDOW_FOCUS not in _rules(ok), f"误报: {ok}"


def test_focus_assertion_short_circuits_other_rules():
    """命中焦点规则时只报这一条，不叠加 too_long 等噪声。"""
    issues = L.lint_assertion(FOCUS_BAD_ASSERTIONS[0])
    assert {i.rule for i in issues} == {L.RULE_WINDOW_FOCUS}


def test_focus_assertion_is_counted_as_checked():
    """含焦点判据的 @adb: 断言要计入"检查了 N 条"。"""
    report = L.lint_cases([_case([FOCUS_BAD_ASSERTIONS[0]], "C1")])
    assert report.checked == 1
    assert not report.ok


def test_dump_rule_takes_precedence_over_focus_rule():
    """两条规则的判定互不干扰：dump 类断言只报 dump，不会被焦点规则连带。"""
    dump_only = DUMP_BAD_ASSERTIONS[0]
    assert {i.rule for i in L.lint_assertion(dump_only)} == {L.RULE_UIAUTOMATOR_DUMP}


def test_uses_window_focus_helper():
    """对外暴露的判定函数（生成端/校验端可直接复用）。"""
    assert L.uses_window_focus("dumpsys window | grep mCurrentFocus")
    assert L.uses_window_focus("grep mResumedActivity")
    assert L.uses_window_focus("grep mFocusedApp")
    assert not L.uses_window_focus("@adb:shell settings get global foo => eq 1")
    assert not L.uses_window_focus("页面标题为 Search Settings")
    assert not L.uses_window_focus("")
    assert not L.uses_window_focus(None)


def test_structured_loader_warnings_all_phases_and_branches():
    from autoglm_test.loader import TestCaseLoader
    loader = TestCaseLoader()
    raw = {"id": "C1", "name": "diagnostics"}
    for phase in ("precondition", "setup", "steps", "teardown"):
        raw[phase] = [{"action": "重启手机", "assertion": ONLINE_BAD}]
    raw["platform_branches"] = [{"label": "XOS", "match": {"brand_os": "XOS"},
                                 "steps": [{"action": "重启手机", "assertion": ONLINE_BAD}]}]
    case = loader._parse_case(raw)
    issues = loader.warning_issues(case)
    physical = [i for i in issues if i.rule == "physical_action"]
    assert len(physical) == 5
    assert {i.phase for i in physical} == {"precondition", "setup", "steps", "teardown"}
    assert physical[-1].branch_index == 0
    assert physical[-1].branch_label == "XOS"
    assert all(i.case_id == "C1" and i.step_index == 0 for i in physical)
    assert any(i.rule == L.RULE_OPEN_ENUMERATION for i in issues)
    assert loader.warnings(case) == [i.describe() for i in issues]
    assert all(isinstance(w, str) for w in loader.warnings(case))
    report = L.lint_cases([raw])
    assert report.checked == 5
    assert any(i.branch_label == "XOS" for i in report.issues)


@pytest.mark.parametrize("action", ["不要返回", "无需重启", "保持当前页，不要回桌面",
                                    "点击并排按钮", "滚动查找目标并点击", "观察页面，不要旋转"])
def test_action_warning_negative_examples(action):
    assert L.lint_step_action({"action": action}) == []


@pytest.mark.parametrize("action", ["重启手机", "不要返回，然后重启手机"])
def test_action_warning_positive_physical(action):
    assert "physical_action" in {i.rule for i in L.lint_step_action({"action": action})}


@pytest.mark.parametrize("assertion,bad", [("当前是桌面", False),
    ("已退出设置，当前为桌面", False), ("无需滚动后查找，当前是桌面", False),
    ("滚动后列表显示底部结果", True), ("成功进入设置主界面", True)])
def test_home_result_warning(assertion, bad):
    issues = L.lint_step_action({"action": "@adb:home", "assertion": assertion})
    assert bool(issues) is bad


def test_no_scroll_warning_for_negation():
    assert L.RULE_NEEDS_SCROLL not in {i.rule for i in L.lint_assertion("无需全部显示")}
