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
    # setup/teardown 不带 step 序号
    assert all(i.step_index == -1 for i in issues if i.field != "steps[].assertion")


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
