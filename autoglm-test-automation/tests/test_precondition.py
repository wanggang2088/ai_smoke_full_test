"""用例级前置门 precondition 的语义测试。

**为什么单独成文件**：precondition 与 setup 的差别只有一处 —— 失败判 SKIPPED
而不是 ERROR。这一处差别是整个特性存在的理由，也最容易在后续重构中被"顺手统一"
掉，所以集中在一个文件里守住，别人改 runner 时能一眼看到边界在哪。

背景（真实场景）：TRAN_CODE/vendor/transsion/patch_conflict 的 cases1.yaml 有
11 条 OP 市场专属用例，靠 suite.setup 里一条
    @adb:shell m=$(getprop ro.tran.sw.market); [ "$m" = "op" ]
表达"非 OP 市场整套跳过"。多份用例文件合并成一份后 suite 只能留一个，
这个判断必须下沉到用例级；若下沉成 case.setup，失败会判 ERROR →
上层归成 platform_failure → status=manual，等于每轮冒烟多 11 条待人工复核。
"""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

from autoglm_test.models import (
    CaseStatus,
    RunnerConfig,
    StepStatus,
    TestCase,
    TestStep,
)
from autoglm_test.runner import AgentResult, TestRunner


def _make_runner(agent=None) -> TestRunner:
    return TestRunner(
        config=RunnerConfig(output_dir="test_results", max_retries=0),
        agent=agent or _make_agent(),
    )


def _make_agent(side_effect=None) -> MagicMock:
    agent = MagicMock()
    if side_effect:
        agent.run.side_effect = side_effect
    else:
        agent.run.return_value = AgentResult(steps=1)
    return agent


def _case(precondition=None, setup=None, steps=None, case_id="TC-PRE-001") -> TestCase:
    return TestCase(
        id=case_id,
        name="前置门用例",
        steps=steps or [TestStep(action="主步骤", screenshot_after=False)],
        setup=setup or [],
        teardown=[],
        precondition=precondition or [],
    )


def _no_home_reset(runner: TestRunner) -> None:
    """关掉用例前归位：它会真的调 adb，单测里不需要。"""
    runner.config = SimpleNamespace(
        **{**vars(runner.config), "case_home_reset": False}
    )


# ---------------------------------------------------------------------------
# 缺省行为：没写 precondition 时与既有完全一致
# ---------------------------------------------------------------------------

def test_no_precondition_behaves_as_before():
    runner = _make_runner()
    _no_home_reset(runner)
    result = runner.run_case(_case())
    assert result.status == CaseStatus.PASSED
    assert result.skip_reason == ""


# ---------------------------------------------------------------------------
# 核心语义：前置门不成立 → SKIPPED（不是 ERROR / FAILED）
# ---------------------------------------------------------------------------

def test_failed_precondition_skips_case_not_error():
    """这是整个特性的核心断言：判 SKIPPED，不能是 ERROR。

    ERROR 会被插件的 failure_classifier 一律归成 platform_failure，
    再被覆写成 status=manual（待人工复核）——"这个市场本来就不该跑"
    变成"平台有问题"，每轮都产生噪音。
    """
    calls = []

    def track(action):
        calls.append(action.split("\n", 1)[0])
        if action.split("\n", 1)[0].startswith("@gate"):
            raise RuntimeError("@adb 指令失败: returncode=1")
        return AgentResult(steps=1)

    runner = _make_runner(_make_agent(side_effect=track))
    _no_home_reset(runner)
    case = _case(
        precondition=[TestStep(action="@gate 市场判断", screenshot_after=False)],
        setup=[TestStep(action="setup 动作", screenshot_after=False)],
    )

    result = runner.run_case(case)

    assert result.status == CaseStatus.SKIPPED
    assert result.status != CaseStatus.ERROR
    # 前置门不成立 → setup 与主步骤都不执行（准备动作没必要做）
    assert calls == ["@gate 市场判断"]


def test_skip_reason_is_readable_and_carries_detail():
    """成批 skipped 时研发要能看出原因，否则分不清"条件不成立"和"框架没跑起来"。"""
    def boom(action):
        raise RuntimeError("@adb 指令失败: returncode=1 stdout:  stderr: ")

    runner = _make_runner(_make_agent(side_effect=boom))
    _no_home_reset(runner)
    action = '@adb:shell m=$(getprop ro.tran.sw.market); [ "$m" = "op" ]'
    result = runner.run_case(_case(precondition=[TestStep(action=action, screenshot_after=False)]))

    assert result.status == CaseStatus.SKIPPED
    assert "前置条件不满足" in result.skip_reason
    assert "第 1/1 条" in result.skip_reason
    assert "ro.tran.sw.market" in result.skip_reason          # 是哪个条件
    assert "returncode=1" in result.skip_reason               # 底层原因


def test_precondition_step_results_are_kept_for_the_report():
    """判断依据要留在报告里，否则只看到一个 skipped 数字。"""
    def boom(action):
        raise RuntimeError("boom")

    runner = _make_runner(_make_agent(side_effect=boom))
    _no_home_reset(runner)
    result = runner.run_case(
        _case(precondition=[TestStep(action="门1", screenshot_after=False)])
    )
    assert len(result.step_results) == 1
    assert result.step_results[0].step.action == "门1"
    assert result.step_results[0].status == StepStatus.ERROR


def test_multiple_gates_stop_at_first_failure():
    """多条前置门：第一条不成立就停，后面的不再执行，编号要对得上。"""
    calls = []

    def track(action):
        calls.append(action.split("\n", 1)[0])
        if action.split("\n", 1)[0] == "门2":
            raise RuntimeError("nope")
        return AgentResult(steps=1)

    runner = _make_runner(_make_agent(side_effect=track))
    _no_home_reset(runner)
    result = runner.run_case(
        _case(
            precondition=[
                TestStep(action="门1", screenshot_after=False),
                TestStep(action="门2", screenshot_after=False),
                TestStep(action="门3", screenshot_after=False),
            ]
        )
    )

    assert result.status == CaseStatus.SKIPPED
    assert calls == ["门1", "门2"]                 # 门3 没执行
    assert "第 2/3 条" in result.skip_reason


# ---------------------------------------------------------------------------
# 通过路径：门成立后照常走 setup → steps
# ---------------------------------------------------------------------------

def test_passed_precondition_continues_to_setup_and_steps():
    calls = []

    def track(action):
        calls.append(action.split("\n", 1)[0])
        return AgentResult(steps=1)

    runner = _make_runner(_make_agent(side_effect=track))
    _no_home_reset(runner)
    case = _case(
        precondition=[TestStep(action="门", screenshot_after=False)],
        setup=[TestStep(action="setup", screenshot_after=False)],
        steps=[TestStep(action="主步骤", screenshot_after=False)],
    )

    result = runner.run_case(case)

    assert result.status == CaseStatus.PASSED
    assert calls == ["门", "setup", "主步骤"]      # 顺序：门 → setup → steps
    assert result.skip_reason == ""


def test_setup_failure_after_passed_gate_still_errors():
    """门过了但 setup 失败 → 仍然是 ERROR（setup 的语义没被改动）。"""
    def track(action):
        if action.startswith("setup"):
            raise RuntimeError("setup 挂了")
        return AgentResult(steps=1)

    runner = _make_runner(_make_agent(side_effect=track))
    _no_home_reset(runner)
    case = _case(
        precondition=[TestStep(action="门", screenshot_after=False)],
        setup=[TestStep(action="setup", screenshot_after=False)],
    )

    result = runner.run_case(case)

    assert result.status == CaseStatus.ERROR
    # 报告里要能看到"门是过了的"，否则看不出前置判断有没有执行
    assert [sr.step.action for sr in result.step_results] == ["门", "setup"]
