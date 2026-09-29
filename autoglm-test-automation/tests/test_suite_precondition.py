"""套件级适用性门 `suite.precondition` 的行为测试。

**为什么单独建一个文件**：这组测试要同时覆盖 loader（解析）、runner（执行顺序与
skip_reason）、以及与插件侧归因约定的对接（前缀有无），跨了三层；塞进
test_runner.py 的 TestSuiteSetupFailure 会让那个类的职责变模糊。

要守住的核心不变量（2026-09-28 实测教训，见 models.TestSuite.precondition）：
    suite.precondition 失败 → 全部 SKIPPED，skip_reason **不带** `DEVICE_NOT_READY:`
    suite.setup        失败 → 全部 SKIPPED，skip_reason **带**   `DEVICE_NOT_READY:`
前者是"这套用例不适用于当前设备"（正常跳过），后者是"设备/环境有问题"（platform_failure、
计入未有效验证）。插件侧 failure_classifier 按前缀区分，所以**前缀就是契约**。
"""
from __future__ import annotations

from unittest.mock import patch

from autoglm_test.loader import TestCaseLoader
from autoglm_test.models import CaseStatus, TestCase, TestStep, TestSuite
from autoglm_test.runner import (
    _SKIP_REASON_DEVICE_NOT_READY_PREFIX,
    _SKIP_REASON_SUITE_PRECONDITION_PREFIX,
    RunnerConfig,
    TestRunner,
)

def _case(case_id: str = "TC001") -> TestCase:
    return TestCase(id=case_id, name=case_id, steps=[TestStep(action="点击某处")])


def _runner(adb_ok: bool) -> TestRunner:
    """构造 runner；`adb_ok` 决定 @adb: 直通步骤成功还是抛错。"""
    runner = TestRunner(
        config=RunnerConfig(output_dir="test_results", case_home_reset=False),
        agent=None,
        assertion_checker=None,
        screenshot_manager=None,
    )
    if adb_ok:
        runner._run_adb_shortcut = lambda action, timeout: 0          # type: ignore[assignment]
    else:
        def _boom(action, timeout):
            raise RuntimeError(f"@adb 指令失败 ({action}): returncode=1")
        runner._run_adb_shortcut = _boom                              # type: ignore[assignment]
    runner._finalize_diagnostics = lambda *a, **k: None               # type: ignore[assignment]
    return runner


def _run(suite: TestSuite, adb_ok: bool):
    runner = _runner(adb_ok)
    with patch("autoglm_test.runner.TestCaseLoader") as MockLoader:
        MockLoader.return_value.load_suite.return_value = suite
        MockLoader.return_value.validate_suite.return_value = []
        MockLoader.return_value.duplicate_ids.return_value = {}
        return runner.run_suite("fake.yaml")


# ---------------------------------------------------------------------------
# loader：解析
# ---------------------------------------------------------------------------

def test_loader_parses_suite_precondition(tmp_path):
    """suite.precondition 能被解析成 TestStep 列表。"""
    p = tmp_path / "s.yaml"
    p.write_text(
        "suite:\n"
        "  name: S\n"
        "  precondition:\n"
        "  - action: '@adb:shell am get-config'\n"
        "    timeout: 15\n"
        "  setup:\n"
        "  - action: '@adb:home'\n"
        "cases:\n"
        "- id: SF-202508-000001-01\n"
        "  name: C\n"
        "  module: m\n"
        "  steps:\n"
        "  - action: 点击\n",
        encoding="utf-8",
    )
    suite = TestCaseLoader().load_suite(str(p))
    assert [s.action for s in suite.precondition] == ["@adb:shell am get-config"]
    assert suite.precondition[0].timeout == 15
    assert [s.action for s in suite.setup] == ["@adb:home"]


def test_loader_defaults_precondition_to_empty(tmp_path):
    """不写 precondition 时为空列表 —— 旧 YAML 行为不变。"""
    p = tmp_path / "s.yaml"
    p.write_text(
        "suite:\n  name: S\ncases:\n- id: SF-202508-000001-01\n  name: C\n"
        "  module: m\n  steps:\n  - action: 点击\n",
        encoding="utf-8",
    )
    assert TestCaseLoader().load_suite(str(p)).precondition == []


# ---------------------------------------------------------------------------
# runner：失败语义与 skip_reason 前缀（对插件侧的契约）
# ---------------------------------------------------------------------------

def test_precondition_fail_skips_all_without_device_not_ready_prefix():
    """前置门不成立 → 全部 SKIPPED，且 skip_reason 不带 DEVICE_NOT_READY 前缀。"""
    suite = TestSuite(
        name="S",
        cases=[_case("TC001"), _case("TC002")],
        precondition=[TestStep(action="@adb:shell am get-config", screenshot_after=False)],
    )
    result = _run(suite, adb_ok=False)

    assert result.total == 2
    assert result.skipped == 2
    for cr in result.case_results:
        assert cr.status == CaseStatus.SKIPPED
        assert cr.step_results == []
        assert cr.skip_reason.startswith(_SKIP_REASON_SUITE_PRECONDITION_PREFIX)
        # 契约：不能带这个前缀，否则插件侧会归成 platform_failure（未有效验证）
        assert not cr.skip_reason.startswith(_SKIP_REASON_DEVICE_NOT_READY_PREFIX)


def test_setup_fail_keeps_device_not_ready_prefix():
    """setup 失败仍带 DEVICE_NOT_READY 前缀 —— 与 precondition 区分开。"""
    suite = TestSuite(
        name="S",
        cases=[_case("TC001")],
        setup=[TestStep(action="@adb:home", screenshot_after=False)],
    )
    result = _run(suite, adb_ok=False)

    assert result.skipped == 1
    assert result.case_results[0].skip_reason.startswith(
        _SKIP_REASON_DEVICE_NOT_READY_PREFIX
    )


def test_precondition_skip_reason_carries_index_and_action():
    """skip_reason 要能直接看出是第几条、哪个动作不成立（不用翻日志）。"""
    suite = TestSuite(
        name="S",
        cases=[_case()],
        precondition=[
            TestStep(action="@adb:shell true", screenshot_after=False),
            TestStep(action="@adb:shell am get-config", screenshot_after=False),
        ],
    )
    result = _run(suite, adb_ok=False)
    reason = result.case_results[0].skip_reason
    # 第 1 条就会失败（adb 全挂），所以是 1/2
    assert "（第 1/2 条）" in reason
    assert "@adb:shell true" in reason


# ---------------------------------------------------------------------------
# runner：执行顺序 —— precondition 不成立时不得产生任何 UI 副作用
# ---------------------------------------------------------------------------

def test_precondition_runs_before_setup_and_skips_it():
    """前置门不成立时，setup 一步都不能执行（否则会留下 UI 副作用）。"""
    executed: list[str] = []
    suite = TestSuite(
        name="S",
        cases=[_case()],
        precondition=[TestStep(action="@adb:shell am get-config", screenshot_after=False)],
        setup=[TestStep(action="@adb:home", screenshot_after=False)],
        teardown=[TestStep(action="@adb:home", screenshot_after=False)],
    )
    runner = _runner(adb_ok=True)

    def _record(action, timeout):
        executed.append(action)
        if "get-config" in action:
            raise RuntimeError("语言不匹配")
        return 0

    runner._run_adb_shortcut = _record                                # type: ignore[assignment]
    with patch("autoglm_test.runner.TestCaseLoader") as MockLoader:
        MockLoader.return_value.load_suite.return_value = suite
        MockLoader.return_value.validate_suite.return_value = []
        MockLoader.return_value.duplicate_ids.return_value = {}
        runner.run_suite("fake.yaml")

    # precondition 执行了、setup 没有；teardown 仍按既有约定执行（只回桌面，安全）
    assert executed[0] == "@adb:shell am get-config"
    assert "@adb:home" not in executed[:1]
    assert executed.count("@adb:shell am get-config") == 1


def test_precondition_pass_then_setup_and_cases_run():
    """前置门成立 → setup 与用例照常执行。"""
    suite = TestSuite(
        name="S",
        cases=[_case()],
        precondition=[TestStep(action="@adb:shell am get-config", screenshot_after=False)],
        setup=[TestStep(action="@adb:home", screenshot_after=False)],
    )
    suite.cases[0].steps = [TestStep(action="@adb:home", screenshot_after=False)]
    result = _run(suite, adb_ok=True)

    assert result.skipped == 0
    assert result.passed == 1


def test_no_precondition_behaves_as_before():
    """不配 precondition 时行为与既有完全一致（不引入新的跳过路径）。"""
    suite = TestSuite(name="S", cases=[_case()])
    suite.cases[0].steps = [TestStep(action="@adb:home", screenshot_after=False)]
    result = _run(suite, adb_ok=True)

    assert result.passed == 1
    assert result.skipped == 0
