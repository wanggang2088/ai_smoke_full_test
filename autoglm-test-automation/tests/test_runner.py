"""TestRunner 单元测试（PhoneAgent / AssertionChecker 已 mock）"""

from __future__ import annotations

import time
from types import SimpleNamespace
from unittest.mock import MagicMock, call, patch

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from autoglm_test.assertion import AssertionChecker
from autoglm_test.device_readiness import (
    DEVICE_BLACK_SCREEN,
    DEVICE_LOCKED,
    DEVICE_NOT_HOME,
    DEVICE_OOBE,
    DEVICE_READY,
    DeviceReadinessResult,
)
from autoglm_test.exceptions import (
    AssertionCheckError,
    DeviceConnectionError,
    StepTimeoutError,
)
from autoglm_test.models import (
    AssertResult,
    CaseResult,
    CaseStatus,
    PlatformBranch,
    RunnerConfig,
    StepResult,
    StepStatus,
    SuiteResult,
    TestCase,
    TestStep,
    TestSuite,
)
from autoglm_test.runner import AgentResult, DeviceFingerprint, TestRunner, select_branch
from autoglm_test.screenshot import ScreenshotManager
from autoglm_test.spd_feature import (
    SPD_QUERY_ERROR_PREFIX,
    SPD_UNSUPPORTED_PREFIX,
    SpdGateResult,
    SpdGateStatus,
)


# ---------------------------------------------------------------------------
# 全文件兜底：不让测试真去碰 adb，也不真 sleep
# ---------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def _no_real_device_io(request, monkeypatch):
    """挡掉三处会碰真实设备的默认行为，本文件全部测试自动生效。

    **背景（实测）**：`py -m pytest tests/` 跑到 80% 左右就长时间不动，看着像死锁。
    用 faulthandler 取栈发现进程其实一直在推进 —— 是在反复等真实 IO。逐层定位到
    卡点是 `TestRunSuiteSuccessful::test_all_cases_passed` 这类调 `run_suite`
    的测试，根因有三个，都是「不传就用真实实现」的默认值：

      1. **ScreenRecordManager**（`runner.py` 构造函数里
         `screen_record_manager or ScreenRecordManager(...)`）——
         不传就造真的。`run_case` 会调它的 `start()`/`stop()`，那会起
         `adb shell screenrecord` 子进程，`stop()` 里还有 `communicate(timeout=5)`
         + `kill()` + `time.sleep(1)`。一条套件多条用例，开销按用例数翻倍。
         **这一条不是本次改动引入的，是既有缺陷**，只是被下面第 2 条放大了。
      2. **用例前归位** `_reset_to_home`（回桌面 + 唤醒解锁 + 清引导弹窗）——
         真调 adb 与 `uiautomator dump`，并带共计 1.5~2.5s 的 sleep。
      3. **`time.sleep`** —— 本文件多数测试没有 mock 它。

    **为什么用 autouse fixture 而不是逐个改工厂**：本文件有 30+ 处直接
    `TestRunner(...)` 构造点，只有 3 处走 `_make_runner`/`_make_suite_runner`/
    `_make_replay_runner` 工厂。逐个补必然漏，且以后新增测试还会再踩。

    **为什么不打桩 `_adb_run`**：试过，类级打桩会盖掉那些自己 mock
    `subprocess.run` 来验证 adb 行为的测试（如 test_adb_run_passes_utf8_encoding），
    造成大面积 FAIL。这里只挡「默认会碰设备」的入口，不动 adb 本身的实现。

    要验证这些行为的测试自己注入即可（实例属性优先于类属性）：
    TestResetToHome 直接调 `runner._reset_to_home()` 并覆盖 `runner._adb_run`，
    不受本 fixture 影响。

    少数测试**需要**这些真实行为，用 marker 按需退出（marker 在 conftest 注册）：
        @pytest.mark.real_sleep       —— 靠真实 sleep 触发超时的测试
        @pytest.mark.real_home_reset  —— 就是要验归位被调用的测试
    """
    import autoglm_test.runner as runner_module

    # 1) 录屏管理器：换成 Mock，避免起 adb screenrecord 子进程。
    #    没有测试需要真实录屏（要验的话自己注入 screen_record_manager），故无条件替换。
    monkeypatch.setattr(
        runner_module, "ScreenRecordManager",
        lambda *a, **kw: MagicMock(), raising=False,
    )

    # 2) 用例前归位：把 _reset_to_home 换成 no-op。
    #
    #    **为什么不是改 RunnerConfig 的默认值**：RunnerConfig 是 dataclass，
    #    它生成的 __init__ 把默认值编译进了函数签名的 __defaults__，
    #    改 `__dataclass_fields__["case_home_reset"].default` 对已生成的 __init__
    #    完全无效（实测：改完再 `RunnerConfig(output_dir="x").case_home_reset`
    #    仍然是 True）。改 __defaults__ 元组能生效但极脆。
    #
    #    直接桩掉 _reset_to_home 更干净：它是归位的唯一入口，桩掉即整条链路
    #    （adb home / 唤醒解锁 / 清弹窗）都不会执行。
    #    TestCaseHomeReset 带 real_home_reset marker 跳过这条 —— 它要验
    #    「run_case 确实调了归位」，且自己会覆盖实例属性来计数。
    if "real_home_reset" not in request.keywords:
        monkeypatch.setattr(
            TestRunner, "_reset_to_home",
            lambda self, timeout=15, *, skip_home=False: None,
            raising=False,
        )

    # 3) 不真 sleep。**超时类测试必须保留真实 sleep** —— 它们靠 sleep 撑过
    #    step.timeout / case.timeout 来触发超时分支，mock 掉会让步骤秒过、判成
    #    PASSED（实测 test_timeout_marks_error 与
    #    test_case_timeout_skips_remaining_steps 就是这么假绿的）。
    if "real_sleep" not in request.keywords:
        monkeypatch.setattr(runner_module.time, "sleep", lambda s: None)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_agent(steps: int = 3, side_effect=None) -> MagicMock:
    """创建一个返回指定 steps 的 mock PhoneAgent。"""
    agent = MagicMock()
    if side_effect:
        agent.run.side_effect = side_effect
    else:
        agent.run.return_value = AgentResult(steps=steps)
    return agent


def _make_assertion_checker(passed: bool = True, confidence: float = 0.9) -> MagicMock:
    """创建一个返回指定结果的 mock AssertionChecker。"""
    checker = MagicMock(spec=AssertionChecker)
    checker.check.return_value = AssertResult(
        passed=passed,
        assertion="test assertion",
        explanation="test explanation",
        confidence=confidence,
    )
    return checker


def _make_screenshot_manager() -> MagicMock:
    """创建一个 mock ScreenshotManager。"""
    mgr = MagicMock(spec=ScreenshotManager)
    shot = SimpleNamespace(path="/tmp/shot.png", base64_content="abc123")
    mgr.capture.return_value = shot
    mgr.get_latest.return_value = shot
    return mgr


def _make_runner(
    agent=None,
    checker=None,
    screenshot_mgr=None,
    max_steps=None,
    max_retries=1,
) -> TestRunner:
    """创建 TestRunner 实例。"""
    agent_config = None
    if max_steps is not None:
        agent_config = SimpleNamespace(max_steps=max_steps)

    # 注意：**不在这里硬编码 case_home_reset=False**。
    # 关闭归位统一由 autouse fixture `_no_real_device_io` 负责（它改 dataclass
    # field 的 default，覆盖本文件所有 30+ 处构造点）。写死在工厂里会让带
    # @pytest.mark.real_home_reset 的测试也关不掉归位 —— 实测 
    # TestCaseHomeReset::test_run_case_invokes_reset 就是这么失败的。
    config = RunnerConfig(
        output_dir="test_results",
        agent_config=agent_config,
        max_retries=max_retries,
    )
    return TestRunner(
        config=config,
        agent=agent or _make_agent(),
        assertion_checker=checker,
        screenshot_manager=screenshot_mgr,
    )


# ---------------------------------------------------------------------------
# 需求 6.1: 将 step.action 发送给 PhoneAgent 执行
# ---------------------------------------------------------------------------

class TestExecuteStepCallsAgent:
    def test_agent_run_called_with_action(self):
        """PhoneAgent.run 应被调用，参数为 step.action。"""
        agent = _make_agent(steps=2)
        runner = _make_runner(agent=agent)
        step = TestStep(action="点击搜索框", screenshot_after=False)

        runner._execute_step(step)

        agent.run.assert_called_once()
        assert agent.run.call_args.args[0].startswith("点击搜索框\n[单步约束]")

    def test_result_status_passed_on_success(self):
        """操作成功时，步骤状态应为 PASSED。"""
        runner = _make_runner()
        step = TestStep(action="点击按钮", screenshot_after=False)

        result = runner._execute_step(step)

        assert result.status == StepStatus.PASSED


# ---------------------------------------------------------------------------
# 需求 6.2: screenshot_after 为 true 时执行后截图
# ---------------------------------------------------------------------------

class TestScreenshotAfter:
    def test_screenshot_after_captured(self):
        """screenshot_after=True 时应在执行后截图。"""
        mgr = _make_screenshot_manager()
        runner = _make_runner(screenshot_mgr=mgr)
        step = TestStep(action="点击", screenshot_after=True, screenshot_before=False)

        result = runner._execute_step(step)

        mgr.capture.assert_called_once()
        assert len(result.screenshots) == 1

    def test_no_screenshot_after_when_disabled(self):
        """screenshot_after=False 时不应截图。"""
        mgr = _make_screenshot_manager()
        runner = _make_runner(screenshot_mgr=mgr)
        step = TestStep(action="点击", screenshot_after=False, screenshot_before=False)

        result = runner._execute_step(step)

        mgr.capture.assert_not_called()
        assert len(result.screenshots) == 0


# ---------------------------------------------------------------------------
# 需求 6.3: screenshot_before 为 true 时执行前截图
# ---------------------------------------------------------------------------

class TestScreenshotBefore:
    def test_screenshot_before_captured(self):
        """screenshot_before=True 时应在执行前截图。"""
        mgr = _make_screenshot_manager()
        runner = _make_runner(screenshot_mgr=mgr)
        step = TestStep(action="点击", screenshot_before=True, screenshot_after=False)

        result = runner._execute_step(step)

        mgr.capture.assert_called_once()
        assert len(result.screenshots) == 1

    def test_both_screenshots(self):
        """同时启用 before 和 after 时应有两张截图。"""
        mgr = _make_screenshot_manager()
        runner = _make_runner(screenshot_mgr=mgr)
        step = TestStep(action="点击", screenshot_before=True, screenshot_after=True)

        result = runner._execute_step(step)

        assert mgr.capture.call_count == 2
        assert len(result.screenshots) == 2


# ---------------------------------------------------------------------------
# 需求 6.4: 记录步骤耗时
# ---------------------------------------------------------------------------

class TestStepDuration:
    def test_duration_recorded(self):
        """StepResult.duration 应记录步骤耗时且 >= 0。"""
        runner = _make_runner()
        step = TestStep(action="操作", screenshot_after=False)

        result = runner._execute_step(step)

        assert result.duration >= 0


# ---------------------------------------------------------------------------
# 需求 6.5: 记录 PhoneAgent 步数
# ---------------------------------------------------------------------------

class TestAgentSteps:
    def test_agent_steps_recorded(self):
        """StepResult.agent_steps 应记录 PhoneAgent 执行的步数。"""
        agent = _make_agent(steps=5)
        runner = _make_runner(agent=agent)
        step = TestStep(action="操作", screenshot_after=False)

        result = runner._execute_step(step)

        assert result.agent_steps == 5


# ---------------------------------------------------------------------------
# 需求 6.6: 异常时标记 ERROR
# ---------------------------------------------------------------------------

class TestStepException:
    def test_exception_marks_error(self):
        """PhoneAgent 抛出异常时，步骤应标记为 ERROR。"""
        agent = _make_agent(side_effect=RuntimeError("设备断连"))
        runner = _make_runner(agent=agent)
        step = TestStep(action="操作", screenshot_after=False)

        result = runner._execute_step(step)

        assert result.status == StepStatus.ERROR
        assert "设备断连" in result.error_message

    def test_error_message_recorded(self):
        """异常信息应记录到 error_message。"""
        agent = _make_agent(side_effect=ValueError("invalid state"))
        runner = _make_runner(agent=agent)
        step = TestStep(action="操作", screenshot_after=False)

        result = runner._execute_step(step)

        assert result.error_message == "invalid state"


# ---------------------------------------------------------------------------
# 需求 12.4: PhoneAgent 步数超限标记 ERROR
# ---------------------------------------------------------------------------

class TestMaxStepsExceeded:
    def test_exceeds_max_steps_marks_error(self):
        """agent_steps 超过 max_steps 时应标记 ERROR。"""
        agent = _make_agent(steps=60)
        runner = _make_runner(agent=agent, max_steps=50)
        step = TestStep(action="操作", screenshot_after=False)

        result = runner._execute_step(step)

        assert result.status == StepStatus.ERROR
        assert result.error_message == "操作步数超限"

    def test_within_max_steps_passes(self):
        """agent_steps 未超限时应为 PASSED。"""
        agent = _make_agent(steps=30)
        runner = _make_runner(agent=agent, max_steps=50)
        step = TestStep(action="操作", screenshot_after=False)

        result = runner._execute_step(step)

        assert result.status == StepStatus.PASSED

    def test_no_max_steps_config_passes(self):
        """未配置 max_steps 时不检查步数限制。"""
        agent = _make_agent(steps=100)
        runner = _make_runner(agent=agent)
        step = TestStep(action="操作", screenshot_after=False)

        result = runner._execute_step(step)

        assert result.status == StepStatus.PASSED


# ---------------------------------------------------------------------------
# 需求 12.5: 步骤超时标记 ERROR
# ---------------------------------------------------------------------------

class TestStepTimeout:
    # 靠真实 sleep 撑过 step.timeout 来触发超时分支，不能被
    # _no_real_device_io 的 sleep 桩短路（否则步骤秒过、判 PASSED 假绿）。
    @pytest.mark.real_sleep
    def test_timeout_marks_error(self):
        """步骤超时时应标记为 ERROR。"""
        def slow_run(action):
            time.sleep(5)
            return AgentResult(steps=1)

        agent = _make_agent(side_effect=slow_run)
        runner = _make_runner(agent=agent)
        step = TestStep(action="操作", timeout=1, screenshot_after=False)

        result = runner._execute_step(step)

        assert result.status == StepStatus.ERROR
        assert "超时" in result.error_message


# ---------------------------------------------------------------------------
# 断言校验集成
# ---------------------------------------------------------------------------

class TestAssertionIntegration:
    def test_assertion_passed(self):
        """断言通过时步骤应为 PASSED。"""
        checker = _make_assertion_checker(passed=True)
        mgr = _make_screenshot_manager()
        runner = _make_runner(checker=checker, screenshot_mgr=mgr)
        step = TestStep(
            action="点击搜索",
            assertion="搜索结果已显示",
            screenshot_after=True,
        )

        result = runner._execute_step(step)

        assert result.status == StepStatus.PASSED
        assert result.assert_result is not None
        assert result.assert_result.passed is True

    def test_assertion_failed(self):
        """断言失败时步骤应为 FAILED。"""
        checker = _make_assertion_checker(passed=False)
        mgr = _make_screenshot_manager()
        runner = _make_runner(checker=checker, screenshot_mgr=mgr)
        step = TestStep(
            action="点击搜索",
            assertion="搜索结果已显示",
            screenshot_after=True,
        )

        result = runner._execute_step(step)

        assert result.status == StepStatus.FAILED
        assert result.assert_result is not None
        assert result.assert_result.passed is False

    def test_assertion_unparseable_degrades_to_pass_needs_review(self):
        """断言结果无法解析时应降级放行（不中断），并标注需人工复核。

        autoglm-phone 偶发陷入复读循环 / 输出被截断，返回的文本既非 JSON 也无
        passed 字段，AssertionChecker.check 会抛 AssertionCheckError。冒烟诉求是
        「先跑通」，此时不能让整步 ERROR 中断后续步骤，而应降级：保持 PASSED 继续，
        记录 confidence=0.0 且解释中含「人工复核」提示，供报告下钻识别。
        """
        checker = MagicMock(spec=AssertionChecker)
        checker.check.side_effect = AssertionCheckError(
            "模型返回的断言结果无法解析: 无法从模型返回中提取断言结果"
        )
        mgr = _make_screenshot_manager()
        runner = _make_runner(checker=checker, screenshot_mgr=mgr)
        step = TestStep(
            action="点击搜索",
            assertion="搜索结果已显示",
            screenshot_after=True,
        )

        result = runner._execute_step(step)

        # 不中断：步骤保持 PASSED，错误信息为空（未被当作 step error）
        assert result.status == StepStatus.PASSED
        assert result.error_message is None
        # 降级结果：passed=True、confidence=0.0、解释含人工复核提示
        assert result.assert_result is not None
        assert result.assert_result.passed is True
        assert result.assert_result.confidence == 0.0
        assert "人工复核" in result.assert_result.explanation

    def test_no_assertion_no_check(self):
        """无 assertion 时不应调用 AssertionChecker。"""
        checker = _make_assertion_checker()
        runner = _make_runner(checker=checker)
        step = TestStep(action="点击", assertion=None, screenshot_after=False)

        result = runner._execute_step(step)

        checker.check.assert_not_called()
        assert result.assert_result is None

    def test_assertion_skipped_on_error(self):
        """操作 ERROR 时不应执行断言校验。"""
        agent = _make_agent(steps=60)
        checker = _make_assertion_checker()
        runner = _make_runner(agent=agent, checker=checker, max_steps=50)
        step = TestStep(
            action="操作",
            assertion="应该看到结果",
            screenshot_after=False,
        )

        result = runner._execute_step(step)

        assert result.status == StepStatus.ERROR
        checker.check.assert_not_called()


# ---------------------------------------------------------------------------
# 幂等回放：动作前先判目标态，已成立则跳过 action（复用 SKIPPED）
# ---------------------------------------------------------------------------

class TestIdempotentReplay:
    def test_target_state_already_met_skips_action(self):
        """幂等开启 + 前置断言已成立 → 跳过 action（不调 agent），步骤标 SKIPPED。"""
        checker = _make_assertion_checker(passed=True)
        mgr = _make_screenshot_manager()
        agent = _make_agent()
        runner = _make_runner(agent=agent, checker=checker, screenshot_mgr=mgr)
        step = TestStep(
            action="点击 Follow System Colors 开关",
            assertion="Follow System Colors 开关处于开启状态",
            screenshot_after=True,
        )

        result = runner._execute_step(step, exec_mode="replay", idempotent=True)

        # 命中目标态：跳过动作，agent 不被调用，标 SKIPPED
        assert result.status == StepStatus.SKIPPED
        agent.run.assert_not_called()
        agent.step.assert_not_called()
        assert result.agent_steps == 0
        assert result.assert_result is not None
        assert result.assert_result.passed is True
        assert "幂等跳过" in result.assert_result.explanation

    def test_target_state_not_met_executes_action(self):
        """幂等开启 + 前置断言未成立 → 正常执行 action，再做事后断言。"""
        # 前置 check 返回未成立、事后 check 返回成立
        checker = MagicMock(spec=AssertionChecker)
        checker.check.side_effect = [
            AssertResult(passed=False, assertion="a", explanation="尚未达成", confidence=0.9),
            AssertResult(passed=True, assertion="a", explanation="已达成", confidence=0.9),
        ]
        mgr = _make_screenshot_manager()
        agent = _make_agent(steps=1)
        runner = _make_runner(agent=agent, checker=checker, screenshot_mgr=mgr)
        step = TestStep(
            action="点击 Glow Effect 开关",
            assertion="Glow Effect 开关处于关闭状态",
            screenshot_after=True,
        )

        result = runner._execute_step(step, exec_mode="replay", idempotent=True)

        # 未命中：正常执行 action（agent 被调用），事后断言通过 → PASSED
        assert result.status == StepStatus.PASSED
        assert checker.check.call_count == 2  # 前置 + 事后各一次
        assert result.assert_result is not None
        assert result.assert_result.passed is True

    def test_precheck_unparseable_falls_back_to_execute(self):
        """幂等开启 + 前置断言解析失败 → 保守按未达成处理，正常执行 action。"""
        checker = MagicMock(spec=AssertionChecker)
        checker.check.side_effect = [
            AssertionCheckError("前置断言无法解析"),  # 前置 check 抛错
            AssertResult(passed=True, assertion="a", explanation="ok", confidence=0.9),  # 事后通过
        ]
        mgr = _make_screenshot_manager()
        agent = _make_agent(steps=1)
        runner = _make_runner(agent=agent, checker=checker, screenshot_mgr=mgr)
        step = TestStep(
            action="点击开关",
            assertion="开关处于开启状态",
            screenshot_after=True,
        )

        result = runner._execute_step(step, exec_mode="replay", idempotent=True)

        # 前置解析失败不误跳过：action 正常执行（replay 模式走 agent.step）
        assert result.status == StepStatus.PASSED
        agent.step.assert_called_once()
        assert checker.check.call_count == 2

    def test_idempotent_off_never_prechecks(self):
        """幂等关闭（默认）时不做前置检查，行为与既有一致：直接执行 + 事后断言。"""
        checker = _make_assertion_checker(passed=True)
        mgr = _make_screenshot_manager()
        agent = _make_agent(steps=1)
        runner = _make_runner(agent=agent, checker=checker, screenshot_mgr=mgr)
        step = TestStep(
            action="点击开关",
            assertion="开关处于开启状态",
            screenshot_after=True,
        )

        result = runner._execute_step(step, idempotent=False)

        # 无前置短路：action 照常执行，仅事后断言一次，步骤 PASSED（非 SKIPPED）
        assert result.status == StepStatus.PASSED
        agent.run.assert_called_once()
        assert checker.check.call_count == 1

    def test_run_case_skipped_step_does_not_terminate(self):
        """run_case 中：幂等跳过的步骤视为通过，不终止用例，后续步骤继续执行。"""
        # step1 前置命中(跳过) → step2 前置未命中→执行→事后通过
        checker = MagicMock(spec=AssertionChecker)
        checker.check.side_effect = [
            AssertResult(passed=True, assertion="s1", explanation="已成立", confidence=0.9),
            AssertResult(passed=False, assertion="s2", explanation="未成立", confidence=0.9),
            AssertResult(passed=True, assertion="s2", explanation="执行后成立", confidence=0.9),
        ]
        mgr = _make_screenshot_manager()
        agent = _make_agent(steps=1)
        config = RunnerConfig(output_dir="test_results", max_retries=0)
        runner = TestRunner(
            config=config, agent=agent, assertion_checker=checker, screenshot_manager=mgr,
        )
        case = TestCase(
            id="TC-IDEM",
            name="幂等用例",
            steps=[
                TestStep(action="开关A置开", assertion="开关A已开启", screenshot_after=True),
                TestStep(action="开关B置关", assertion="开关B已关闭", screenshot_after=True),
            ],
            exec_mode="replay",
            idempotent_replay=True,
        )

        result = runner.run_case(case)

        assert result.status == CaseStatus.PASSED
        assert len(result.step_results) == 2
        assert result.step_results[0].status == StepStatus.SKIPPED  # 幂等跳过
        assert result.step_results[1].status == StepStatus.PASSED   # 正常执行通过


# ---------------------------------------------------------------------------
# Helpers for run_case tests
# ---------------------------------------------------------------------------

def _make_case(
    steps=None,
    setup=None,
    teardown=None,
    case_id="TC001",
    name="测试用例",
) -> TestCase:
    """创建一个 TestCase 实例。"""
    if steps is None:
        steps = [TestStep(action="步骤1", screenshot_after=False)]
    return TestCase(
        id=case_id,
        name=name,
        steps=steps,
        setup=setup or [],
        teardown=teardown or [],
    )


# ---------------------------------------------------------------------------
# 需求 5.1: setup → steps → teardown 顺序执行
# ---------------------------------------------------------------------------

class TestRunCaseSuccessful:
    def test_successful_case_returns_passed(self):
        """所有步骤成功时，用例状态应为 PASSED。"""
        agent = _make_agent(steps=1)
        runner = _make_runner(agent=agent, max_retries=0)
        case = _make_case(
            steps=[
                TestStep(action="步骤1", screenshot_after=False),
                TestStep(action="步骤2", screenshot_after=False),
            ],
        )

        result = runner.run_case(case)

        assert result.status == CaseStatus.PASSED
        assert len(result.step_results) == 2
        assert all(r.status == StepStatus.PASSED for r in result.step_results)

    def test_setup_steps_teardown_order(self):
        """执行顺序应为 setup → steps → teardown。"""
        call_order = []

        def track_run(action):
            call_order.append(action.split("\n[单步约束]", 1)[0])
            return AgentResult(steps=1)

        agent = _make_agent(side_effect=track_run)
        runner = _make_runner(agent=agent, max_retries=0)
        case = _make_case(
            setup=[TestStep(action="setup_action", screenshot_after=False)],
            steps=[TestStep(action="main_action", screenshot_after=False)],
            teardown=[TestStep(action="teardown_action", screenshot_after=False)],
        )

        runner.run_case(case)

        assert call_order == ["setup_action", "main_action", "teardown_action"]

    def test_result_has_timing(self):
        """CaseResult 应包含 started_at、finished_at 和 duration。"""
        runner = _make_runner(max_retries=0)
        case = _make_case()

        result = runner.run_case(case)

        assert result.started_at is not None
        assert result.finished_at is not None
        assert result.duration >= 0
        assert result.started_at <= result.finished_at


# ---------------------------------------------------------------------------
# 需求 5.2: setup 失败 → ERROR，跳过所有步骤
# ---------------------------------------------------------------------------

class TestSetupFailure:
    def test_setup_failure_marks_error(self):
        """setup 失败时，用例应标记为 ERROR。"""
        call_count = {"n": 0}

        def fail_on_setup(action):
            call_count["n"] += 1
            if "setup" in action:
                raise RuntimeError("setup 失败")
            return AgentResult(steps=1)

        agent = _make_agent(side_effect=fail_on_setup)
        runner = _make_runner(agent=agent, max_retries=0)
        case = _make_case(
            setup=[TestStep(action="setup_step", screenshot_after=False)],
            steps=[TestStep(action="main_step", screenshot_after=False)],
        )

        result = runner.run_case(case)

        assert result.status == CaseStatus.ERROR
        # 失败的 setup 步骤本身要进 step_results，否则报告里只有一个 ERROR、
        # 看不出是哪一步 setup 挂的（这正是 _run_setup 改成返回 step_results 的原因）。
        assert len(result.step_results) == 1
        assert result.step_results[0].step.action == "setup_step"
        assert result.step_results[0].status == StepStatus.ERROR
        # 主步骤不该被执行
        assert all(sr.step.action != "main_step" for sr in result.step_results)

    # 下面三条：_run_setup 返回 (是否全通过, step_results) 二元组，不是裸 bool。
    # 早前它只返回 bool，后来为了让失败的 setup 步骤能进报告改成了二元组（见其 docstring），
    # 这几条断言没跟着改 —— `(False, [...]) is False` 恒为假，于是每次跑都红。
    def test_setup_returns_false_on_step_failure(self):
        """_run_setup 中步骤失败时应返回 False + 该步结果。"""
        agent = _make_agent(side_effect=RuntimeError("fail"))
        runner = _make_runner(agent=agent, max_retries=0)
        case = _make_case(
            setup=[TestStep(action="bad_setup", screenshot_after=False)],
        )

        ok, step_results = runner._run_setup(case)

        assert ok is False
        assert len(step_results) == 1
        assert step_results[0].status == StepStatus.ERROR

    def test_setup_returns_true_on_success(self):
        """_run_setup 所有步骤成功时应返回 True + 各步结果。"""
        runner = _make_runner(max_retries=0)
        case = _make_case(
            setup=[TestStep(action="good_setup", screenshot_after=False)],
        )

        ok, step_results = runner._run_setup(case)

        assert ok is True
        assert len(step_results) == 1
        assert step_results[0].status == StepStatus.PASSED

    def test_empty_setup_returns_true(self):
        """无 setup 步骤时应返回 True + 空列表。"""
        runner = _make_runner(max_retries=0)
        case = _make_case(setup=[])

        ok, step_results = runner._run_setup(case)

        assert ok is True
        assert step_results == []


# ---------------------------------------------------------------------------
# 需求 5.3: teardown 始终执行
# ---------------------------------------------------------------------------

class TestTeardownAlwaysRuns:
    def test_teardown_runs_on_success(self):
        """步骤全部成功时 teardown 仍应执行。"""
        call_order = []

        def track(action):
            call_order.append(action.split("\n[单步约束]", 1)[0])
            return AgentResult(steps=1)

        agent = _make_agent(side_effect=track)
        runner = _make_runner(agent=agent, max_retries=0)
        case = _make_case(
            steps=[TestStep(action="step", screenshot_after=False)],
            teardown=[TestStep(action="teardown", screenshot_after=False)],
        )

        runner.run_case(case)

        assert "teardown" in call_order

    def test_teardown_runs_on_step_failure(self):
        """步骤失败时 teardown 仍应执行。"""
        call_order = []

        def track(action):
            call_order.append(action.split("\n[单步约束]", 1)[0])
            if action.split("\n[单步约束]", 1)[0] == "fail_step":
                raise RuntimeError("fail")
            return AgentResult(steps=1)

        agent = _make_agent(side_effect=track)
        runner = _make_runner(agent=agent, max_retries=0)
        case = _make_case(
            steps=[TestStep(action="fail_step", screenshot_after=False)],
            teardown=[TestStep(action="teardown", screenshot_after=False)],
        )

        runner.run_case(case)

        assert "teardown" in call_order

    def test_teardown_runs_on_setup_failure(self):
        """setup 失败时 teardown 仍应执行。"""
        call_order = []

        def track(action):
            call_order.append(action.split("\n[单步约束]", 1)[0])
            if "setup" in action:
                raise RuntimeError("setup fail")
            return AgentResult(steps=1)

        agent = _make_agent(side_effect=track)
        runner = _make_runner(agent=agent, max_retries=0)
        case = _make_case(
            setup=[TestStep(action="setup_step", screenshot_after=False)],
            teardown=[TestStep(action="teardown_step", screenshot_after=False)],
        )

        runner.run_case(case)

        assert "teardown_step" in call_order


# ---------------------------------------------------------------------------
# 需求 5.4: 步骤失败终止后续步骤
# ---------------------------------------------------------------------------

class TestStepFailureTerminates:
    def test_remaining_steps_not_executed(self):
        """某步骤失败后，后续步骤不应执行。"""
        executed = []

        def track(action):
            executed.append(action.split("\n[单步约束]", 1)[0])
            if action.split("\n[单步约束]", 1)[0] == "step2":
                raise RuntimeError("fail")
            return AgentResult(steps=1)

        agent = _make_agent(side_effect=track)
        runner = _make_runner(agent=agent, max_retries=0)
        case = _make_case(
            steps=[
                TestStep(action="step1", screenshot_after=False),
                TestStep(action="step2", screenshot_after=False),
                TestStep(action="step3", screenshot_after=False),
            ],
        )

        result = runner.run_case(case)

        assert "step1" in executed
        assert "step2" in executed
        assert "step3" not in executed
        assert len(result.step_results) == 2


# ---------------------------------------------------------------------------
# 需求 5.5: 所有步骤 PASSED → 用例 PASSED
# ---------------------------------------------------------------------------

class TestAllStepsPassed:
    def test_all_passed_means_case_passed(self):
        """所有步骤 PASSED 时用例应为 PASSED。"""
        runner = _make_runner(max_retries=0)
        case = _make_case(
            steps=[
                TestStep(action="s1", screenshot_after=False),
                TestStep(action="s2", screenshot_after=False),
                TestStep(action="s3", screenshot_after=False),
            ],
        )

        result = runner.run_case(case)

        assert result.status == CaseStatus.PASSED


# ---------------------------------------------------------------------------
# 需求 5.6: 步骤 FAILED/ERROR → 用例 FAILED/ERROR
# ---------------------------------------------------------------------------

class TestStepFailedMeansCaseFailed:
    def test_step_error_means_case_error(self):
        """步骤 ERROR 时用例应为 ERROR。"""
        def fail_second(action):
            if action.split("\n[单步约束]", 1)[0] == "s2":
                raise RuntimeError("error")
            return AgentResult(steps=1)

        agent = _make_agent(side_effect=fail_second)
        runner = _make_runner(agent=agent, max_retries=0)
        case = _make_case(
            steps=[
                TestStep(action="s1", screenshot_after=False),
                TestStep(action="s2", screenshot_after=False),
            ],
        )

        result = runner.run_case(case)

        assert result.status == CaseStatus.ERROR

    def test_assertion_failed_means_case_failed(self):
        """断言失败时用例应为 FAILED。"""
        checker = _make_assertion_checker(passed=False)
        mgr = _make_screenshot_manager()
        runner = _make_runner(checker=checker, screenshot_mgr=mgr, max_retries=0)
        case = _make_case(
            steps=[
                TestStep(action="s1", assertion="should pass", screenshot_after=True),
            ],
        )

        result = runner.run_case(case)

        assert result.status == CaseStatus.FAILED


# ---------------------------------------------------------------------------
# 需求 8.1, 8.4: 失败重试 — 重置 agent，重新执行 setup
# ---------------------------------------------------------------------------

class TestRetryLogic:
    def test_retry_resets_agent_and_reruns_setup(self):
        """重试时应重置 agent 并重新执行 setup。"""
        attempt = {"n": 0}
        call_order = []

        def track(action):
            call_order.append(action.split("\n[单步约束]", 1)[0])
            if action.split("\n[单步约束]", 1)[0] == "main" and attempt["n"] == 0:
                attempt["n"] += 1
                raise RuntimeError("first attempt fail")
            return AgentResult(steps=1)

        agent = _make_agent(side_effect=track)
        runner = _make_runner(agent=agent, max_retries=1)
        case = _make_case(
            setup=[TestStep(action="setup", screenshot_after=False)],
            steps=[TestStep(action="main", screenshot_after=False)],
        )

        result = runner.run_case(case)

        # agent.reset 应被调用（重试前）
        agent.reset.assert_called()
        # setup 应被执行两次（初始 + 重试）
        assert call_order.count("setup") == 2

    # -----------------------------------------------------------------------
    # 需求 8.2: 重试成功 → PASSED
    # -----------------------------------------------------------------------

    def test_retry_success_marks_passed(self):
        """重试成功时用例应为 PASSED。"""
        attempt = {"n": 0}

        def fail_then_pass(action):
            if action.split("\n[单步约束]", 1)[0] == "main" and attempt["n"] == 0:
                attempt["n"] += 1
                raise RuntimeError("fail first")
            return AgentResult(steps=1)

        agent = _make_agent(side_effect=fail_then_pass)
        runner = _make_runner(agent=agent, max_retries=1)
        case = _make_case(
            steps=[TestStep(action="main", screenshot_after=False)],
        )

        result = runner.run_case(case)

        assert result.status == CaseStatus.PASSED

    # -----------------------------------------------------------------------
    # 需求 8.3: 重试耗尽 → FAILED
    # -----------------------------------------------------------------------

    def test_retry_exhausted_marks_failed(self):
        """重试耗尽仍失败时用例应为 FAILED/ERROR。"""
        agent = _make_agent(side_effect=RuntimeError("always fail"))
        runner = _make_runner(agent=agent, max_retries=2)
        case = _make_case(
            steps=[TestStep(action="main", screenshot_after=False)],
        )

        result = runner.run_case(case)

        assert result.status in (CaseStatus.FAILED, CaseStatus.ERROR)

    def test_no_retry_when_max_retries_zero(self):
        """max_retries=0 时不应重试。"""
        agent = _make_agent(side_effect=RuntimeError("fail"))
        runner = _make_runner(agent=agent, max_retries=0)
        case = _make_case(
            steps=[TestStep(action="main", screenshot_after=False)],
        )

        result = runner.run_case(case)

        agent.reset.assert_not_called()
        assert result.status == CaseStatus.ERROR


# ---------------------------------------------------------------------------
# SPD 特性门控
# ---------------------------------------------------------------------------

class TestSpdFeatureGate:
    def test_unsupported_skips_before_ui_actions(self):
        gate = MagicMock()
        gate.evaluate.return_value = SpdGateResult(
            SpdGateStatus.UNSUPPORTED,
            ("SF-202507-002591",),
            ("SF-202507-002591",),
            f"{SPD_UNSUPPORTED_PREFIX} 当前机型不支持",
        )
        agent = _make_agent()
        runner = _make_runner(agent=agent, max_retries=0)
        runner.spd_feature_gate = gate
        runner._reset_to_home = MagicMock()
        case = _make_case()
        case.required_spd_features = ["SF-202507-002591"]

        result = runner.run_case(case)

        assert result.status == CaseStatus.SKIPPED
        assert result.skip_reason.startswith(SPD_UNSUPPORTED_PREFIX)
        runner._reset_to_home.assert_not_called()
        agent.run.assert_not_called()
        runner.screen_record_manager.start.assert_not_called()

    def test_query_error_becomes_error_step(self):
        gate = MagicMock()
        gate.evaluate.return_value = SpdGateResult(
            SpdGateStatus.QUERY_ERROR,
            ("SF-202507-002591",),
            message="SPD 配置不完整",
        )
        runner = _make_runner(max_retries=0)
        runner.spd_feature_gate = gate
        case = _make_case()
        case.required_spd_features = ["SF-202507-002591"]

        result = runner.run_case(case)

        assert result.status == CaseStatus.ERROR
        assert result.step_results[0].status == StepStatus.ERROR
        assert result.step_results[0].error_message.startswith(SPD_QUERY_ERROR_PREFIX)

    def test_supported_executes_normally(self):
        gate = MagicMock()
        gate.evaluate.return_value = SpdGateResult(
            SpdGateStatus.SUPPORTED, ("SF-202507-002591",)
        )
        agent = _make_agent()
        runner = _make_runner(agent=agent, max_retries=0)
        runner.spd_feature_gate = gate
        case = _make_case()
        case.required_spd_features = ["SF-202507-002591"]

        result = runner.run_case(case)

        assert result.status == CaseStatus.PASSED
        agent.run.assert_called_once()
        assert agent.run.call_args.args[0].startswith("步骤1\n[单步约束]")


# ---------------------------------------------------------------------------
# Helpers for run_suite tests
# ---------------------------------------------------------------------------

def _make_suite(
    cases=None,
    setup=None,
    teardown=None,
    name="测试套件",
    precondition=None,
) -> TestSuite:
    """创建一个 TestSuite 实例。"""
    if cases is None:
        cases = [
            _make_case(case_id="TC001", name="用例1"),
            _make_case(case_id="TC002", name="用例2"),
        ]
    return TestSuite(
        name=name,
        cases=cases,
        precondition=precondition or [],
        setup=setup or [],
        teardown=teardown or [],
    )


def _make_suite_runner(
    agent=None,
    checker=None,
    screenshot_mgr=None,
    max_retries=0,
    stop_on_failure=False,
    tags_filter=None,
    priority_filter=None,
) -> TestRunner:
    """创建用于 run_suite 测试的 TestRunner 实例。"""
    config = RunnerConfig(
        output_dir="test_results",
        max_retries=max_retries,
        stop_on_failure=stop_on_failure,
        tags_filter=tags_filter,
        priority_filter=priority_filter,
        # 同 _make_runner：不硬编码 case_home_reset，交给 autouse fixture 统一控制。
    )
    return TestRunner(
        config=config,
        agent=agent or _make_agent(),
        assertion_checker=checker,
        screenshot_manager=screenshot_mgr or _make_screenshot_manager(),
    )


# ---------------------------------------------------------------------------
# 需求 4.1: suite setup → cases → suite teardown
# ---------------------------------------------------------------------------

class TestRunSuiteSuccessful:
    """成功执行套件的测试。"""

    def test_all_cases_passed(self):
        """所有用例成功时，SuiteResult 统计正确。"""
        suite = _make_suite()
        runner = _make_suite_runner()

        with patch.object(TestRunner, "run_suite", wraps=runner.run_suite):
            with patch(
                "autoglm_test.runner.TestCaseLoader"
            ) as MockLoader:
                MockLoader.return_value.load_suite.return_value = suite
                result = runner.run_suite("fake_path.yaml")

        assert result.total == 2
        assert result.passed == 2
        assert result.failed == 0
        assert result.error == 0
        assert result.skipped == 0

    def test_suite_result_has_timing(self):
        """SuiteResult 应记录 started_at 和 finished_at。"""
        suite = _make_suite()
        runner = _make_suite_runner()

        with patch("autoglm_test.runner.TestCaseLoader") as MockLoader:
            MockLoader.return_value.load_suite.return_value = suite
            result = runner.run_suite("fake_path.yaml")

        assert result.started_at is not None
        assert result.finished_at is not None
        assert result.started_at <= result.finished_at
        assert result.duration >= 0


# ---------------------------------------------------------------------------
# 需求 4.2: suite setup 失败 → 所有用例 SKIPPED
# ---------------------------------------------------------------------------

class TestSuiteSetupFailure:
    """套件 setup 失败时的测试。"""

    def test_all_cases_skipped_on_setup_failure(self):
        """套件 setup 失败时，所有用例应标记为 SKIPPED。"""
        suite = _make_suite(
            setup=[TestStep(action="suite setup", screenshot_after=False)],
        )
        agent = _make_agent(side_effect=RuntimeError("setup failed"))
        runner = _make_suite_runner(agent=agent)

        with patch("autoglm_test.runner.TestCaseLoader") as MockLoader:
            MockLoader.return_value.load_suite.return_value = suite
            result = runner.run_suite("fake_path.yaml")

        assert result.total == 2
        assert result.skipped == 2
        assert result.passed == 0
        for cr in result.case_results:
            assert cr.status == CaseStatus.SKIPPED
            assert cr.step_results == []
            assert cr.duration == 0.0

    def test_setup_failure_with_assertion_fail(self):
        """套件 setup 步骤断言失败时，所有用例应标记为 SKIPPED。"""
        suite = _make_suite(
            setup=[TestStep(action="suite setup", assertion="check", screenshot_after=False)],
        )
        checker = _make_assertion_checker(passed=False)
        runner = _make_suite_runner(checker=checker)

        with patch("autoglm_test.runner.TestCaseLoader") as MockLoader:
            MockLoader.return_value.load_suite.return_value = suite
            result = runner.run_suite("fake_path.yaml")

        assert result.skipped == 2
        for cr in result.case_results:
            assert cr.status == CaseStatus.SKIPPED


# ---------------------------------------------------------------------------
# 需求 4.3: suite teardown 始终执行
# ---------------------------------------------------------------------------

class TestSuiteTeardownAlwaysRuns:
    """套件 teardown 始终执行的测试。"""

    def test_teardown_runs_on_success(self):
        """用例全部成功时 teardown 仍执行。"""
        teardown_step = TestStep(action="suite teardown", screenshot_after=False)
        suite = _make_suite(teardown=[teardown_step])
        agent = _make_agent()
        runner = _make_suite_runner(agent=agent)

        with patch("autoglm_test.runner.TestCaseLoader") as MockLoader:
            MockLoader.return_value.load_suite.return_value = suite
            runner.run_suite("fake_path.yaml")

        # teardown step 的 action 应该被调用
        actions = [c.args[0].split("\n[单步约束]", 1)[0] for c in agent.run.call_args_list]
        assert "suite teardown" in actions

    def test_teardown_runs_on_setup_failure(self):
        """套件 setup 失败时 teardown 仍执行。"""
        setup_step = TestStep(action="suite setup", screenshot_after=False)
        teardown_step = TestStep(action="suite teardown", screenshot_after=False)

        suite = _make_suite(
            setup=[setup_step],
            teardown=[teardown_step],
        )

        call_count = 0

        def side_effect(action):
            nonlocal call_count
            call_count += 1
            if action.split("\n[单步约束]", 1)[0] == "suite setup":
                raise RuntimeError("setup failed")
            return AgentResult(steps=1)

        agent = _make_agent(side_effect=side_effect)
        runner = _make_suite_runner(agent=agent)

        with patch("autoglm_test.runner.TestCaseLoader") as MockLoader:
            MockLoader.return_value.load_suite.return_value = suite
            runner.run_suite("fake_path.yaml")

        # agent.run 应被调用至少 2 次（setup + teardown）
        actions = [c.args[0].split("\n[单步约束]", 1)[0] for c in agent.run.call_args_list]
        assert "suite teardown" in actions

    def test_teardown_runs_on_case_failure(self):
        """用例失败时 teardown 仍执行。"""
        teardown_step = TestStep(action="suite teardown", screenshot_after=False)
        failing_case = _make_case(
            case_id="TC_FAIL",
            steps=[TestStep(action="will fail", screenshot_after=False)],
        )
        suite = _make_suite(
            cases=[failing_case],
            teardown=[teardown_step],
        )

        def side_effect(action):
            if action.split("\n[单步约束]", 1)[0] == "will fail":
                raise RuntimeError("case failed")
            return AgentResult(steps=1)

        agent = _make_agent(side_effect=side_effect)
        runner = _make_suite_runner(agent=agent)

        with patch("autoglm_test.runner.TestCaseLoader") as MockLoader:
            MockLoader.return_value.load_suite.return_value = suite
            runner.run_suite("fake_path.yaml")

        actions = [c.args[0].split("\n[单步约束]", 1)[0] for c in agent.run.call_args_list]
        assert "suite teardown" in actions


# ---------------------------------------------------------------------------
# 需求 4.4: stop_on_failure 行为
# ---------------------------------------------------------------------------

class TestStopOnFailure:
    """stop_on_failure 行为测试。"""

    def test_remaining_cases_skipped_after_failure(self):
        """stop_on_failure=True 时，失败后剩余用例标记为 SKIPPED。"""
        case1 = _make_case(
            case_id="TC001",
            steps=[TestStep(action="will fail", screenshot_after=False)],
        )
        case2 = _make_case(case_id="TC002")
        case3 = _make_case(case_id="TC003")
        suite = _make_suite(cases=[case1, case2, case3])

        def side_effect(action):
            if action.split("\n[单步约束]", 1)[0] == "will fail":
                raise RuntimeError("fail")
            return AgentResult(steps=1)

        agent = _make_agent(side_effect=side_effect)
        runner = _make_suite_runner(agent=agent, stop_on_failure=True)

        with patch("autoglm_test.runner.TestCaseLoader") as MockLoader:
            MockLoader.return_value.load_suite.return_value = suite
            result = runner.run_suite("fake_path.yaml")

        assert result.total == 3
        assert result.case_results[0].status in (CaseStatus.FAILED, CaseStatus.ERROR)
        assert result.case_results[1].status == CaseStatus.SKIPPED
        assert result.case_results[2].status == CaseStatus.SKIPPED

    def test_no_stop_when_disabled(self):
        """stop_on_failure=False 时，失败后继续执行。"""
        case1 = _make_case(
            case_id="TC001",
            steps=[TestStep(action="will fail", screenshot_after=False)],
        )
        case2 = _make_case(case_id="TC002")
        suite = _make_suite(cases=[case1, case2])

        def side_effect(action):
            if action.split("\n[单步约束]", 1)[0] == "will fail":
                raise RuntimeError("fail")
            return AgentResult(steps=1)

        agent = _make_agent(side_effect=side_effect)
        runner = _make_suite_runner(agent=agent, stop_on_failure=False)

        with patch("autoglm_test.runner.TestCaseLoader") as MockLoader:
            MockLoader.return_value.load_suite.return_value = suite
            result = runner.run_suite("fake_path.yaml")

        assert result.total == 2
        # 第二个用例应该被执行（不是 SKIPPED）
        assert result.case_results[1].status != CaseStatus.SKIPPED

    def test_skipped_case_does_not_stop_remaining_cases(self):
        """条件性 SKIPPED 不是失败，即使 stop_on_failure=True 也继续后续用例。"""
        case1 = _make_case(case_id="TC-SPD")
        case2 = _make_case(case_id="TC-NEXT")
        suite = _make_suite(cases=[case1, case2])
        runner = _make_suite_runner(stop_on_failure=True)
        results = {
            "TC-SPD": CaseResult(case1, CaseStatus.SKIPPED, [], 0.0),
            "TC-NEXT": CaseResult(case2, CaseStatus.PASSED, [], 0.0),
        }
        runner.run_case = MagicMock(side_effect=lambda case: results[case.id])

        with patch("autoglm_test.runner.TestCaseLoader") as MockLoader:
            MockLoader.return_value.load_suite.return_value = suite
            result = runner.run_suite("fake_path.yaml")

        assert [item.status for item in result.case_results] == [
            CaseStatus.SKIPPED,
            CaseStatus.PASSED,
        ]
        assert runner.run_case.call_count == 2


# ---------------------------------------------------------------------------
# 需求 4.5, 11.1, 11.2: SuiteResult 统计一致性
# ---------------------------------------------------------------------------

class TestSuiteResultStatistics:
    """SuiteResult 统计一致性测试。"""

    def test_total_equals_sum_of_statuses(self):
        """total == passed + failed + error + skipped。"""
        suite = _make_suite()
        runner = _make_suite_runner()

        with patch("autoglm_test.runner.TestCaseLoader") as MockLoader:
            MockLoader.return_value.load_suite.return_value = suite
            result = runner.run_suite("fake_path.yaml")

        assert result.total == result.passed + result.failed + result.error + result.skipped

    def test_total_equals_len_case_results(self):
        """total == len(case_results)。"""
        suite = _make_suite()
        runner = _make_suite_runner()

        with patch("autoglm_test.runner.TestCaseLoader") as MockLoader:
            MockLoader.return_value.load_suite.return_value = suite
            result = runner.run_suite("fake_path.yaml")

        assert result.total == len(result.case_results)

    def test_mixed_results_statistics(self):
        """混合结果时统计正确。"""
        case1 = _make_case(case_id="TC001")  # will pass
        case2 = _make_case(
            case_id="TC002",
            steps=[TestStep(action="will fail", screenshot_after=False)],
        )
        case3 = _make_case(case_id="TC003")  # will pass
        suite = _make_suite(cases=[case1, case2, case3])

        def side_effect(action):
            if action.split("\n[单步约束]", 1)[0] == "will fail":
                raise RuntimeError("fail")
            return AgentResult(steps=1)

        agent = _make_agent(side_effect=side_effect)
        runner = _make_suite_runner(agent=agent)

        with patch("autoglm_test.runner.TestCaseLoader") as MockLoader:
            MockLoader.return_value.load_suite.return_value = suite
            result = runner.run_suite("fake_path.yaml")

        assert result.total == 3
        assert result.total == result.passed + result.failed + result.error + result.skipped
        assert result.total == len(result.case_results)


# ---------------------------------------------------------------------------
# 需求 11.3, 11.4: 时间记录
# ---------------------------------------------------------------------------

class TestSuiteTimingRecords:
    """套件时间记录测试。"""

    def test_duration_non_negative(self):
        """duration >= 0。"""
        suite = _make_suite()
        runner = _make_suite_runner()

        with patch("autoglm_test.runner.TestCaseLoader") as MockLoader:
            MockLoader.return_value.load_suite.return_value = suite
            result = runner.run_suite("fake_path.yaml")

        assert result.duration >= 0

    def test_started_before_finished(self):
        """started_at <= finished_at。"""
        suite = _make_suite()
        runner = _make_suite_runner()

        with patch("autoglm_test.runner.TestCaseLoader") as MockLoader:
            MockLoader.return_value.load_suite.return_value = suite
            result = runner.run_suite("fake_path.yaml")

        assert result.started_at <= result.finished_at


# ---------------------------------------------------------------------------
# 过滤后空套件
# ---------------------------------------------------------------------------

class TestEmptySuiteAfterFiltering:
    """过滤后无用例的测试。"""

    def test_empty_suite_returns_zero_total(self):
        """过滤后无用例时返回空 SuiteResult。"""
        suite = _make_suite()
        runner = _make_suite_runner(tags_filter=["不存在的标签"])

        with patch("autoglm_test.runner.TestCaseLoader") as MockLoader:
            MockLoader.return_value.load_suite.return_value = suite
            result = runner.run_suite("fake_path.yaml")

        assert result.total == 0
        assert result.passed == 0
        assert result.failed == 0
        assert result.error == 0
        assert result.skipped == 0
        assert result.case_results == []


# ---------------------------------------------------------------------------
# 需求 12.1: ADB 断连 → 当前用例 ERROR，尝试重连
# 需求 12.2: 重连失败 → 剩余用例 SKIPPED
# ---------------------------------------------------------------------------


class TestADBDisconnectDuringCase:
    """ADB 设备断连时的恢复逻辑测试。"""

    def test_disconnect_marks_current_case_error_and_attempts_reconnect(self):
        """ADB 断连时当前用例标记为 ERROR，并尝试重连。"""
        cases = [
            _make_case(case_id="TC001", name="用例1"),
            _make_case(case_id="TC002", name="用例2"),
            _make_case(case_id="TC003", name="用例3"),
        ]
        suite = _make_suite(cases=cases)

        agent = _make_agent()
        # TC001 正常, TC002 抛出 DeviceConnectionError
        call_count = [0]
        original_run = agent.run

        def side_effect_run(action):
            call_count[0] += 1
            # TC002 的第一个步骤触发断连
            if call_count[0] == 2:
                raise DeviceConnectionError("device offline")
            return AgentResult(steps=2)

        agent.run.side_effect = side_effect_run

        runner = _make_suite_runner(agent=agent)

        with patch("autoglm_test.runner.TestCaseLoader") as MockLoader:
            MockLoader.return_value.load_suite.return_value = suite
            # 重连成功
            with patch.object(runner, "_reconnect_device", return_value=True) as mock_reconnect:
                result = runner.run_suite("fake_path.yaml")

        # TC001 passed, TC002 error (断连), TC003 passed (重连后继续)
        assert result.total == 3
        assert result.case_results[0].status == CaseStatus.PASSED
        assert result.case_results[1].status == CaseStatus.ERROR
        assert result.case_results[2].status == CaseStatus.PASSED
        mock_reconnect.assert_called_once()

    def test_reconnect_success_continues_execution(self):
        """重连成功后继续执行后续用例。"""
        cases = [
            _make_case(case_id="TC001", name="用例1"),
            _make_case(case_id="TC002", name="用例2"),
        ]
        suite = _make_suite(cases=cases)

        agent = _make_agent()
        call_count = [0]

        def side_effect_run(action):
            call_count[0] += 1
            if call_count[0] == 1:
                raise DeviceConnectionError("device offline")
            return AgentResult(steps=2)

        agent.run.side_effect = side_effect_run

        runner = _make_suite_runner(agent=agent)

        with patch("autoglm_test.runner.TestCaseLoader") as MockLoader:
            MockLoader.return_value.load_suite.return_value = suite
            with patch.object(runner, "_reconnect_device", return_value=True):
                result = runner.run_suite("fake_path.yaml")

        # TC001 error (断连), TC002 passed (重连后)
        assert result.total == 2
        assert result.case_results[0].status == CaseStatus.ERROR
        assert result.case_results[1].status == CaseStatus.PASSED

    def test_reconnect_failure_skips_remaining_cases(self):
        """重连失败时剩余用例标记为 SKIPPED。"""
        cases = [
            _make_case(case_id="TC001", name="用例1"),
            _make_case(case_id="TC002", name="用例2"),
            _make_case(case_id="TC003", name="用例3"),
        ]
        suite = _make_suite(cases=cases)

        agent = _make_agent()
        call_count = [0]

        def side_effect_run(action):
            call_count[0] += 1
            if call_count[0] == 1:
                raise DeviceConnectionError("device offline")
            return AgentResult(steps=2)

        agent.run.side_effect = side_effect_run

        runner = _make_suite_runner(agent=agent)

        with patch("autoglm_test.runner.TestCaseLoader") as MockLoader:
            MockLoader.return_value.load_suite.return_value = suite
            # 重连失败
            with patch.object(runner, "_reconnect_device", return_value=False):
                result = runner.run_suite("fake_path.yaml")

        # TC001 error (断连), TC002 skipped, TC003 skipped
        assert result.total == 3
        assert result.case_results[0].status == CaseStatus.ERROR
        assert result.case_results[1].status == CaseStatus.SKIPPED
        assert result.case_results[2].status == CaseStatus.SKIPPED

    def test_max_reconnect_attempts_is_three(self):
        """_reconnect_device 最多尝试 3 次。"""
        runner = _make_suite_runner()
        assert runner.MAX_RECONNECT_ATTEMPTS == 3


class TestReconnectDevice:
    """_reconnect_device 方法的单元测试。"""

    def test_reconnect_success_on_first_attempt(self):
        """首次重连成功返回 True。"""
        runner = _make_suite_runner()

        with patch("autoglm_test.runner.subprocess") as mock_subprocess:
            # adb reconnect 成功, adb shell echo ok 成功
            mock_subprocess.run.return_value = MagicMock(returncode=0)
            result = runner._reconnect_device()

        assert result is True

    def test_reconnect_success_on_second_attempt(self):
        """第二次重连成功返回 True。"""
        runner = _make_suite_runner()

        call_count = [0]

        def mock_run(cmd, **kwargs):
            call_count[0] += 1
            mock_result = MagicMock()
            # First attempt: reconnect ok, verify fails
            # Second attempt: reconnect ok, verify ok
            if call_count[0] == 2:  # first verify
                mock_result.returncode = 1
            else:
                mock_result.returncode = 0
            return mock_result

        with patch("autoglm_test.runner.subprocess") as mock_subprocess:
            mock_subprocess.run.side_effect = mock_run
            with patch("autoglm_test.runner.time.sleep"):
                result = runner._reconnect_device()

        assert result is True

    def test_reconnect_all_attempts_fail(self):
        """所有重连尝试失败返回 False。"""
        runner = _make_suite_runner()

        with patch("autoglm_test.runner.subprocess") as mock_subprocess:
            # All verify calls fail
            mock_result = MagicMock()
            mock_result.returncode = 1
            mock_subprocess.run.return_value = mock_result
            with patch("autoglm_test.runner.time.sleep"):
                result = runner._reconnect_device()

        assert result is False

    def test_reconnect_uses_device_id_when_configured(self):
        """配置了 device_id 时使用 -s 参数。"""
        config = RunnerConfig(
            output_dir="test_results",
            device_id="emulator-5554",
        )
        runner = TestRunner(
            config=config,
            agent=_make_agent(),
            screenshot_manager=_make_screenshot_manager(),
        )

        with patch("autoglm_test.runner.subprocess") as mock_subprocess:
            mock_subprocess.run.return_value = MagicMock(returncode=0)
            runner._reconnect_device()

        # Check that the first call used -s device_id
        first_call = mock_subprocess.run.call_args_list[0]
        cmd = first_call[0][0]
        assert "-s" in cmd
        assert "emulator-5554" in cmd


# ---------------------------------------------------------------------------
# 用例级 timeout 测试（case.timeout）
# ---------------------------------------------------------------------------


class _SlowAgent:
    """每次 run 睡 sleep_seconds 秒，便于触发用例级超时。"""

    def __init__(self, sleep_seconds: float) -> None:
        self._sleep = sleep_seconds
        self.step_count = 0
        self.run_calls = 0

    def run(self, action: str) -> str:
        self.run_calls += 1
        time.sleep(self._sleep)
        self.step_count += 1
        return f"done: {action}"

    def reset(self) -> None:
        self.step_count = 0


def _make_timeout_case(step_count: int, step_timeout: int, case_timeout: int) -> TestCase:
    steps = [
        TestStep(action=f"step-{i}", timeout=step_timeout, screenshot_after=False)
        for i in range(step_count)
    ]
    return TestCase(
        id="CASE-TIMEOUT",
        name="case-timeout-test",
        steps=steps,
        timeout=case_timeout,
    )


# 同上：靠真实 sleep 撑过 case.timeout
@pytest.mark.real_sleep
def test_case_timeout_skips_remaining_steps(tmp_path):
    """每步 1.2s，case.timeout=1s，第 1 步跑完就超时，剩余 2 步 SKIPPED。"""
    agent = _SlowAgent(sleep_seconds=1.2)
    config = RunnerConfig(
        output_dir=str(tmp_path),
        max_retries=0,
    )
    runner = TestRunner(
        config=config,
        agent=agent,
        assertion_checker=None,
        screenshot_manager=None,
        screen_record_manager=None,
    )

    case = _make_timeout_case(step_count=3, step_timeout=30, case_timeout=1)
    result = runner.run_case(case)

    assert result.status == CaseStatus.ERROR
    assert len(result.step_results) == 3
    assert result.step_results[0].status == StepStatus.PASSED
    skipped = [r for r in result.step_results if r.status == StepStatus.SKIPPED]
    assert len(skipped) == 2
    for sr in skipped:
        assert "用例超时" in (sr.error_message or "")
    # agent.run 不应被剩余步骤调用
    assert agent.run_calls == 1


def test_case_timeout_not_triggered_when_within_budget(tmp_path):
    """2 步每步 0.2s，case.timeout=5s，应全部通过。"""
    agent = _SlowAgent(sleep_seconds=0.2)
    config = RunnerConfig(
        output_dir=str(tmp_path),
        max_retries=0,
    )
    runner = TestRunner(
        config=config,
        agent=agent,
        assertion_checker=None,
        screenshot_manager=None,
        screen_record_manager=None,
    )

    case = _make_timeout_case(step_count=2, step_timeout=30, case_timeout=5)
    result = runner.run_case(case)

    assert result.status == CaseStatus.PASSED
    assert len(result.step_results) == 2
    assert all(r.status == StepStatus.PASSED for r in result.step_results)
    assert agent.run_calls == 2


# ---------------------------------------------------------------------------
# @adb: 快捷指令测试
# ---------------------------------------------------------------------------


class TestAgentUnavailable:
    """未安装 Open-AutoGLM（agent=None）时不应崩在空指针上。

    背景：__main__ 在 Open-AutoGLM import 失败时以 agent=None 构造 runner，
    此时只有 @adb: 直通步骤可跑。历史上重试分支裸调 self.agent.reset()，
    把「缺依赖」报成 'NoneType' object has no attribute 'reset'。
    """

    def _runner_without_agent(self, tmp_path, max_retries=1):
        config = RunnerConfig(
            output_dir=str(tmp_path), max_retries=max_retries, device_id="dev1"
        )
        return TestRunner(
            config=config,
            agent=None,
            assertion_checker=None,
            screenshot_manager=None,
            screen_record_manager=None,
        )

    def test_natural_language_step_gives_actionable_error(self, tmp_path):
        """自然语言步骤应报「未安装 Open-AutoGLM」，而不是 AttributeError。"""
        runner = self._runner_without_agent(tmp_path)
        step = TestStep(action="点击搜索框", timeout=5, screenshot_after=False)

        result = runner._execute_step(step)

        assert result.status in (StepStatus.FAILED, StepStatus.ERROR)
        msg = result.error_message or ""
        assert "Open-AutoGLM" in msg, f"错误信息应点明缺失依赖，实际: {msg}"
        assert "NoneType" not in msg, f"不应暴露空指针异常，实际: {msg}"

    def test_retry_skipped_without_agent(self, tmp_path, monkeypatch):
        """agent=None 且用例失败时，重试应被跳过且不抛 AttributeError。"""
        import autoglm_test.runner as runner_module
        monkeypatch.setattr(runner_module.time, "sleep", lambda s: None)

        runner = self._runner_without_agent(tmp_path, max_retries=2)
        case = TestCase(
            id="NO-AGENT",
            name="no-agent-case",
            steps=[TestStep(action="点击搜索框", timeout=5, screenshot_after=False)],
            timeout=30,
        )

        # 不应抛异常（历史上这里是 'NoneType' object has no attribute 'reset'）
        result = runner.run_case(case)

        assert result.status in (CaseStatus.FAILED, CaseStatus.ERROR)
        err = " ".join(
            (s.error_message or "") for s in (result.step_results or [])
        )
        assert "reset" not in err, f"不应因 agent.reset() 崩溃，实际: {err}"
        assert "Open-AutoGLM" in err, f"应点明缺失依赖，实际: {err}"

    def test_adb_step_still_runs_without_agent(self, tmp_path, monkeypatch):
        """agent=None 时 @adb: 直通步骤仍应可执行（这是该模式的唯一可用能力）。"""
        import autoglm_test.runner as runner_module

        class _Completed:
            returncode = 0
            stdout = ""
            stderr = ""

        cmds: list[list[str]] = []
        monkeypatch.setattr(
            runner_module.subprocess, "run",
            lambda cmd, **kw: (cmds.append(list(cmd)), _Completed())[1],
        )
        monkeypatch.setattr(runner_module.time, "sleep", lambda s: None)

        runner = self._runner_without_agent(tmp_path)
        step = TestStep(action="@adb:home", timeout=5, screenshot_after=False)

        result = runner._execute_step(step)

        assert result.status == StepStatus.PASSED
        assert any("keyevent" in c for c in cmds), "@adb:home 应仍然下发 keyevent"


class TestSubprocessEncoding:
    """adb 调用必须显式 utf-8 解码。

    中文 Windows 上 text=True 默认按 GBK 解码，adb 输出含非 GBK 字节时会抛
    UnicodeDecodeError，且异常发生在 subprocess 读取线程里，堆栈看不出与 adb 有关。
    """

    def test_adb_run_passes_utf8_encoding(self, tmp_path, monkeypatch):
        import autoglm_test.runner as runner_module

        seen: dict = {}

        class _Completed:
            returncode = 0
            stdout = ""
            stderr = ""

        def _fake_run(cmd, **kwargs):
            seen.update(kwargs)
            return _Completed()

        monkeypatch.setattr(runner_module.subprocess, "run", _fake_run)
        monkeypatch.setattr(runner_module.time, "sleep", lambda s: None)

        config = RunnerConfig(output_dir=str(tmp_path), device_id="dev1", max_retries=0)
        runner = TestRunner(
            config=config, agent=_make_agent(), assertion_checker=None,
            screenshot_manager=None, screen_record_manager=None,
        )
        runner._adb_run(["shell", "echo", "ok"], 10, "@adb:test")

        assert seen.get("encoding") == "utf-8", (
            "adb 调用必须显式 encoding='utf-8'，否则中文 Windows 会用 GBK 解码"
        )
        assert seen.get("errors") == "replace", (
            "应带 errors='replace'，个别不可解码字节不该中断整个用例"
        )

    def test_adb_run_survives_non_gbk_bytes(self, tmp_path, monkeypatch):
        """adb 输出含非 GBK 字节时不应抛 UnicodeDecodeError。"""
        import autoglm_test.runner as runner_module

        class _Completed:
            returncode = 0
            # 用 utf-8 才能表示的字符（GBK 下会解码失败的典型场景）
            stdout = "设备正常 \u2713 \U0001f4f1"
            stderr = ""

        monkeypatch.setattr(
            runner_module.subprocess, "run", lambda cmd, **kw: _Completed()
        )
        monkeypatch.setattr(runner_module.time, "sleep", lambda s: None)

        config = RunnerConfig(output_dir=str(tmp_path), device_id="dev1", max_retries=0)
        runner = TestRunner(
            config=config, agent=_make_agent(), assertion_checker=None,
            screenshot_manager=None, screen_record_manager=None,
        )

        out = runner._adb_run(["shell", "getprop"], 10, "@adb:test")
        assert "设备正常" in out


class _RecordingAgent:
    """记录 run 调用次数的 Agent，用于验证 @adb 指令没走它。"""

    def __init__(self) -> None:
        self.step_count = 0
        self.run_calls: list[str] = []

    def run(self, action: str) -> str:
        self.run_calls.append(action)
        self.step_count += 1
        return "done"

    def reset(self) -> None:
        self.step_count = 0


def test_adb_shortcut_home_bypasses_agent(tmp_path, monkeypatch):
    """@adb:home 应通过 subprocess.run 发 keyevent，不调用 agent.run。"""
    agent = _RecordingAgent()
    config = RunnerConfig(
        output_dir=str(tmp_path),
        device_id="10.0.0.1:6520",
        max_retries=0,
    )
    runner = TestRunner(
        config=config,
        agent=agent,
        assertion_checker=None,
        screenshot_manager=None,
        screen_record_manager=None,
    )

    captured: dict[str, list] = {"cmds": []}

    class _Completed:
        returncode = 0
        stdout = ""
        stderr = ""

    def _fake_run(cmd, **kwargs):
        captured["cmds"].append(list(cmd))
        return _Completed()

    import autoglm_test.runner as runner_module
    monkeypatch.setattr(runner_module.subprocess, "run", _fake_run)

    case = TestCase(
        id="ADB-HOME",
        name="adb-home-test",
        steps=[
            TestStep(action="@adb:home", timeout=5, screenshot_after=False),
        ],
        timeout=30,
    )
    result = runner.run_case(case)

    assert result.status == CaseStatus.PASSED
    assert agent.run_calls == []  # Agent 未被调用
    # 在所有 subprocess 调用里应能找到我们发的 keyevent
    expected = [
        "adb", "-s", "10.0.0.1:6520", "shell", "input", "keyevent", "KEYCODE_HOME"
    ]
    assert expected in captured["cmds"], captured["cmds"]


def test_adb_shortcut_volume_up_sends_keyevent(tmp_path, monkeypatch):
    """@adb:volume_up 应通过 subprocess.run 发 KEYCODE_VOLUME_UP，不调用 agent.run。

    物理音量键不是触摸事件、录制抓不到，必须走 @adb 直通（project-rules §6）。
    """
    agent = _RecordingAgent()
    config = RunnerConfig(
        output_dir=str(tmp_path),
        device_id="10.0.0.1:6520",
        max_retries=0,
    )
    runner = TestRunner(
        config=config,
        agent=agent,
        assertion_checker=None,
        screenshot_manager=None,
        screen_record_manager=None,
    )

    captured: dict[str, list] = {"cmds": []}

    class _Completed:
        returncode = 0
        stdout = ""
        stderr = ""

    def _fake_run(cmd, **kwargs):
        captured["cmds"].append(list(cmd))
        return _Completed()

    import autoglm_test.runner as runner_module
    monkeypatch.setattr(runner_module.subprocess, "run", _fake_run)

    case = TestCase(
        id="ADB-VOLUP",
        name="adb-volume-up-test",
        steps=[
            TestStep(action="@adb:volume_up", timeout=5, screenshot_after=False),
            TestStep(action="@adb:volume_down", timeout=5, screenshot_after=False),
        ],
        timeout=30,
    )
    result = runner.run_case(case)

    assert result.status == CaseStatus.PASSED
    assert agent.run_calls == []  # Agent 未被调用
    up = ["adb", "-s", "10.0.0.1:6520", "shell", "input", "keyevent", "KEYCODE_VOLUME_UP"]
    down = ["adb", "-s", "10.0.0.1:6520", "shell", "input", "keyevent", "KEYCODE_VOLUME_DOWN"]
    assert up in captured["cmds"], captured["cmds"]
    assert down in captured["cmds"], captured["cmds"]


def test_adb_shortcut_recent_sends_app_switch(tmp_path, monkeypatch):
    """@adb:recent 应发 KEYCODE_APP_SWITCH 进多任务，不调用 agent.run。

    回归背景：手势导航下进多任务需要「底部上滑**并停顿**」，AI 的 swipe 抓不住
    "停顿"这个时序，实测两条用例卡到超时（373s / 293s）判 error，截图显示
    始终停在桌面。APP_SWITCH 是系统级 recent 键，与导航模式无关，确定性打开。
    """
    agent = _RecordingAgent()
    config = RunnerConfig(
        output_dir=str(tmp_path),
        device_id="10.0.0.1:6520",
        max_retries=0,
    )
    runner = TestRunner(
        config=config,
        agent=agent,
        assertion_checker=None,
        screenshot_manager=None,
        screen_record_manager=None,
    )

    captured: dict[str, list] = {"cmds": []}

    class _Completed:
        returncode = 0
        stdout = ""
        stderr = ""

    def _fake_run(cmd, **kwargs):
        captured["cmds"].append(list(cmd))
        return _Completed()

    import autoglm_test.runner as runner_module
    monkeypatch.setattr(runner_module.subprocess, "run", _fake_run)

    case = TestCase(
        id="ADB-RECENT",
        name="adb-recent-test",
        steps=[TestStep(action="@adb:recent", timeout=5, screenshot_after=False)],
        timeout=30,
    )
    result = runner.run_case(case)

    assert result.status == CaseStatus.PASSED
    assert agent.run_calls == []  # Agent 未被调用（否则又要靠 AI 划屏）
    expected = [
        "adb", "-s", "10.0.0.1:6520",
        "shell", "input", "keyevent", "KEYCODE_APP_SWITCH",
    ]
    assert expected in captured["cmds"], captured["cmds"]


def test_adb_shortcut_unknown_command_fails_step(tmp_path):
    """未支持的 @adb 指令应让该步骤进入 ERROR，而不是静默通过。"""
    agent = _RecordingAgent()
    config = RunnerConfig(
        output_dir=str(tmp_path),
        max_retries=0,
    )
    runner = TestRunner(
        config=config,
        agent=agent,
        assertion_checker=None,
        screenshot_manager=None,
        screen_record_manager=None,
    )

    case = TestCase(
        id="ADB-UNKNOWN",
        name="adb-unknown-test",
        steps=[
            TestStep(action="@adb:nuke", timeout=5, screenshot_after=False),
        ],
        timeout=30,
    )
    result = runner.run_case(case)

    assert result.status == CaseStatus.ERROR
    assert result.step_results[0].status == StepStatus.ERROR
    assert agent.run_calls == []


def test_adb_shortcut_rotate_landscape_runs_settings(tmp_path, monkeypatch):
    """@adb:rotate_landscape 应下发 accelerometer_rotation 0 + user_rotation 1，不调用 agent。"""
    agent = _RecordingAgent()
    config = RunnerConfig(
        output_dir=str(tmp_path),
        device_id="10.0.0.1:6520",
        max_retries=0,
    )
    runner = TestRunner(
        config=config,
        agent=agent,
        assertion_checker=None,
        screenshot_manager=None,
        screen_record_manager=None,
    )

    captured: dict[str, list] = {"cmds": []}

    class _Completed:
        returncode = 0
        stdout = ""
        stderr = ""

    def _fake_run(cmd, **kwargs):
        captured["cmds"].append(list(cmd))
        return _Completed()

    import autoglm_test.runner as runner_module
    monkeypatch.setattr(runner_module.subprocess, "run", _fake_run)

    case = TestCase(
        id="ADB-ROT-L",
        name="adb-rotate-landscape-test",
        steps=[
            TestStep(action="@adb:rotate_landscape", timeout=5, screenshot_after=False),
        ],
        timeout=30,
    )
    result = runner.run_case(case)

    assert result.status == CaseStatus.PASSED
    assert agent.run_calls == []
    base = ["adb", "-s", "10.0.0.1:6520", "shell"]
    assert base + ["settings", "put", "system", "accelerometer_rotation", "0"] in captured["cmds"]
    assert base + ["settings", "put", "system", "user_rotation", "1"] in captured["cmds"]


def test_adb_shortcut_rotate_portrait_runs_settings(tmp_path, monkeypatch):
    """@adb:rotate_portrait 应下发 user_rotation 0。"""
    agent = _RecordingAgent()
    config = RunnerConfig(output_dir=str(tmp_path), device_id="dev1", max_retries=0)
    runner = TestRunner(
        config=config, agent=agent, assertion_checker=None,
        screenshot_manager=None, screen_record_manager=None,
    )
    captured: dict[str, list] = {"cmds": []}

    class _Completed:
        returncode = 0
        stdout = ""
        stderr = ""

    import autoglm_test.runner as runner_module
    monkeypatch.setattr(runner_module.subprocess, "run",
                        lambda cmd, **kw: captured["cmds"].append(list(cmd)) or _Completed())

    case = TestCase(
        id="ADB-ROT-P",
        name="adb-rotate-portrait-test",
        steps=[TestStep(action="@adb:rotate_portrait", timeout=5, screenshot_after=False)],
        timeout=30,
    )
    result = runner.run_case(case)

    assert result.status == CaseStatus.PASSED
    assert ["adb", "-s", "dev1", "shell", "settings", "put", "system", "user_rotation", "0"] in captured["cmds"]


def test_adb_shortcut_sound_settings_starts_intent(tmp_path, monkeypatch):
    """@adb:sound_settings 应通过 am start 打开系统声音设置页，不调用 agent。"""
    agent = _RecordingAgent()
    config = RunnerConfig(output_dir=str(tmp_path), device_id="dev-snd", max_retries=0)
    runner = TestRunner(
        config=config, agent=agent, assertion_checker=None,
        screenshot_manager=None, screen_record_manager=None,
    )
    captured: dict[str, list] = {"cmds": []}

    class _Completed:
        returncode = 0
        stdout = ""
        stderr = ""

    import autoglm_test.runner as runner_module
    monkeypatch.setattr(runner_module.subprocess, "run",
                        lambda cmd, **kw: captured["cmds"].append(list(cmd)) or _Completed())

    case = TestCase(
        id="ADB-SND",
        name="adb-sound-settings-test",
        steps=[TestStep(action="@adb:sound_settings", timeout=5, screenshot_after=False)],
        timeout=30,
    )
    result = runner.run_case(case)

    assert result.status == CaseStatus.PASSED
    assert agent.run_calls == []
    assert ["adb", "-s", "dev-snd", "shell", "am", "start", "-a",
            "android.settings.SOUND_SETTINGS"] in captured["cmds"]


def test_adb_shortcut_settings_starts_intent(tmp_path, monkeypatch):
    """@adb:settings 应通过 am start 打开系统设置主页，不调用 agent。"""
    agent = _RecordingAgent()
    config = RunnerConfig(output_dir=str(tmp_path), device_id="dev-set", max_retries=0)
    runner = TestRunner(
        config=config, agent=agent, assertion_checker=None,
        screenshot_manager=None, screen_record_manager=None,
    )
    captured: dict[str, list] = {"cmds": []}

    class _Completed:
        returncode = 0
        stdout = ""
        stderr = ""

    import autoglm_test.runner as runner_module
    monkeypatch.setattr(runner_module.subprocess, "run",
                        lambda cmd, **kw: captured["cmds"].append(list(cmd)) or _Completed())

    case = TestCase(
        id="ADB-SET",
        name="adb-settings-test",
        steps=[TestStep(action="@adb:settings", timeout=5, screenshot_after=False)],
        timeout=30,
    )
    result = runner.run_case(case)

    assert result.status == CaseStatus.PASSED
    assert agent.run_calls == []
    assert ["adb", "-s", "dev-set", "shell", "am", "start", "-a",
            "android.settings.SETTINGS"] in captured["cmds"]


def test_adb_shortcut_edit_mode_longpress_blank_area(tmp_path, monkeypatch):
    """@adb:edit_mode 应先读 wm size，再在顶部空白带(x居中, y≈18%)长按进编辑模式，不调用 agent。"""
    agent = _RecordingAgent()
    config = RunnerConfig(output_dir=str(tmp_path), device_id="dev1", max_retries=0)
    runner = TestRunner(
        config=config, agent=agent, assertion_checker=None,
        screenshot_manager=None, screen_record_manager=None,
    )
    captured: dict[str, list] = {"cmds": []}

    class _Completed:
        returncode = 0
        # 模拟 `adb shell wm size` 输出 1208x2644
        stdout = "Physical size: 1208x2644"
        stderr = ""

    def _fake_run(cmd, **kwargs):
        captured["cmds"].append(list(cmd))
        return _Completed()

    import autoglm_test.runner as runner_module
    monkeypatch.setattr(runner_module.subprocess, "run", _fake_run)

    case = TestCase(
        id="ADB-EDIT",
        name="adb-edit-mode-test",
        steps=[TestStep(action="@adb:edit_mode", timeout=5, screenshot_after=False)],
        timeout=30,
    )
    result = runner.run_case(case)

    assert result.status == CaseStatus.PASSED
    assert agent.run_calls == []
    # 应读取分辨率
    assert ["adb", "-s", "dev1", "shell", "wm", "size"] in captured["cmds"]
    # 应在 x=604(1208//2), y=475(2644*0.18) 处同点长按 800ms
    expected_x = str(1208 // 2)
    expected_y = str(int(2644 * 0.18))
    assert [
        "adb", "-s", "dev1", "shell", "input", "swipe",
        expected_x, expected_y, expected_x, expected_y, "800",
    ] in captured["cmds"]


def _run_swipe_up_home_case(tmp_path, monkeypatch, *, size_stdout="Physical size: 1208x2644"):
    """跑一条只含 @adb:swipe_up_home 的用例，返回 (result, agent, 执行过的 adb 命令列表)。"""
    agent = _RecordingAgent()
    config = RunnerConfig(output_dir=str(tmp_path), device_id="dev1", max_retries=0)
    runner = TestRunner(
        config=config, agent=agent, assertion_checker=None,
        screenshot_manager=None, screen_record_manager=None,
    )
    captured: dict[str, list] = {"cmds": []}

    class _Completed:
        returncode = 0
        stdout = size_stdout
        stderr = ""

    def _fake_run(cmd, **kwargs):
        captured["cmds"].append(list(cmd))
        return _Completed()

    import autoglm_test.runner as runner_module
    monkeypatch.setattr(runner_module.subprocess, "run", _fake_run)
    monkeypatch.setattr(runner_module.time, "sleep", lambda s: None)

    case = TestCase(
        id="ADB-SWIPEUP",
        name="adb-swipe-up-home-test",
        steps=[TestStep(action="@adb:swipe_up_home", timeout=5, screenshot_after=False)],
        timeout=30,
    )
    result = runner.run_case(case)
    return result, agent, captured["cmds"]


def test_adb_shortcut_swipe_up_home_from_bottom_edge(tmp_path, monkeypatch):
    """@adb:swipe_up_home 应从屏幕最下沿上滑回桌面，不调用 agent。

    手势导航的上滑必须紧贴屏底起手（实测起点须在屏高 99% 以内），
    AI Agent 把"屏幕底部"理解偏上就滑不动，甚至改用 Back 键假装完成。
    """
    result, agent, cmds = _run_swipe_up_home_case(tmp_path, monkeypatch)

    assert result.status == CaseStatus.PASSED
    assert agent.run_calls == []
    # 应读取分辨率（分辨率无关）
    assert ["adb", "-s", "dev1", "shell", "wm", "size"] in cmds
    # x 居中=604, 起点 y=int(2644*0.995)=2630（紧贴下沿）, 终点 y=int(2644*0.45)=1189
    assert [
        "adb", "-s", "dev1", "shell", "input", "swipe",
        "604", "2630", "604", "1189", "200",
    ] in cmds


def test_adb_shortcut_swipe_up_home_start_y_clamped_within_screen(tmp_path, monkeypatch):
    """起点比例贴近 1 时，y 应 clamp 到 height-1，不越界到屏幕外。

    _env_float 只接受 (0,1) 开区间，故用 0.9999 —— 它 int() 后正好等于 height，
    必须被 clamp 成 height-1，否则 input swipe 的 y 落在屏幕外。
    """
    monkeypatch.setenv("AUTOGLM_SWIPE_UP_HOME_START_Y_RATIO", "0.9999")
    result, _agent, cmds = _run_swipe_up_home_case(tmp_path, monkeypatch)

    assert result.status == CaseStatus.PASSED
    swipes = [c for c in cmds if "swipe" in c]
    assert swipes, "应执行 swipe"
    # 命令形如 [adb, -s, dev1, shell, input, swipe, x, y1, x, y2, dur]
    # 起点 y(索引 7) 必须是 2643 (=2644-1)，不能是 2644
    assert swipes[0][7] == "2643"


def test_adb_shortcut_swipe_up_home_env_override(tmp_path, monkeypatch):
    """环境变量可覆盖 @adb:swipe_up_home 的起终点比例与时长。"""
    monkeypatch.setenv("AUTOGLM_SWIPE_UP_HOME_START_Y_RATIO", "0.98")
    monkeypatch.setenv("AUTOGLM_SWIPE_UP_HOME_END_Y_RATIO", "0.30")
    monkeypatch.setenv("AUTOGLM_SWIPE_UP_HOME_DURATION_MS", "350")
    result, _agent, cmds = _run_swipe_up_home_case(tmp_path, monkeypatch)

    assert result.status == CaseStatus.PASSED
    assert [
        "adb", "-s", "dev1", "shell", "input", "swipe",
        "604", str(int(2644 * 0.98)), "604", str(int(2644 * 0.30)), "350",
    ] in cmds


def test_adb_shortcut_swipe_up_home_falls_back_on_unparsable_size(tmp_path, monkeypatch):
    """wm size 无法解析时，@adb:swipe_up_home 应回退默认分辨率 1080x2400。"""
    result, _agent, cmds = _run_swipe_up_home_case(
        tmp_path, monkeypatch, size_stdout="garbage output"
    )

    assert result.status == CaseStatus.PASSED
    # 回退 1080x2400: x=540, 起点 y=int(2400*0.995)=2388, 终点 y=1080
    assert [
        "adb", "-s", "dev1", "shell", "input", "swipe",
        "540", "2388", "540", "1080", "200",
    ] in cmds


def test_adb_shortcut_swipe_up_home_aliases(tmp_path, monkeypatch):
    """gesture_home / swipe_home 应与 swipe_up_home 等价。"""
    for alias in ("gesture_home", "swipe_home", "SWIPE_UP_HOME"):
        agent = _RecordingAgent()
        config = RunnerConfig(output_dir=str(tmp_path), device_id="dev1", max_retries=0)
        runner = TestRunner(
            config=config, agent=agent, assertion_checker=None,
            screenshot_manager=None, screen_record_manager=None,
        )
        cmds: list[list[str]] = []

        class _Completed:
            returncode = 0
            stdout = "Physical size: 1208x2644"
            stderr = ""

        import autoglm_test.runner as runner_module
        monkeypatch.setattr(
            runner_module.subprocess, "run",
            lambda cmd, **kw: (cmds.append(list(cmd)), _Completed())[1],
        )
        monkeypatch.setattr(runner_module.time, "sleep", lambda s: None)

        case = TestCase(
            id=f"ADB-ALIAS-{alias}",
            name="alias-test",
            steps=[TestStep(action=f"@adb:{alias}", timeout=5, screenshot_after=False)],
            timeout=30,
        )
        result = runner.run_case(case)
        assert result.status == CaseStatus.PASSED, f"别名 {alias} 应被支持"
        assert agent.run_calls == [], f"别名 {alias} 不应调用 agent"
        assert any("swipe" in c for c in cmds), f"别名 {alias} 应执行 swipe"


def test_adb_shortcut_edit_mode_falls_back_on_unparsable_size(tmp_path, monkeypatch):
    """wm size 无法解析时，@adb:edit_mode 应回退默认分辨率 1080x2400 并仍长按。"""
    agent = _RecordingAgent()
    config = RunnerConfig(output_dir=str(tmp_path), device_id="dev1", max_retries=0)
    runner = TestRunner(
        config=config, agent=agent, assertion_checker=None,
        screenshot_manager=None, screen_record_manager=None,
    )
    captured: dict[str, list] = {"cmds": []}

    class _Completed:
        returncode = 0
        stdout = "garbage output without size"
        stderr = ""

    def _fake_run(cmd, **kwargs):
        captured["cmds"].append(list(cmd))
        return _Completed()

    import autoglm_test.runner as runner_module
    monkeypatch.setattr(runner_module.subprocess, "run", _fake_run)

    case = TestCase(
        id="ADB-EDIT-FB",
        name="adb-edit-mode-fallback-test",
        steps=[TestStep(action="@adb:edit_mode", timeout=5, screenshot_after=False)],
        timeout=30,
    )
    result = runner.run_case(case)

    assert result.status == CaseStatus.PASSED
    expected_x = str(1080 // 2)
    expected_y = str(int(2400 * 0.18))
    assert [
        "adb", "-s", "dev1", "shell", "input", "swipe",
        expected_x, expected_y, expected_x, expected_y, "800",
    ] in captured["cmds"]


def test_adb_shortcut_edit_mode_env_override_landing_point(tmp_path, monkeypatch):
    """环境变量可覆盖 @adb:edit_mode 长按落点比例与时长(适配顶部有卡片的机型)。"""
    agent = _RecordingAgent()
    config = RunnerConfig(output_dir=str(tmp_path), device_id="dev1", max_retries=0)
    runner = TestRunner(
        config=config, agent=agent, assertion_checker=None,
        screenshot_manager=None, screen_record_manager=None,
    )
    captured: dict[str, list] = {"cmds": []}

    class _Completed:
        returncode = 0
        stdout = "Physical size: 1208x2644"
        stderr = ""

    def _fake_run(cmd, **kwargs):
        captured["cmds"].append(list(cmd))
        return _Completed()

    import autoglm_test.runner as runner_module
    monkeypatch.setattr(runner_module.subprocess, "run", _fake_run)
    # 顶部有智能建议卡片：把落点下移到 45% 高度、x 偏左到 30%，长按延长到 1000ms
    monkeypatch.setenv("AUTOGLM_EDIT_MODE_X_RATIO", "0.3")
    monkeypatch.setenv("AUTOGLM_EDIT_MODE_Y_RATIO", "0.45")
    monkeypatch.setenv("AUTOGLM_EDIT_MODE_LONGPRESS_MS", "1000")

    case = TestCase(
        id="ADB-EDIT-ENV",
        name="adb-edit-mode-env-override",
        steps=[TestStep(action="@adb:edit_mode", timeout=5, screenshot_after=False)],
        timeout=30,
    )
    result = runner.run_case(case)

    assert result.status == CaseStatus.PASSED
    expected_x = str(int(1208 * 0.3))
    expected_y = str(int(2644 * 0.45))
    assert [
        "adb", "-s", "dev1", "shell", "input", "swipe",
        expected_x, expected_y, expected_x, expected_y, "1000",
    ] in captured["cmds"]


def test_adb_shortcut_edit_mode_env_invalid_falls_back_to_default(tmp_path, monkeypatch):
    """环境变量非法/越界时，@adb:edit_mode 应回退默认落点(0.5/0.18)与时长(800)。"""
    agent = _RecordingAgent()
    config = RunnerConfig(output_dir=str(tmp_path), device_id="dev1", max_retries=0)
    runner = TestRunner(
        config=config, agent=agent, assertion_checker=None,
        screenshot_manager=None, screen_record_manager=None,
    )
    captured: dict[str, list] = {"cmds": []}

    class _Completed:
        returncode = 0
        stdout = "Physical size: 1208x2644"
        stderr = ""

    def _fake_run(cmd, **kwargs):
        captured["cmds"].append(list(cmd))
        return _Completed()

    import autoglm_test.runner as runner_module
    monkeypatch.setattr(runner_module.subprocess, "run", _fake_run)
    # 越界(>=1)、非数字、非正整数 → 全部回退默认
    monkeypatch.setenv("AUTOGLM_EDIT_MODE_X_RATIO", "1.5")
    monkeypatch.setenv("AUTOGLM_EDIT_MODE_Y_RATIO", "abc")
    monkeypatch.setenv("AUTOGLM_EDIT_MODE_LONGPRESS_MS", "0")

    case = TestCase(
        id="ADB-EDIT-ENV-BAD",
        name="adb-edit-mode-env-invalid",
        steps=[TestStep(action="@adb:edit_mode", timeout=5, screenshot_after=False)],
        timeout=30,
    )
    result = runner.run_case(case)

    assert result.status == CaseStatus.PASSED
    expected_x = str(int(1208 * 0.5))
    expected_y = str(int(2644 * 0.18))
    assert [
        "adb", "-s", "dev1", "shell", "input", "swipe",
        expected_x, expected_y, expected_x, expected_y, "800",
    ] in captured["cmds"]


def test_adb_shortcut_edit_mode_auto_blank_avoids_top_card(tmp_path, monkeypatch):
    """@adb:edit_mode 默认启用自动识别：dump 出顶部智能建议卡片后，长按点应避开卡片。"""
    agent = _RecordingAgent()
    config = RunnerConfig(output_dir=str(tmp_path), device_id="dev1", max_retries=0)
    runner = TestRunner(
        config=config, agent=agent, assertion_checker=None,
        screenshot_manager=None, screen_record_manager=None,
    )
    captured: dict[str, list] = {"cmds": []}

    # 顶部 (0,150)-(1080,720) 一整片是智能建议卡片，默认 y=18%(=425) 会压在上面
    dump_xml = (
        '<?xml version="1.0"?><hierarchy>'
        '<node bounds="[0,0][1080,2364]">'
        '<node bounds="[0,150][1080,720]" text="AI Suggestions"/>'
        '</node></hierarchy>'
    )

    def _fake_run(cmd, **kwargs):
        captured["cmds"].append(list(cmd))
        out = ""
        if "size" in cmd:
            out = "Physical size: 1080x2364"
        elif any("uiautomator dump" in str(a) for a in cmd):
            out = dump_xml
        m = type("C", (), {"returncode": 0, "stdout": out, "stderr": ""})
        return m()

    import autoglm_test.runner as runner_module
    monkeypatch.setattr(runner_module.subprocess, "run", _fake_run)

    case = TestCase(
        id="ADB-EDIT-AUTO",
        name="adb-edit-mode-auto-blank",
        steps=[TestStep(action="@adb:edit_mode", timeout=5, screenshot_after=False)],
        timeout=30,
    )
    result = runner.run_case(case)

    assert result.status == CaseStatus.PASSED
    # 找到 swipe 命令，校验落点不在卡片矩形内
    swipes = [c for c in captured["cmds"] if "swipe" in c]
    assert len(swipes) == 1
    sx, sy = int(swipes[0][6]), int(swipes[0][7])
    # 落点不应落在卡片 (0,150)-(1080,720) 内
    assert not (0 <= sx <= 1080 and 150 <= sy <= 720), f"落点 ({sx},{sy}) 压在卡片上"


def test_adb_shortcut_edit_mode_auto_blank_disabled_by_env(tmp_path, monkeypatch):
    """关闭自动识别(AUTO_BLANK=0)时，即使能 dump 也直接用固定比例落点，不调用 dump。"""
    agent = _RecordingAgent()
    config = RunnerConfig(output_dir=str(tmp_path), device_id="dev1", max_retries=0)
    runner = TestRunner(
        config=config, agent=agent, assertion_checker=None,
        screenshot_manager=None, screen_record_manager=None,
    )
    captured: dict[str, list] = {"cmds": []}

    def _fake_run(cmd, **kwargs):
        captured["cmds"].append(list(cmd))
        out = "Physical size: 1080x2364" if "size" in cmd else ""
        m = type("C", (), {"returncode": 0, "stdout": out, "stderr": ""})
        return m()

    import autoglm_test.runner as runner_module
    monkeypatch.setattr(runner_module.subprocess, "run", _fake_run)
    monkeypatch.setenv("AUTOGLM_EDIT_MODE_AUTO_BLANK", "0")

    case = TestCase(
        id="ADB-EDIT-NOAUTO",
        name="adb-edit-mode-no-auto",
        steps=[TestStep(action="@adb:edit_mode", timeout=5, screenshot_after=False)],
        timeout=30,
    )
    result = runner.run_case(case)

    assert result.status == CaseStatus.PASSED
    # 不应为"找桌面空白点"调用 uiautomator dump。
    # 只断言**编辑模式那次** dump（按其专用临时文件名判定）：用例前归位的弹窗清理
    # 也会 dump（用 _POPUP_DUMP_REMOTE），那是另一项能力，不能用"完全没有 dump"
    # 来断言，否则无关功能一上线就会把这条测试误判成回归。
    assert not any(
        any(runner_module._EDIT_MODE_DUMP_REMOTE in str(a) for a in c)
        for c in captured["cmds"]
    )
    # 用固定比例落点 x=540 y=425
    expected_x = str(int(1080 * 0.5))
    expected_y = str(int(2364 * 0.18))
    assert [
        "adb", "-s", "dev1", "shell", "input", "swipe",
        expected_x, expected_y, expected_x, expected_y, "800",
    ] in captured["cmds"]


def test_adb_shortcut_reboot_waits_boot_completed(tmp_path, monkeypatch):
    """@adb:reboot 应下发 reboot + wait-for-device，并轮询 sys.boot_completed。"""
    agent = _RecordingAgent()
    config = RunnerConfig(output_dir=str(tmp_path), device_id="dev1", max_retries=0)
    runner = TestRunner(
        config=config, agent=agent, assertion_checker=None,
        screenshot_manager=None, screen_record_manager=None,
    )
    captured: dict[str, list] = {"cmds": []}

    class _Completed:
        returncode = 0
        stdout = "1"  # getprop sys.boot_completed 返回 1
        stderr = ""

    import autoglm_test.runner as runner_module
    monkeypatch.setattr(runner_module.subprocess, "run",
                        lambda cmd, **kw: captured["cmds"].append(list(cmd)) or _Completed())
    monkeypatch.setattr(runner_module.time, "sleep", lambda *a, **k: None)

    case = TestCase(
        id="ADB-REBOOT",
        name="adb-reboot-test",
        steps=[TestStep(action="@adb:reboot", timeout=5, screenshot_after=False)],
        timeout=30,
    )
    result = runner.run_case(case)

    assert result.status == CaseStatus.PASSED
    assert agent.run_calls == []
    assert ["adb", "-s", "dev1", "reboot"] in captured["cmds"]
    assert ["adb", "-s", "dev1", "wait-for-device"] in captured["cmds"]
    assert ["adb", "-s", "dev1", "shell", "getprop", "sys.boot_completed"] in captured["cmds"]


# ---------------------------------------------------------------------------
# 需求 8.3 / 任务 11.1: select_branch 按指纹选分支 + run_case 接入
# ---------------------------------------------------------------------------

def _branch(label: str, brand_os: str, chip: str, action: str) -> PlatformBranch:
    """构造一个平台分支，steps 用唯一 action 便于断言选中了哪个分支。"""
    return PlatformBranch(
        label=label,
        match={"brand_os": brand_os, "chip": chip},
        steps=[TestStep(action=action, screenshot_after=False)],
    )


class TestSelectBranchBackwardCompat:
    """向后兼容（硬约束）：单平台无分支用例对任意指纹返回顶层 steps。"""

    def test_no_branch_returns_top_level_steps_for_any_fingerprint(self):
        """无 platform_branches 时，select_branch 恒返回顶层 case.steps（同一对象）。"""
        top_steps = [
            TestStep(action="顶层步骤1", screenshot_after=False),
            TestStep(action="顶层步骤2", screenshot_after=False),
        ]
        case = _make_case(steps=top_steps)

        for fp in (
            DeviceFingerprint(brand_os="HIOS", chip="MTK"),
            DeviceFingerprint(brand_os="XOS", chip="高通"),
            DeviceFingerprint(),  # 全 unknown
            DeviceFingerprint(brand_os="未知品牌", chip="未知芯片"),
        ):
            selected = select_branch(case, fp)
            assert selected is top_steps  # 同一对象，0 行为改变

    def test_no_branch_steps_equivalent_to_top_level(self):
        """无分支：返回步骤的 action 序列与顶层 steps 完全等价。"""
        case = _make_case(
            steps=[TestStep(action="A", screenshot_after=False),
                   TestStep(action="B", screenshot_after=False)],
        )
        selected = select_branch(case, DeviceFingerprint(brand_os="HIOS", chip="MTK"))
        assert [s.action for s in selected] == ["A", "B"]


class TestSelectBranchScoring:
    """有分支时的打分与降级。"""

    def _branched_case(self) -> TestCase:
        case = _make_case(steps=[TestStep(action="顶层兜底", screenshot_after=False)])
        case.platform_branches = [
            _branch("HIOS", "HIOS", "MTK", "HIOS-MTK步骤"),
            _branch("XOS", "XOS", "any", "XOS步骤"),
        ]
        case.default_branch = "XOS"
        return case

    def test_exact_brand_os_and_chip_match(self):
        """brand_os + chip 精确匹配应选中对应分支（score=3）。"""
        case = self._branched_case()
        selected = select_branch(case, DeviceFingerprint(brand_os="HIOS", chip="MTK"))
        assert [s.action for s in selected] == ["HIOS-MTK步骤"]

    def test_brand_os_only_match(self):
        """仅 brand_os 匹配（chip 不同且分支 chip 非 any）也应选中该分支（score=2）。"""
        case = _make_case(steps=[TestStep(action="顶层兜底", screenshot_after=False)])
        case.platform_branches = [
            _branch("HIOS", "HIOS", "MTK", "HIOS-MTK步骤"),
            _branch("XOS", "XOS", "高通", "XOS-高通步骤"),
        ]
        # 指纹 brand_os=HIOS 但 chip=展锐：HIOS 分支 score=2，XOS 分支 score=0
        selected = select_branch(case, DeviceFingerprint(brand_os="HIOS", chip="展锐"))
        assert [s.action for s in selected] == ["HIOS-MTK步骤"]

    def test_chip_any_matches_any_chip(self):
        """分支 chip=any 时，brand_os 匹配 + any 命中 → score=3。"""
        case = self._branched_case()
        # XOS 分支 chip=any：brand_os=XOS 命中(+2) + any(+1) = 3
        selected = select_branch(case, DeviceFingerprint(brand_os="XOS", chip="任意芯片"))
        assert [s.action for s in selected] == ["XOS步骤"]

    def test_exact_match_beats_brand_os_only(self):
        """精确匹配优先于仅 brand_os 匹配。"""
        case = _make_case(steps=[TestStep(action="顶层兜底", screenshot_after=False)])
        case.platform_branches = [
            _branch("HIOS-any", "HIOS", "any", "HIOS-any步骤"),    # brand_os+any = 3
            _branch("HIOS-MTK", "HIOS", "MTK", "HIOS-MTK步骤"),    # brand_os+chip = 3
        ]
        # 两者同分(3)时 max 取先出现者；构造 chip 不命中 any 分支以区分优先级
        case2 = _make_case(steps=[TestStep(action="顶层兜底", screenshot_after=False)])
        case2.platform_branches = [
            _branch("HIOS-高通", "HIOS", "高通", "HIOS-高通步骤"),  # brand_os only = 2
            _branch("HIOS-MTK", "HIOS", "MTK", "HIOS-MTK步骤"),     # brand_os+chip = 3
        ]
        selected = select_branch(case2, DeviceFingerprint(brand_os="HIOS", chip="MTK"))
        assert [s.action for s in selected] == ["HIOS-MTK步骤"]

    def test_fallback_to_default_branch_when_no_match(self):
        """无任何匹配（score 全 0）→ 降级到 default_branch。"""
        case = _make_case(steps=[TestStep(action="顶层兜底", screenshot_after=False)])
        case.platform_branches = [
            _branch("HIOS", "HIOS", "MTK", "HIOS步骤"),
            _branch("XOS", "XOS", "高通", "XOS步骤"),
        ]
        case.default_branch = "XOS"
        # 指纹完全不匹配任何分支的 brand_os，chip 也不命中 any
        selected = select_branch(case, DeviceFingerprint(brand_os="无此OS", chip="无此芯片"))
        assert [s.action for s in selected] == ["XOS步骤"]

    def test_fallback_to_top_level_when_no_match_and_no_default(self):
        """无匹配且 default_branch 不存在/不指向任一分支 → 兜底顶层 steps。"""
        case = _make_case(steps=[TestStep(action="顶层兜底", screenshot_after=False)])
        case.platform_branches = [
            _branch("HIOS", "HIOS", "MTK", "HIOS步骤"),
        ]
        case.default_branch = None
        selected = select_branch(case, DeviceFingerprint(brand_os="无此OS", chip="无此芯片"))
        assert [s.action for s in selected] == ["顶层兜底"]

    def test_always_returns_non_empty(self):
        """任意指纹下 select_branch 恒返回非空步骤序列。"""
        case = self._branched_case()
        for fp in (
            DeviceFingerprint(brand_os="HIOS", chip="MTK"),
            DeviceFingerprint(brand_os="XOS", chip="高通"),
            DeviceFingerprint(),
            DeviceFingerprint(brand_os="陌生", chip="陌生"),
        ):
            selected = select_branch(case, fp)
            assert len(selected) >= 1


class TestRunCaseBranchIntegration:
    """run_case 接入 select_branch：按指纹覆盖执行 steps。"""

    def test_run_case_executes_selected_branch_steps(self):
        """有分支时，run_case 应执行所选分支的 steps（而非顶层 steps）。"""
        executed = []

        def track(action):
            executed.append(action.split("\n[单步约束]", 1)[0])
            return AgentResult(steps=1)

        agent = _make_agent(side_effect=track)
        runner = _make_runner(agent=agent, max_retries=0)
        case = _make_case(steps=[TestStep(action="顶层步骤", screenshot_after=False)])
        case.platform_branches = [
            _branch("HIOS", "HIOS", "MTK", "HIOS分支步骤"),
            _branch("XOS", "XOS", "any", "XOS分支步骤"),
        ]
        case.default_branch = "XOS"

        with patch.object(
            TestRunner, "_read_device_fingerprint",
            return_value=DeviceFingerprint(brand_os="HIOS", chip="MTK"),
        ):
            result = runner.run_case(case)

        assert result.status == CaseStatus.PASSED
        assert "HIOS分支步骤" in executed
        assert "顶层步骤" not in executed

    def test_run_case_no_branch_executes_top_level_steps(self):
        """无分支时（单平台），run_case 不读指纹、直接执行顶层 steps（0 回归）。"""
        executed = []

        def track(action):
            executed.append(action.split("\n[单步约束]", 1)[0])
            return AgentResult(steps=1)

        agent = _make_agent(side_effect=track)
        runner = _make_runner(agent=agent, max_retries=0)
        case = _make_case(steps=[TestStep(action="单平台顶层步骤", screenshot_after=False)])

        # 无分支不应触发指纹读取（避免无谓 adb 调用）
        with patch.object(TestRunner, "_read_device_fingerprint") as mock_fp:
            result = runner.run_case(case)
            mock_fp.assert_not_called()

        assert result.status == CaseStatus.PASSED
        assert executed == ["单平台顶层步骤"]


# ---------------------------------------------------------------------------
# 需求 8.3 / 任务 11.2 + 11.3: select_branch 属性测试 + 向后兼容回归（Hypothesis）
# ---------------------------------------------------------------------------

# 用小取值池增大分支/指纹碰撞概率，覆盖「精确 / 仅 brand_os / 无匹配 / 未录制平台」
_BRAND_OS_POOL = ["HIOS", "XOS", "unknown", "OtherOS"]
_CHIP_POOL = ["MTK", "高通", "展锐", "unknown", "OtherChip"]


def _branch_score(match: dict, fp_brand_os: str, fp_chip: str) -> int:
    """复刻 select_branch 打分规则，作为属性测试 oracle（brand_os+2 / chip 命中或 any +1）。"""
    score = 0
    if match.get("brand_os") == fp_brand_os:
        score += 2
    if match.get("chip") in (fp_chip, "any", None):
        score += 1
    return score


def _expected_branch_actions(case: TestCase, fp: DeviceFingerprint) -> list[str]:
    """按 design.md 降级顺序「精确 > 仅 brand_os > default_branch > 顶层 steps」算出应返回 action 序列。"""
    branches = case.platform_branches or []
    if not branches:
        return [s.action for s in case.steps]
    scored = [(_branch_score(b.match, fp.brand_os, fp.chip), b) for b in branches]
    best_score, best = max(scored, key=lambda s: s[0])
    if best_score == 0:
        if case.default_branch is not None:
            for b in branches:
                if b.label == case.default_branch:
                    return [s.action for s in (b.steps or case.steps)]
        return [s.action for s in case.steps]
    return [s.action for s in (best.steps or case.steps)]


@st.composite
def _arbitrary_cases(draw):
    """生成任意用例：可能无分支（单平台），也可能含 0~4 个带平台标注的分支。"""
    n = draw(st.integers(min_value=0, max_value=4))
    case = _make_case(steps=[TestStep(action="顶层兜底", screenshot_after=False)])
    if n == 0:
        # 单平台：无 platform_branches
        return case
    branches = []
    for i in range(n):
        branches.append(
            PlatformBranch(
                label=f"b{i}",
                match={
                    "brand_os": draw(st.sampled_from(_BRAND_OS_POOL)),
                    # 分支 chip 允许 "any"（匹配任意芯片），覆盖既有打分语义
                    "chip": draw(st.sampled_from(_CHIP_POOL + ["any"])),
                },
                steps=[TestStep(action=f"b{i}-step", screenshot_after=False)],
            )
        )
    case.platform_branches = branches
    # default_branch 可能为 None、指向某分支、或指向不存在的 label（覆盖兜底降级）
    default = draw(st.sampled_from([None, "__missing__"] + [f"b{i}" for i in range(n)]))
    case.default_branch = None if default == "__missing__" else default
    return case


# 设备指纹：芯片不取 "any"（真机芯片是具体值，"any" 仅是分支匹配通配符）
_fingerprints = st.builds(
    DeviceFingerprint,
    brand_os=st.sampled_from(_BRAND_OS_POOL),
    chip=st.sampled_from(_CHIP_POOL),
)


class TestSelectBranchProperty:
    """Property 13: 按指纹选分支恒非空且行为可降级。"""

    # Feature: device-record-case-generation, Property 13: For any 含 platform_branches 的用例与任意设备指纹（含未录制过的平台），select_branch 恒返回非空步骤序列：精确匹配（brand_os+chip）优先，其次仅 brand_os 匹配，无匹配时降级到 default_branch、再兜底顶层 steps；单平台无分支时与顶层 steps 行为等价
    # Validates: Requirements 8.3
    @settings(max_examples=100)
    @given(case=_arbitrary_cases(), fp=_fingerprints)
    def test_select_branch_non_empty_and_degrades(self, case, fp):
        selected = select_branch(case, fp)

        # 不变量 1：恒返回非空步骤序列（顶层 steps 始终非空，分支缺失也能兜底）
        assert len(selected) >= 1

        # 不变量 2：返回结果一定来自「某分支 steps」或「顶层 steps」，不会凭空构造
        valid_action_sets = [[s.action for s in case.steps]]
        for b in (case.platform_branches or []):
            valid_action_sets.append([s.action for s in b.steps])
        selected_actions = [s.action for s in selected]
        assert selected_actions in valid_action_sets

        # 不变量 3：选取顺序符合 design.md 降级链（精确 > 仅 brand_os > default_branch > 顶层）
        assert selected_actions == _expected_branch_actions(case, fp)

        # 不变量 4：存在精确匹配（brand_os 与 chip 均命中）时，绝不降级到顶层兜底
        has_exact = any(
            b.match.get("brand_os") == fp.brand_os
            and b.match.get("chip") in (fp.chip, "any")
            for b in (case.platform_branches or [])
        )
        if has_exact:
            assert selected_actions != ["顶层兜底"]


class TestSelectBranchBackwardCompatProperty:
    """向后兼容回归：单平台（无分支）用例对任意指纹返回顶层 steps 等价序列（0 行为改变）。"""

    # Validates: Requirements 8.3
    @settings(max_examples=100)
    @given(fp=_fingerprints)
    def test_single_platform_case_equivalent_to_top_level_for_any_fingerprint(self, fp):
        # 直接构造既有单平台用例（无 platform_branches），等价于升级前的普通用例
        top_steps = [
            TestStep(action="打开应用", screenshot_after=False),
            TestStep(action="点击设置", screenshot_after=False),
            TestStep(action='@adb:home', screenshot_after=False),
        ]
        case = _make_case(steps=top_steps)
        assert not case.platform_branches  # 确认是单平台用例

        selected = select_branch(case, fp)

        # 单平台 0 行为改变：返回的就是顶层 steps（同一对象），action 序列等价
        assert selected is top_steps
        assert [s.action for s in selected] == [s.action for s in top_steps]


# ---------------------------------------------------------------------------
# 逐步回放模式（exec_mode="replay"）：每步只调 agent.step 一次，不走自治 run
# ---------------------------------------------------------------------------


class _ReplayStepResult:
    """模拟 phone_agent.agent.StepResult（仅取 runner 用到的 success 字段）。"""

    def __init__(self, success: bool = True, finished: bool = False) -> None:
        self.success = success
        self.finished = finished
        self.action = {"_metadata": "do"}
        self.thinking = ""
        self.message = None


class _ReplayAgent:
    """支持单步 step() 的 Agent：记录 step/run/reset 调用，验证 replay 路径。"""

    def __init__(self) -> None:
        self.step_count = 0
        self.run_calls: list[str] = []
        self.step_calls: list[str] = []
        self.reset_calls = 0

    def run(self, action: str) -> str:  # 自治模式入口（replay 下不应被调用）
        self.run_calls.append(action)
        self.step_count += 1
        return "done"

    def step(self, task: str | None = None) -> _ReplayStepResult:
        self.step_calls.append(task or "")
        self.step_count += 1
        return _ReplayStepResult(success=True)

    def reset(self) -> None:
        self.reset_calls += 1
        self.step_count = 0


def _make_replay_runner(agent, tmp_path):
    config = RunnerConfig(output_dir=str(tmp_path), device_id="dev1", max_retries=0)
    return TestRunner(
        config=config,
        agent=agent,
        assertion_checker=None,
        screenshot_manager=None,
        screen_record_manager=None,
    )


def test_replay_mode_calls_step_not_run(tmp_path):
    """exec_mode=replay：每个普通 step 调 agent.step 一次，绝不调 agent.run。"""
    agent = _ReplayAgent()
    runner = _make_replay_runner(agent, tmp_path)
    case = TestCase(
        id="REPLAY-1",
        name="replay-case",
        steps=[
            TestStep(action="点击 Icon Style 进入图标样式设置", screenshot_after=False),
            TestStep(action="选择蓝黄双色作为图标主题色", screenshot_after=False),
            TestStep(action="点击 Apply 应用图标风格设置", screenshot_after=False),
        ],
        timeout=300,
        exec_mode="replay",
    )

    result = runner.run_case(case)

    assert result.status == CaseStatus.PASSED
    # 三个普通步骤 → step 调三次，run 一次都没调（不自治、不越权）
    assert [p.split("\n[单步约束]", 1)[0] for p in agent.step_calls] == [
        "点击 Icon Style 进入图标样式设置",
        "选择蓝黄双色作为图标主题色",
        "点击 Apply 应用图标风格设置",
    ]
    assert agent.run_calls == []
    # 每步先 reset 再 step（看当前屏 + 仅这一条指令）
    assert agent.reset_calls >= 3


def test_replay_mode_adb_step_still_bypasses_agent(tmp_path, monkeypatch):
    """replay 下 @adb: 步仍走直通，不调 agent.step/run。"""
    agent = _ReplayAgent()
    runner = _make_replay_runner(agent, tmp_path)

    class _Completed:
        returncode = 0
        stdout = ""
        stderr = ""

    import autoglm_test.runner as runner_module
    monkeypatch.setattr(runner_module.subprocess, "run", lambda cmd, **kw: _Completed())

    case = TestCase(
        id="REPLAY-ADB",
        name="replay-adb",
        steps=[
            TestStep(action="@adb:edit_mode", timeout=5, screenshot_after=False),
            TestStep(action="点击 Icon Style", screenshot_after=False),
        ],
        timeout=300,
        exec_mode="replay",
    )

    result = runner.run_case(case)

    assert result.status == CaseStatus.PASSED
    # @adb 步不进 agent，只有自然语言步走 step
    assert [p.split("\n[单步约束]", 1)[0] for p in agent.step_calls] == ["点击 Icon Style"]
    assert agent.run_calls == []


def test_agent_mode_default_still_uses_run(tmp_path):
    """缺省 exec_mode=agent：仍走自治 run，向后兼容 0 改变。"""
    agent = _ReplayAgent()
    runner = _make_replay_runner(agent, tmp_path)
    case = TestCase(
        id="AGENT-1",
        name="agent-case",
        steps=[TestStep(action="打开设置完成一系列操作", screenshot_after=False)],
        timeout=300,
    )

    result = runner.run_case(case)

    assert result.status == CaseStatus.PASSED
    assert [p.split("\n[单步约束]", 1)[0] for p in agent.run_calls] == ["打开设置完成一系列操作"]
    assert [p.split("\n[单步约束]", 1)[0] for p in agent.step_calls] == []


# ---------------------------------------------------------------------------
# 需求 15: run_suite 设备就绪预检门禁 + 容忍放行（只告警不拦截）
# ---------------------------------------------------------------------------


def _readiness_result(ready: bool, classification: str, tolerated: bool = False, **fields):
    """构造 DeviceReadinessResult（真类型，避免 mock 掩盖字段名变更）。

    `**fields` 透传其余采集字段（如 boot_completed / is_home_foreground）——
    DEVICE_OOBE 的"真新机 vs flag 被改坏"判定就靠这些字段，不能只给 classification。
    """
    return DeviceReadinessResult(
        ready=ready, classification=classification, tolerated=tolerated, **fields
    )


class _FakeReadinessChecker:
    """注入式就绪预检器：返回预置结果并记录调用次数。"""

    def __init__(self, result):
        self._result = result
        self.calls = 0

    def check(self):
        self.calls += 1
        return self._result


class TestRunSuiteReadinessGate:
    """就绪预检门禁：未就绪拦截 / 容忍放行 / 就绪正常执行。"""

    def test_not_ready_skips_all_cases(self, caplog):
        """未就绪且未容忍：全部用例 SKIPPED，套件 setup 与用例都不执行。"""
        suite = _make_suite(setup=[TestStep(action="suite setup", screenshot_after=False)])
        agent = _make_agent()
        checker = _FakeReadinessChecker(
            _readiness_result(ready=False, classification=DEVICE_NOT_HOME)
        )
        config = RunnerConfig(output_dir="test_results", max_retries=0)
        runner = TestRunner(
            config=config,
            agent=agent,
            screenshot_manager=_make_screenshot_manager(),
            device_readiness_checker=checker,
        )

        with patch("autoglm_test.runner.TestCaseLoader") as MockLoader:
            MockLoader.return_value.load_suite.return_value = suite
            with caplog.at_level("WARNING"):
                result = runner.run_suite("fake_path.yaml")

        # 恢复可救的分类会先恢复再复检 → check 调用 2 次（首检 + 复检）
        assert checker.calls == 2
        assert result.total == 2
        assert result.skipped == 2
        assert all(cr.status == CaseStatus.SKIPPED for cr in result.case_results)
        # 拦截时连套件 setup 都不该执行
        assert agent.run.call_args_list == []
        assert "跳过全部用例" in caplog.text

    def test_tolerated_runs_all_cases_with_warning(self, caplog):
        """未就绪但已容忍：用例照常执行（不 SKIPPED），并打容忍 WARNING。"""
        suite = _make_suite()
        agent = _make_agent()
        checker = _FakeReadinessChecker(
            _readiness_result(ready=True, classification=DEVICE_NOT_HOME, tolerated=True)
        )
        config = RunnerConfig(output_dir="test_results", max_retries=0)
        runner = TestRunner(
            config=config,
            agent=agent,
            screenshot_manager=_make_screenshot_manager(),
            device_readiness_checker=checker,
        )

        with patch("autoglm_test.runner.TestCaseLoader") as MockLoader:
            MockLoader.return_value.load_suite.return_value = suite
            with caplog.at_level("WARNING"):
                result = runner.run_suite("fake_path.yaml")

        assert result.total == 2
        assert result.passed == 2
        assert result.skipped == 0
        # 容忍路径必须留痕，且不能再说"跳过全部用例"
        assert "继续执行全部用例" in caplog.text
        assert DEVICE_NOT_HOME in caplog.text
        assert "跳过全部用例" not in caplog.text

    def test_ready_device_no_tolerate_warning(self, caplog):
        """设备本就就绪：正常执行，不打容忍 WARNING。"""
        suite = _make_suite()
        checker = _FakeReadinessChecker(
            _readiness_result(ready=True, classification=DEVICE_READY)
        )
        config = RunnerConfig(output_dir="test_results", max_retries=0)
        runner = TestRunner(
            config=config,
            agent=_make_agent(),
            screenshot_manager=_make_screenshot_manager(),
            device_readiness_checker=checker,
        )

        with patch("autoglm_test.runner.TestCaseLoader") as MockLoader:
            MockLoader.return_value.load_suite.return_value = suite
            with caplog.at_level("WARNING"):
                result = runner.run_suite("fake_path.yaml")

        assert result.passed == 2
        assert "继续执行全部用例" not in caplog.text
        assert "跳过全部用例" not in caplog.text

    def test_checker_exception_does_not_block(self):
        """预检自身异常：降级为不拦截，用例照常执行（不因诊断能力崩执行）。"""
        suite = _make_suite()

        class _Boom:
            def check(self):
                raise RuntimeError("adb exploded")

        config = RunnerConfig(output_dir="test_results", max_retries=0)
        runner = TestRunner(
            config=config,
            agent=_make_agent(),
            screenshot_manager=_make_screenshot_manager(),
            device_readiness_checker=_Boom(),
        )

        with patch("autoglm_test.runner.TestCaseLoader") as MockLoader:
            MockLoader.return_value.load_suite.return_value = suite
            result = runner.run_suite("fake_path.yaml")

        assert result.total == 2
        assert result.passed == 2
        assert result.skipped == 0

    def test_no_checker_means_no_gate(self):
        """未注入且开关关闭（缺省）：完全不做预检，行为与既有一致。"""
        suite = _make_suite()
        runner = _make_suite_runner()

        assert runner.device_readiness_checker is None

        with patch("autoglm_test.runner.TestCaseLoader") as MockLoader:
            MockLoader.return_value.load_suite.return_value = suite
            result = runner.run_suite("fake_path.yaml")

        assert result.passed == 2


# ---------------------------------------------------------------------------
# 抖动治理：步骤级超时退避重试 + 重试前探活快速失败
#
# 背景（线上实测）：60% 的失败是 agent_steps=0 + 精准撞满超时，即卡在首次模型调用。
# 原先只有 case 级重试且无退避，二次必败（总耗时 124s/133s/179s 全白等）。
# ---------------------------------------------------------------------------


class TestStepTimeoutRetry:
    @staticmethod
    def _runner(agent, *, retries=1, backoff=0.0, api_probe=None, max_retries=0):
        config = RunnerConfig(
            output_dir="test_results",
            max_retries=max_retries,
            step_timeout_retries=retries,
            step_retry_backoff=backoff,
            step_retry_backoff_cap=backoff,
        )
        runner = TestRunner(config=config, agent=agent)
        if api_probe is not None:
            runner.api_probe = api_probe
        return runner

    @staticmethod
    def _step(timeout=1):
        return TestStep(action="打开设置", assertion="进入设置", timeout=timeout)

    def test_retries_once_then_succeeds(self):
        """首次超时、重试成功 → 步骤判 PASSED，agent.run 被调用两次。"""
        agent = _make_agent(side_effect=[TimeoutError("boom"), AgentResult(steps=2)])
        # 用 _run_agent_with_timeout 的真实路径不好造超时，直接打桩该方法
        runner = self._runner(agent)
        calls = {"n": 0}

        def _fake(action, timeout):
            calls["n"] += 1
            if calls["n"] == 1:
                raise StepTimeoutError("步骤执行超时: 超过 1 秒")
            return AgentResult(steps=2)

        runner._run_agent_with_timeout = _fake
        result = runner._execute_step(self._step())

        assert calls["n"] == 2
        assert result.status == StepStatus.PASSED
        assert result.agent_steps == 2

    def test_exhausts_retries_then_error(self):
        """重试用尽仍超时 → 判 ERROR，错误信息保持"步骤执行超时"（归因口径不变）。"""
        runner = self._runner(_make_agent(), retries=2)
        calls = {"n": 0}

        def _always_timeout(action, timeout):
            calls["n"] += 1
            raise StepTimeoutError("步骤执行超时: 超过 1 秒")

        runner._run_agent_with_timeout = _always_timeout
        result = runner._execute_step(self._step())

        assert calls["n"] == 3          # 1 次原始 + 2 次重试
        assert result.status == StepStatus.ERROR
        assert result.error_message == "步骤执行超时"

    def test_retries_disabled_by_zero(self):
        """step_timeout_retries=0 → 保持既有行为，只跑一次。"""
        runner = self._runner(_make_agent(), retries=0)
        calls = {"n": 0}

        def _always_timeout(action, timeout):
            calls["n"] += 1
            raise StepTimeoutError("超时")

        runner._run_agent_with_timeout = _always_timeout
        result = runner._execute_step(self._step())

        assert calls["n"] == 1
        assert result.status == StepStatus.ERROR

    def test_agent_reset_between_retries(self):
        """重试前必须 reset agent，否则上一次的 step_count/上下文会带进重试。"""
        agent = _make_agent()
        runner = self._runner(agent)
        calls = {"n": 0}

        def _fake(action, timeout):
            calls["n"] += 1
            if calls["n"] == 1:
                raise StepTimeoutError("超时")
            return AgentResult(steps=1)

        runner._run_agent_with_timeout = _fake
        runner._execute_step(self._step())
        agent.reset.assert_called_once()

    def test_reset_failure_does_not_mask_timeout(self):
        """reset 抛异常不能掩盖超时结论，也不能中断重试。"""
        agent = _make_agent()
        agent.reset.side_effect = RuntimeError("reset failed")
        runner = self._runner(agent)
        calls = {"n": 0}

        def _fake(action, timeout):
            calls["n"] += 1
            if calls["n"] == 1:
                raise StepTimeoutError("超时")
            return AgentResult(steps=1)

        runner._run_agent_with_timeout = _fake
        result = runner._execute_step(self._step())
        assert calls["n"] == 2
        assert result.status == StepStatus.PASSED

    def test_backoff_is_applied_and_grows(self, monkeypatch):
        """退避必须真的 sleep 且指数增长 —— 立即重试对模型侧拥塞毫无帮助。"""
        slept: list = []
        import autoglm_test.runner as runner_module
        monkeypatch.setattr(runner_module.time, "sleep", lambda s: slept.append(s))
        runner = self._runner(_make_agent(), retries=2, backoff=5.0)
        runner.config.step_retry_backoff_cap = 100.0

        def _always_timeout(action, timeout):
            raise StepTimeoutError("超时")

        runner._run_agent_with_timeout = _always_timeout
        runner._execute_step(self._step())

        assert slept == [5.0, 10.0]     # 5 * 2^0, 5 * 2^1

    def test_backoff_respects_cap(self, monkeypatch):
        slept: list = []
        import autoglm_test.runner as runner_module
        monkeypatch.setattr(runner_module.time, "sleep", lambda s: slept.append(s))
        runner = self._runner(_make_agent(), retries=3, backoff=10.0)
        runner.config.step_retry_backoff_cap = 15.0

        def _always_timeout(action, timeout):
            raise StepTimeoutError("超时")

        runner._run_agent_with_timeout = _always_timeout
        runner._execute_step(self._step())

        assert slept == [10.0, 15.0, 15.0]   # 被 cap 压住

    # ---- 探活快速失败 ----

    def test_probe_failure_skips_retry_fast_fail(self, monkeypatch):
        """探活不通 → 立即放弃重试，不再白等一个完整 timeout。

        这是"快速失败优于硬等"的关键：模型 API 已挂时重试毫无意义，只是把
        60s 变成 120s，还占着设备。
        """
        slept: list = []
        import autoglm_test.runner as runner_module
        monkeypatch.setattr(runner_module.time, "sleep", lambda s: slept.append(s))
        probe = MagicMock()
        # 第 1 次是既有 preflight（需求 17，在 agent 调用前）→ 必须通过，
        # 否则步骤在 preflight 就快速失败、压根走不到重试逻辑。
        # 第 2 次是重试前探活 → 不通，应立即放弃重试。
        probe.probe.side_effect = [
            SimpleNamespace(ready=True, classification="OK"),
            SimpleNamespace(ready=False, classification="DNS_FAIL"),
        ]
        runner = self._runner(_make_agent(), retries=2, api_probe=probe)
        calls = {"n": 0}

        def _always_timeout(action, timeout):
            calls["n"] += 1
            raise StepTimeoutError("超时")

        runner._run_agent_with_timeout = _always_timeout
        result = runner._execute_step(self._step())

        assert calls["n"] == 1          # 只跑了一次，没有重试
        assert slept == []              # 也没有退避等待（不硬等）
        assert result.status == StepStatus.ERROR
        assert result.error_message == "步骤执行超时"

    def test_probe_ready_allows_retry(self):
        """探活通过 → 说明是瞬时拥塞，值得重试。"""
        probe = MagicMock()
        probe.probe.return_value = SimpleNamespace(ready=True, classification="OK")
        runner = self._runner(_make_agent(), api_probe=probe)
        calls = {"n": 0}

        def _fake(action, timeout):
            calls["n"] += 1
            if calls["n"] == 1:
                raise StepTimeoutError("超时")
            return AgentResult(steps=1)

        runner._run_agent_with_timeout = _fake
        result = runner._execute_step(self._step())
        assert calls["n"] == 2
        assert result.status == StepStatus.PASSED

    def test_probe_exception_skips_retry(self, monkeypatch):
        """探活自身抛异常 → 当作不可用，快速失败（探活异常不崩溃执行）。"""
        import autoglm_test.runner as runner_module
        monkeypatch.setattr(runner_module.time, "sleep", lambda s: None)
        probe = MagicMock()
        # 同上：先让 preflight 通过，再让重试前探活抛异常
        probe.probe.side_effect = [
            SimpleNamespace(ready=True, classification="OK"),
            RuntimeError("probe blew up"),
        ]
        runner = self._runner(_make_agent(), retries=1, api_probe=probe)
        calls = {"n": 0}

        def _always_timeout(action, timeout):
            calls["n"] += 1
            raise StepTimeoutError("超时")

        runner._run_agent_with_timeout = _always_timeout
        runner._execute_step(self._step())
        assert calls["n"] == 1

    def test_no_probe_configured_still_retries(self):
        """未启用探活 → "未知即放行"，不该因为没有探活能力就拒绝重试。"""
        runner = self._runner(_make_agent(), retries=1, api_probe=None)
        assert runner._probe_before_retry() is None

    def test_replay_mode_also_retries(self):
        """逐步回放模式（exec_mode=replay）同样享受退避重试。"""
        runner = self._runner(_make_agent())
        calls = {"n": 0}

        def _fake(action, timeout):
            calls["n"] += 1
            if calls["n"] == 1:
                raise StepTimeoutError("超时")
            return AgentResult(steps=1)

        runner._run_agent_single_step = _fake
        result = runner._execute_step(self._step(), exec_mode="replay")
        assert calls["n"] == 2
        assert result.status == StepStatus.PASSED

    def test_non_timeout_error_not_retried(self):
        """非超时异常不重试 —— 退避只对"模型卡死"这类瞬时问题有意义。"""
        runner = self._runner(_make_agent(), retries=2)
        calls = {"n": 0}

        def _boom(action, timeout):
            calls["n"] += 1
            raise RuntimeError("操作步数超限")

        runner._run_agent_with_timeout = _boom
        result = runner._execute_step(self._step())
        assert calls["n"] == 1
        assert result.status == StepStatus.ERROR


# ---------------------------------------------------------------------------
# @adb:dismiss_popups + 用例前归位
#
# 背景：整机刷机 + 跳 OOBE 后 Launcher 仍会弹首次使用引导（实测截图：
# "How can I move icons in bulk?" + Skip/Next）。弹窗盖在桌面上会让后续步骤
# 全部点空、断言判否 —— 典型的环境噪声假失败。
# ---------------------------------------------------------------------------


def _node_xml(*nodes: str) -> str:
    """拼一份最小可用的 uiautomator XML。"""
    return "<?xml version='1.0'?><hierarchy>" + "".join(nodes) + "</hierarchy>"


def _clickable(text: str, bounds: str = "[100,200][300,280]", desc: str = "") -> str:
    return (
        f'<node text="{text}" content-desc="{desc}" clickable="true" bounds="{bounds}" />'
    )


def _not_clickable(text: str, bounds: str = "[0,0][1080,100]") -> str:
    return f'<node text="{text}" content-desc="" clickable="false" bounds="{bounds}" />'


class TestParseClickableTexts:
    def test_extracts_clickable_with_text(self):
        xml = _node_xml(_clickable("Skip", "[100,900][400,1000]"))
        got = TestRunner._parse_clickable_texts(xml)
        assert got == [("Skip", (100, 900, 400, 1000))]

    def test_skips_non_clickable_nodes(self):
        """不可点的纯文本标题不该被当成按钮。"""
        xml = _node_xml(_not_clickable("How can I move icons in bulk?"))
        assert TestRunner._parse_clickable_texts(xml) == []

    def test_falls_back_to_content_desc(self):
        """图标按钮常只有 content-desc（如关闭叉）。"""
        xml = _node_xml(_clickable("", "[900,100][980,180]", desc="关闭"))
        got = TestRunner._parse_clickable_texts(xml)
        assert got == [("关闭", (900, 100, 980, 180))]

    def test_skips_blank_label(self):
        xml = _node_xml(_clickable("   ", "[1,2][3,4]"))
        assert TestRunner._parse_clickable_texts(xml) == []

    def test_skips_degenerate_bounds(self):
        xml = _node_xml(_clickable("Skip", "[100,100][100,100]"))
        assert TestRunner._parse_clickable_texts(xml) == []

    def test_tolerates_empty_or_garbage_xml(self):
        assert TestRunner._parse_clickable_texts("") == []
        assert TestRunner._parse_clickable_texts("not xml at all") == []


class TestDismissPopups:
    @staticmethod
    def _runner(xml_sequence, tap_recorder=None):
        """构造 runner，把 dump 返回值按序列给出，并记录 tap 调用。"""
        runner = _make_runner(max_retries=0)
        calls = {"dumps": 0, "taps": tap_recorder if tap_recorder is not None else []}

        def _fake_adb(args, timeout, action):
            joined = " ".join(str(a) for a in args)
            if "uiautomator dump" in joined:
                idx = min(calls["dumps"], len(xml_sequence) - 1)
                calls["dumps"] += 1
                return xml_sequence[idx]
            if "input tap" in joined:
                calls["taps"].append(joined)
                return ""
            return ""

        runner._adb_run = _fake_adb
        return runner, calls

    def test_taps_skip_button_center(self, monkeypatch):
        """命中 Skip → 点其中心；坐标取 bounds 中点。"""
        import autoglm_test.runner as runner_module
        monkeypatch.setattr(runner_module.time, "sleep", lambda s: None)
        xml = _node_xml(
            _not_clickable("How can I move icons in bulk?"),
            _clickable("Skip", "[100,900][400,1000]"),
            _clickable("Next", "[500,900][900,1000]"),
        )
        runner, calls = self._runner([xml, _node_xml()])
        n = runner._dismiss_popups(15, "@adb:dismiss_popups")
        assert n == 1
        assert calls["taps"] == ["shell input tap 250 950"]     # Skip 的中心

    def test_never_taps_next(self, monkeypatch):
        """只有 Next 没有关闭按钮 → 什么都不点。

        Next 是翻页而非关闭，点了会走进更多引导页、把设备带到更深的未知状态。
        """
        import autoglm_test.runner as runner_module
        monkeypatch.setattr(runner_module.time, "sleep", lambda s: None)
        xml = _node_xml(_clickable("Next", "[500,900][900,1000]"))
        runner, calls = self._runner([xml])
        assert runner._dismiss_popups(15, "a") == 0
        assert calls["taps"] == []

    def test_skip_wins_over_ok(self, monkeypatch):
        """优先级：Skip 比 OK/确定 更明确表示"不看引导"，应优先点 Skip。"""
        import autoglm_test.runner as runner_module
        monkeypatch.setattr(runner_module.time, "sleep", lambda s: None)
        xml = _node_xml(
            _clickable("确定", "[600,900][900,1000]"),
            _clickable("跳过", "[100,900][400,1000]"),
        )
        runner, calls = self._runner([xml, _node_xml()])
        runner._dismiss_popups(15, "a")
        assert calls["taps"] == ["shell input tap 250 950"]      # 跳过的中心

    def test_dismisses_chained_popups(self, monkeypatch):
        """教程弹窗会连环出现 → 多轮清理直到干净。"""
        import autoglm_test.runner as runner_module
        monkeypatch.setattr(runner_module.time, "sleep", lambda s: None)
        first = _node_xml(_clickable("Skip", "[100,900][400,1000]"))
        second = _node_xml(_clickable("知道了", "[200,800][600,900]"))
        runner, calls = self._runner([first, second, _node_xml()])
        assert runner._dismiss_popups(15, "a") == 2
        assert len(calls["taps"]) == 2

    def test_stops_at_max_rounds(self, monkeypatch):
        """弹窗一直在（或误判）时必须有上限，不能死循环。"""
        import autoglm_test.runner as runner_module
        monkeypatch.setattr(runner_module.time, "sleep", lambda s: None)
        forever = _node_xml(_clickable("Skip", "[100,900][400,1000]"))
        runner, calls = self._runner([forever])
        n = runner._dismiss_popups(15, "a")
        assert n == runner_module._POPUP_MAX_ROUNDS
        assert len(calls["taps"]) == runner_module._POPUP_MAX_ROUNDS

    def test_no_popup_does_nothing(self, monkeypatch):
        """无弹窗时零副作用 —— 每条用例都会跑它，不能有多余点击。"""
        import autoglm_test.runner as runner_module
        monkeypatch.setattr(runner_module.time, "sleep", lambda s: None)
        runner, calls = self._runner([_node_xml(_clickable("Notes", "[1,2][3,4]"))])
        assert runner._dismiss_popups(15, "a") == 0
        assert calls["taps"] == []

    def test_app_name_containing_keyword_is_not_tapped(self, monkeypatch):
        """回归：应用抽屉里的 `Facebook` 不能被 `ok` 当成弹窗按钮点掉。

        实测事故：用例前归位会拿 _POPUP_DISMISS_TEXTS 扫全屏可点击控件，
        抽屉里 57 个带文字控件中 `"ok" in "facebook"` 成立 → 框架点掉 Facebook，
        焦点从 QuickstepLauncher 变成 com.facebook.appmanager/...StubInstallActivity，
        下一条用例的起点被破坏（表现为"上一条用例没归位"，极难定位）。
        """
        import autoglm_test.runner as runner_module
        monkeypatch.setattr(runner_module.time, "sleep", lambda s: None)
        xml = _node_xml(
            _clickable("Facebook", "[600,1700][900,1900]"),
            _clickable("Outlook", "[100,1700][400,1900]"),
            _clickable("Play Store", "[100,1200][400,1400]"),
        )
        runner, calls = self._runner([xml])
        assert runner._dismiss_popups(15, "a") == 0
        assert calls["taps"] == []

    def test_real_ok_button_still_tapped(self, monkeypatch):
        """另一侧：真正的 OK 按钮必须照旧被点掉（别修出漏清弹窗）。"""
        import autoglm_test.runner as runner_module
        monkeypatch.setattr(runner_module.time, "sleep", lambda s: None)
        xml = _node_xml(_clickable("OK", "[400,900][600,1000]"))
        runner, calls = self._runner([xml, _node_xml()])
        assert runner._dismiss_popups(15, "a") == 1
        assert calls["taps"] == ["shell input tap 500 950"]

    @pytest.mark.parametrize(
        "label, should_tap",
        [
            ("OK, got it", True),      # 带标点的复合文案：词边界仍要命中
            ("Skip for now", True),    # 带修饰词
            ("知道了", True),           # 中文走子串匹配
            ("Facebook", False),        # ok 子串
            ("Bookmark", False),        # ok 子串
            ("Restart", False),         # start 子串
            ("Closet", False),          # close 子串
            ("Donetsk", False),         # done 子串
        ],
    )
    def test_keyword_boundary_matrix(self, label, should_tap, monkeypatch):
        """词边界匹配矩阵：ASCII 按词边界、中文按子串。"""
        import autoglm_test.runner as runner_module
        monkeypatch.setattr(runner_module.time, "sleep", lambda s: None)
        xml = _node_xml(_clickable(label, "[400,900][600,1000]"))
        runner, calls = self._runner([xml, _node_xml()])
        n = runner._dismiss_popups(15, "a")
        assert (n == 1) is should_tap, f"{label!r} 命中判定与预期不符"
        assert (calls["taps"] != []) is should_tap

    def test_symbol_keyword_still_substring(self, monkeypatch):
        """纯符号关键词（×）没有词边界语义，必须仍按子串命中。"""
        import autoglm_test.runner as runner_module
        monkeypatch.setattr(runner_module.time, "sleep", lambda s: None)
        xml = _node_xml(_clickable("×", "[900,100][1000,200]"))
        runner, calls = self._runner([xml, _node_xml()])
        assert runner._dismiss_popups(15, "a") == 1
        assert calls["taps"] == ["shell input tap 950 150"]

    def test_dump_failure_is_swallowed(self, monkeypatch):
        """dump 失败视为无弹窗，不抛异常（清理是尽力而为）。"""
        import autoglm_test.runner as runner_module
        monkeypatch.setattr(runner_module.time, "sleep", lambda s: None)
        runner = _make_runner(max_retries=0)

        def _boom(args, timeout, action):
            raise RuntimeError("adb dead")

        runner._adb_run = _boom
        assert runner._dismiss_popups(15, "a") == 0      # 不抛异常

    def test_tap_failure_stops_without_raising(self, monkeypatch):
        import autoglm_test.runner as runner_module
        monkeypatch.setattr(runner_module.time, "sleep", lambda s: None)
        runner = _make_runner(max_retries=0)

        def _adb(args, timeout, action):
            joined = " ".join(str(a) for a in args)
            if "uiautomator dump" in joined:
                return _node_xml(_clickable("Skip", "[100,900][400,1000]"))
            raise RuntimeError("tap failed")

        runner._adb_run = _adb
        assert runner._dismiss_popups(15, "a") == 0


class TestAdbDismissPopupsShortcut:
    """@adb:dismiss_popups 指令必须被 _run_adb_shortcut 识别（项目规则 §6）。"""

    @pytest.mark.parametrize("cmd", ["dismiss_popups", "dismiss_popup", "clear_popups"])
    def test_shortcut_recognized(self, cmd, monkeypatch):
        import autoglm_test.runner as runner_module
        monkeypatch.setattr(runner_module.time, "sleep", lambda s: None)
        runner = _make_runner(max_retries=0)
        called = {"n": 0}
        runner._dismiss_popups = lambda t, a: called.__setitem__("n", called["n"] + 1)
        assert runner._run_adb_shortcut(f"@adb:{cmd}", 15) == 0
        assert called["n"] == 1

    def test_unknown_shortcut_still_raises(self):
        """新增指令不能把未知指令的报错行为搞坏。"""
        runner = _make_runner(max_retries=0)
        with pytest.raises(ValueError):
            runner._run_adb_shortcut("@adb:not_a_real_command", 15)


class TestAdbShortcutPreservesArgumentCase:
    """带参数的 @adb 指令**必须保留参数原始大小写**。

    曾经的实现把整个 raw 做 `.lower()` 再切参数，于是：
      @adb:shell pm clear com.transsion.XOSLauncher
        → 实际执行 pm clear com.transsion.xoslauncher（包名不存在）
      @adb:push D:\\Cases\\Test.apk /sdcard/Test.apk
        → 路径大小写被破坏
    Android 包名/类名/文件路径都大小写敏感，这类破坏只在运行期暴露、
    报错还看不出真因。以下用例把行为钉死。
    """

    def _capture(self, monkeypatch):
        """替换 _adb_run，记录最终传给 adb 的参数列表。"""
        import autoglm_test.runner as runner_module
        monkeypatch.setattr(runner_module.time, "sleep", lambda s: None)
        runner = _make_runner(max_retries=0)
        seen = {}
        runner._adb_run = lambda args, t, a: seen.setdefault("args", list(args)) or ""
        return runner, seen

    def test_shell_keeps_package_name_case(self, monkeypatch):
        runner, seen = self._capture(monkeypatch)
        runner._run_adb_shortcut(
            "@adb:shell pm clear com.transsion.XOSLauncher", 15
        )
        assert seen["args"] == ["shell", "pm clear com.transsion.XOSLauncher"]

    def test_shell_keeps_mixed_case_am_start(self, monkeypatch):
        """启动 Activity 时类名大小写错一个字母就 ClassNotFound。"""
        runner, seen = self._capture(monkeypatch)
        runner._run_adb_shortcut(
            "@adb:shell am start -n com.android.Settings/.MainActivity", 15
        )
        assert seen["args"] == [
            "shell", "am start -n com.android.Settings/.MainActivity"
        ]

    def test_push_keeps_path_case(self, monkeypatch):
        runner, seen = self._capture(monkeypatch)
        runner._run_adb_shortcut(
            r"@adb:push D:\Cases\TestApp.apk /sdcard/TestApp.apk", 15
        )
        assert seen["args"] == [
            "push", r"D:\Cases\TestApp.apk", "/sdcard/TestApp.apk"
        ]

    def test_pull_keeps_path_case(self, monkeypatch):
        runner, seen = self._capture(monkeypatch)
        runner._run_adb_shortcut(
            r"@adb:pull /sdcard/Download/Report.JSON D:\Out\Report.JSON", 15
        )
        assert seen["args"] == [
            "pull", "/sdcard/Download/Report.JSON", r"D:\Out\Report.JSON"
        ]

    @pytest.mark.parametrize(
        "action", ["@adb:SHELL id", "@adb:Shell id", "@adb:shell id"]
    )
    def test_command_keyword_stays_case_insensitive(self, action, monkeypatch):
        """关键字本身仍大小写不敏感 —— 修 bug 不能把书写自由度弄没了。"""
        runner, seen = self._capture(monkeypatch)
        runner._run_adb_shortcut(action, 15)
        assert seen["args"] == ["shell", "id"]

    @pytest.mark.parametrize("action", ["@adb:HOME", "@adb:Home", "@adb:home"])
    def test_keyevent_still_case_insensitive(self, action, monkeypatch):
        runner, seen = self._capture(monkeypatch)
        runner._run_adb_shortcut(action, 15)
        assert seen["args"][:3] == ["shell", "input", "keyevent"]

    def test_edit_mode_keyword_case_insensitive(self, monkeypatch):
        import autoglm_test.runner as runner_module
        monkeypatch.setattr(runner_module.time, "sleep", lambda s: None)
        runner = _make_runner(max_retries=0)
        called = {"n": 0}
        runner._enter_edit_mode = lambda t, a: called.__setitem__("n", 1)
        assert runner._run_adb_shortcut("@adb:EDIT_MODE", 15) == 0
        assert called["n"] == 1

    @pytest.mark.parametrize(
        "action", ["@adb:shell   ", "@adb:shell", "@adb:push", "@adb:pull"]
    )
    def test_missing_argument_says_missing_argument(self, action, monkeypatch):
        """漏写参数要报「缺少参数」，而不是「未支持的指令」。

        raw 已 strip，裸关键字对 startswith("shell ") 一律为假，
        不单独拦就会掉到末尾报「未支持的 @adb 指令」—— 用户写的其实是支持的
        指令、只是忘了参数，照那个报错去排查会完全跑偏。
        """
        runner, _ = self._capture(monkeypatch)
        with pytest.raises(ValueError, match="缺少参数"):
            runner._run_adb_shortcut(action, 15)

    @pytest.mark.parametrize("bad", ["@adb:push only_one_arg", "@adb:pull only_one"])
    def test_transfer_arg_count_validated(self, bad, monkeypatch):
        runner, _ = self._capture(monkeypatch)
        with pytest.raises(ValueError, match="格式错误"):
            runner._run_adb_shortcut(bad, 15)


class TestAdbRunErrorMessage:
    """adb 失败信息要带 returncode 与 stdout。

    adb 有一类失败**只写 stdout 不写 stderr**（`adb push` 的
    "no devices/emulators found"、pm 命令的 Failure 等），
    只报 stderr 会得到空消息，排查时完全没线索。
    """

    def test_error_includes_returncode_and_stdout(self, monkeypatch):
        import subprocess as sp

        import autoglm_test.runner as runner_module

        runner = _make_runner(max_retries=0)

        def fake_run(*a, **kw):
            raise sp.CalledProcessError(
                returncode=1, cmd=["adb", "push"],
                output="adb: error: failed to copy: No such file",
                stderr="",
            )

        monkeypatch.setattr(runner_module.subprocess, "run", fake_run)
        with pytest.raises(RuntimeError) as ei:
            runner._adb_run(["push", "a", "b"], 15, "@adb:push a b")
        msg = str(ei.value)
        assert "returncode=1" in msg
        assert "failed to copy" in msg      # stdout 里的真因必须出现


# 本类要验「run_case 确实会调用归位」，需要 case_home_reset 保持默认开启，
# 故整类跳过 _no_real_device_io 里关闭该开关的那一步。
@pytest.mark.real_home_reset
class TestCaseHomeReset:
    """用例前归位：覆盖存量用例，且前一条用例异常退出也能回到干净桌面。"""

    def test_setup_starts_with_home_detected(self):
        case = TestCase(
            id="C1", name="n", steps=[TestStep(action="a")],
            setup=[TestStep(action="@adb:home")],
        )
        assert TestRunner._setup_starts_with_home(case) is True

    def test_setup_without_home_detected(self):
        case = TestCase(
            id="C1", name="n", steps=[TestStep(action="a")],
            setup=[TestStep(action="确认已授予存储权限")],
        )
        assert TestRunner._setup_starts_with_home(case) is False

    def test_empty_setup_detected(self):
        case = TestCase(id="C1", name="n", steps=[TestStep(action="a")])
        assert TestRunner._setup_starts_with_home(case) is False

    def test_reset_does_home_and_dismiss(self, monkeypatch):
        import autoglm_test.runner as runner_module
        monkeypatch.setattr(runner_module.time, "sleep", lambda s: None)
        runner = _make_runner(max_retries=0)
        seen: list = []
        runner._adb_run = lambda args, t, a: seen.append(" ".join(str(x) for x in args))
        runner._dismiss_popups = lambda t, a: seen.append("dismiss")
        runner._reset_to_home()
        assert any("keyevent KEYCODE_HOME" in s for s in seen)
        assert "dismiss" in seen

    def test_skip_home_still_dismisses_popups(self, monkeypatch):
        """关键：setup 自己写了 home 时只跳过重复 home，**弹窗清理照做**。

        home 并不会关掉盖在桌面上的引导弹窗，若连清理一起跳过就白搭。
        """
        import autoglm_test.runner as runner_module
        monkeypatch.setattr(runner_module.time, "sleep", lambda s: None)
        runner = _make_runner(max_retries=0)
        seen: list = []
        runner._adb_run = lambda args, t, a: seen.append(" ".join(str(x) for x in args))
        runner._dismiss_popups = lambda t, a: seen.append("dismiss")
        runner._reset_to_home(skip_home=True)
        assert not any("KEYCODE_HOME" in s for s in seen)
        assert "dismiss" in seen

    def test_reset_failure_is_swallowed(self, monkeypatch):
        """归位失败不该让用例判错（尽力而为）。"""
        import autoglm_test.runner as runner_module
        monkeypatch.setattr(runner_module.time, "sleep", lambda s: None)
        runner = _make_runner(max_retries=0)

        def _boom(*a, **k):
            raise RuntimeError("adb gone")

        runner._adb_run = _boom
        runner._dismiss_popups = _boom
        runner._reset_to_home()      # 不抛异常

    # ---- 超小模式残留复位（system display_density_mode=2 → Settings「显示大小→标准模式」）----
    # 真机实测：超小模式不改 wm density，wm density reset 无效；故这里验的是按文字点界面的路径。
    @staticmethod
    def _xml(*nodes):
        """nodes: (text, x1, y1, x2, y2)。"""
        body = "".join(
            f'<node index="0" text="{t}" resource-id="" class="android.widget.TextView" '
            f'content-desc="" clickable="false" bounds="[{a},{b}][{c},{d}]" />'
            for t, a, b, c, d in nodes
        )
        return f'<?xml version="1.0" encoding="UTF-8"?><hierarchy rotation="0">{body}</hierarchy>'

    @classmethod
    def _display_runner(cls, monkeypatch, *, mode="2", labels="zh", scroll_needed=True,
                        standard_works=True, trap_summary=False):
        """模拟设备：页面 top →(上滑)→ display →(点显示大小)→ size →(点标准模式)→ 标记=1。"""
        import autoglm_test.runner as runner_module
        monkeypatch.setattr(runner_module.time, "sleep", lambda s: None)
        runner = _make_runner(max_retries=0)
        zh = labels == "zh"
        size_text = "显示大小" if zh else "Display Size"
        std_text = "标准模式" if zh else "Standard Mode"
        state = {"mode": mode, "page": "top" if scroll_needed else "display"}
        seen: list = []
        taps: list = []

        def _page_xml():
            if state["page"] == "top":
                return cls._xml(("定时切换主题", 100, 1300, 700, 1340))
            if state["page"] == "display":
                return cls._xml(("屏幕偏好", 100, 120, 300, 170), (size_text, 100, 1290, 600, 1330))
            nodes = []
            if trap_summary:   # 摘要文案里含"标准模式"，位置在前，不能被误点
                nodes.append(("标准模式下，在屏幕上四指捏合即可快速开启超小模式。", 100, 2000, 1100, 2040))
            nodes += [(std_text, 100, 500, 400, 560), ("超小模式", 100, 1560, 400, 1620)]
            return cls._xml(*nodes)

        def _adb(args, t, a):
            args = list(args)
            seen.append(" ".join(str(x) for x in args))
            if args[:4] == ["shell", "settings", "get", "system"]:
                return state["mode"] if state["mode"] else "null"
            if args[:4] == ["shell", "settings", "put", "system"]:
                state["mode"] = args[5]
                return ""
            joined = " ".join(str(x) for x in args)
            if "uiautomator dump" in joined:
                return _page_xml()
            if args[:3] == ["shell", "input", "swipe"]:
                if state["page"] == "top":
                    state["page"] = "display"
                return ""
            if args[:3] == ["shell", "input", "tap"]:
                x, y = int(args[3]), int(args[4])
                taps.append((x, y))
                if state["page"] == "display" and (x, y) == (350, 1310):
                    state["page"] = "size"
                elif state["page"] == "size" and (x, y) == (250, 530) and standard_works:
                    state["mode"] = "1"
                return ""
            return ""

        runner._adb_run = _adb
        runner._dismiss_popups = lambda t, a: seen.append("dismiss")
        runner._test_state = state
        return runner, seen, taps

    def test_display_mode_not_mini_does_nothing(self, monkeypatch):
        for mode in ("", "1"):
            runner, seen, taps = self._display_runner(monkeypatch, mode=mode)
            assert runner._ensure_standard_display() is False
            assert taps == []
            assert not any("DISPLAY_SETTINGS" in s for s in seen)

    def test_display_mode_mini_is_restored_via_settings(self, monkeypatch):
        runner, seen, taps = self._display_runner(monkeypatch)
        assert runner._ensure_standard_display() is True
        # 先点「显示大小」(350,1310)，再点「标准模式」(250,530)；入口一开始不在屏上，需要先上滑
        assert taps == [(350, 1310), (250, 530)]
        assert any(s.startswith("shell input swipe") for s in seen)
        assert runner._test_state["mode"] == "1"
        # 收尾：不把设置页带给下一条用例
        assert any("force-stop com.android.settings" in s for s in seen[-3:])

    def test_display_restore_supports_english_labels(self, monkeypatch):
        runner, seen, taps = self._display_runner(monkeypatch, labels="en")
        assert runner._ensure_standard_display() is True
        assert taps == [(350, 1310), (250, 530)]

    def test_display_restore_matches_whole_label_only(self, monkeypatch):
        """摘要里的"标准模式下，……"含关键词但不是入口，必须点标题本身。"""
        runner, seen, taps = self._display_runner(monkeypatch, trap_summary=True, scroll_needed=False)
        assert runner._ensure_standard_display() is True
        assert (600, 2020) not in taps
        assert taps[-1] == (250, 530)

    def test_display_restore_failure_without_reboot_warns_only(self, monkeypatch):
        monkeypatch.delenv("AUTOGLM_CASE_DISPLAY_RESET_REBOOT", raising=False)
        runner, seen, taps = self._display_runner(monkeypatch, standard_works=False)
        runner._reboot_and_wait = lambda *a, **k: (_ for _ in ()).throw(AssertionError("不该重启"))
        assert runner._ensure_standard_display() is False
        assert not any("settings put" in s for s in seen)

    def test_display_restore_failure_with_reboot_enabled(self, monkeypatch):
        """界面路径失败 + 允许重启：标记置 1，整机重启，重启后标记已是标准即成功。"""
        monkeypatch.delenv("AUTOGLM_CASE_DISPLAY_RESET_REBOOT", raising=False)
        runner, seen, taps = self._display_runner(monkeypatch, standard_works=False)
        runner.config.case_display_reset_reboot = True
        calls: list = []
        runner._reboot_and_wait = lambda *a, **k: calls.append("reboot")
        runner._wake_and_unlock = lambda *a, **k: calls.append("unlock")
        assert runner._ensure_standard_display() is True
        assert "shell settings put system display_density_mode 1" in seen
        assert calls == ["reboot", "unlock"]

    def test_display_restore_reboot_enabled_by_env(self, monkeypatch):
        monkeypatch.setenv("AUTOGLM_CASE_DISPLAY_RESET_REBOOT", "1")
        runner, seen, taps = self._display_runner(monkeypatch, standard_works=False)
        calls: list = []
        runner._reboot_and_wait = lambda *a, **k: calls.append("reboot")
        runner._wake_and_unlock = lambda *a, **k: None
        runner._ensure_standard_display()
        assert calls == ["reboot"]

    def test_parse_text_nodes_tolerates_garbage(self):
        assert TestRunner._parse_text_nodes("") == []
        assert TestRunner._parse_text_nodes("ERROR: could not get idle state") == []
        assert TestRunner._parse_text_nodes("<hierarchy><node text='x' bounds='[0,0][0,0]'/></hierarchy>") == []

    def test_reset_display_adb_directive(self, monkeypatch):
        import autoglm_test.runner as runner_module
        monkeypatch.setattr(runner_module.time, "sleep", lambda s: None)
        runner = _make_runner(max_retries=0)
        called = {"n": 0}
        runner._ensure_standard_display = lambda timeout=15: called.__setitem__("n", called["n"] + 1)
        runner._run_adb_shortcut("@adb:reset_display", 10)
        assert called["n"] == 1

    def test_reset_to_home_restores_display_before_home(self, monkeypatch):
        monkeypatch.delenv("AUTOGLM_CASE_DISPLAY_RESET", raising=False)
        runner, seen, taps = self._display_runner(monkeypatch)
        runner._reset_to_home()
        assert taps[:2] == [(350, 1310), (250, 530)]
        first_tap = next(i for i, s in enumerate(seen) if s.startswith("shell input tap"))
        home_at = next(i for i, s in enumerate(seen) if "KEYCODE_HOME" in s)
        assert first_tap < home_at

    def test_reset_to_home_display_failure_is_swallowed(self, monkeypatch):
        """复位超小模式抛异常不能拖垮归位：后面的 home / 清弹窗照做。"""
        monkeypatch.delenv("AUTOGLM_CASE_DISPLAY_RESET", raising=False)
        runner, seen, taps = self._display_runner(monkeypatch, mode="")
        runner._ensure_standard_display = lambda timeout=15: (_ for _ in ()).throw(RuntimeError("boom"))
        runner._reset_to_home()
        assert any("KEYCODE_HOME" in s for s in seen)
        assert "dismiss" in seen

    def test_display_reset_switched_off_by_config(self, monkeypatch):
        monkeypatch.delenv("AUTOGLM_CASE_DISPLAY_RESET", raising=False)
        runner, seen, taps = self._display_runner(monkeypatch)
        runner.config.case_display_reset = False
        runner._reset_to_home()
        assert taps == []
        assert not any("display_density_mode" in s for s in seen)

    def test_display_reset_switched_off_by_env(self, monkeypatch):
        monkeypatch.setenv("AUTOGLM_CASE_DISPLAY_RESET", "0")
        runner, seen, taps = self._display_runner(monkeypatch)
        runner._reset_to_home()
        assert taps == []
        assert not any("display_density_mode" in s for s in seen)

    def test_run_case_invokes_reset(self, monkeypatch):
        import autoglm_test.runner as runner_module
        monkeypatch.setattr(runner_module.time, "sleep", lambda s: None)
        runner = _make_runner(max_retries=0)
        called = {"n": 0}
        runner._reset_to_home = lambda **kw: called.__setitem__("n", called["n"] + 1)
        case = TestCase(id="C1", name="n", steps=[TestStep(action="做点什么")])
        runner.run_case(case)
        assert called["n"] == 1

    def test_retry_also_resets_to_home(self, monkeypatch):
        """重试前也要归位：首次尝试失败在半途时设备可能停在任意界面。

        回归 SF-202608-310476-01：首次停在设置应用里，重试第 1 步在设置页里
        下滑、必败，报告只剩这条误导性失败。setup 不含 home 时尤其依赖这一步。
        """
        import autoglm_test.runner as runner_module
        monkeypatch.setattr(runner_module.time, "sleep", lambda s: None)
        runner = _make_runner(max_retries=1)
        calls: list = []
        runner._reset_to_home = lambda **kw: calls.append(kw)
        runner._run_setup = lambda case: (True, [])
        runner._execute_step = lambda step, **kw: StepResult(
            step=step, status=StepStatus.FAILED, duration=0.0, agent_steps=0,
            assert_result=None, error_message="boom", screenshots=[],
        )
        case = TestCase(
            id="C1", name="n", steps=[TestStep(action="做点什么")],
            setup=[TestStep(action="@adb:shell am force-stop x")],
        )
        result = runner.run_case(case)
        assert result.status == CaseStatus.FAILED
        # 首次 1 次 + 重试 1 次；setup 首步不是 home → 两次都不跳过 home
        assert calls == [{"skip_home": False}, {"skip_home": False}]

    def test_reset_disabled_by_config(self, monkeypatch):
        import autoglm_test.runner as runner_module
        monkeypatch.setattr(runner_module.time, "sleep", lambda s: None)
        runner = _make_runner(max_retries=0)
        runner.config.case_home_reset = False
        called = {"n": 0}
        runner._reset_to_home = lambda **kw: called.__setitem__("n", called["n"] + 1)
        runner.run_case(TestCase(id="C1", name="n", steps=[TestStep(action="x")]))
        assert called["n"] == 0


# ---------------------------------------------------------------------------
# 非交互回调：自动化不能停下来等人按键
# ---------------------------------------------------------------------------


class TestNoninteractiveCallbacks:
    """回归：phone_agent 默认回调是 input() 阻塞，无人值守跑会挂住整台设备。

    线上现象：设备未登录 Infinix ID → 模型发 Take_over → 日志停在
    "Press Enter after completing manual operation..." 不再前进。
    """

    def test_takeover_raises_instead_of_blocking(self):
        """人工接管请求必须抛异常，不能调 input()。"""
        from autoglm_test.exceptions import ManualInterventionRequired
        from autoglm_test.runner import noninteractive_takeover

        with pytest.raises(ManualInterventionRequired) as ex:
            noninteractive_takeover("检测到您未登录系统，需要登录账号以继续任务")

        msg = str(ex.value)
        # 要能看出「是什么请求」和「为什么没等」
        assert "未登录" in msg
        assert "不阻塞" in msg

    def test_confirmation_denies_instead_of_blocking(self):
        """敏感操作确认一律拒绝（False），不能调 input()。"""
        from autoglm_test.runner import noninteractive_confirmation

        assert noninteractive_confirmation("删除所有照片") is False

    def test_callbacks_never_read_stdin(self, monkeypatch):
        """两个回调都不许碰 stdin —— 碰了就说明还会阻塞。"""
        from autoglm_test.exceptions import ManualInterventionRequired
        from autoglm_test.runner import (
            noninteractive_confirmation,
            noninteractive_takeover,
        )

        def _boom(*a, **kw):
            raise AssertionError("回调读了 stdin，无人值守会卡死")

        monkeypatch.setattr("builtins.input", _boom)

        assert noninteractive_confirmation("x") is False
        with pytest.raises(ManualInterventionRequired):
            noninteractive_takeover("y")


class TestSuiteSpdGateOrdering:
    def test_all_spd_unsupported_skips_suite_setup(self):
        case = _make_case(case_id="TC-SPD")
        case.required_spd_features = ["SF-202507-002591"]
        suite = _make_suite(
            cases=[case],
            setup=[TestStep(action="suite setup", screenshot_after=False)],
        )
        gate = MagicMock()
        gate.evaluate.return_value = SpdGateResult(
            SpdGateStatus.UNSUPPORTED,
            ("SF-202507-002591",),
            ("SF-202507-002591",),
            f"{SPD_UNSUPPORTED_PREFIX} 当前机型不支持",
        )
        agent = _make_agent()
        runner = _make_suite_runner(agent=agent)
        runner.spd_feature_gate = gate

        with patch("autoglm_test.runner.TestCaseLoader") as MockLoader:
            MockLoader.return_value.load_suite.return_value = suite
            result = runner.run_suite("fake_path.yaml")

        assert result.skipped == 1
        assert result.case_results[0].skip_reason.startswith(SPD_UNSUPPORTED_PREFIX)
        agent.run.assert_not_called()

    def test_supported_case_runs_suite_setup_after_spd_check(self):
        call_order = []
        case = _make_case(case_id="TC-SPD")
        case.required_spd_features = ["SF-202507-002591"]
        suite = _make_suite(
            cases=[case],
            setup=[TestStep(action="suite setup", screenshot_after=False)],
        )
        gate = MagicMock()
        gate.evaluate.side_effect = lambda required: (
            call_order.append("spd")
            or SpdGateResult(SpdGateStatus.SUPPORTED, tuple(required))
        )
        agent = _make_agent(side_effect=lambda action: call_order.append(action.split("\n[单步约束]", 1)[0]) or AgentResult(steps=1))
        runner = _make_suite_runner(agent=agent)
        runner.spd_feature_gate = gate

        with patch("autoglm_test.runner.TestCaseLoader") as MockLoader:
            MockLoader.return_value.load_suite.return_value = suite
            result = runner.run_suite("fake_path.yaml")

        assert result.passed == 1
        assert call_order.index("spd") < call_order.index("suite setup")
        assert gate.evaluate.call_count == 2


# ===========================================================================
# 就绪预检未通过 → 先恢复再复检（应用门禁不跑刷机插件，设备是上一轮用完的状态）
#
# 实测背景（2026-09-04 应用门禁 LK7KDEVA17000013）：预检判
# DEVICE_LOCKED (interactive=False keyguard=True provisioned=1 setup=1)
# → 整套用例 SKIPPED、一条没跑。但 provisioned=1 setup=1 说明 OOBE 早过了，
# 设备只是灭屏+锁屏；框架自己的 _reset_to_home() 完全能救回，只是跑得比这道门禁晚。
# ===========================================================================
class _SequenceReadinessChecker:
    """按序返回多次 check() 结果，用于验证"首检未就绪 → 恢复 → 复检"。"""

    def __init__(self, *results):
        self._results = list(results)
        self.calls = 0

    def check(self):
        self.calls += 1
        idx = min(self.calls - 1, len(self._results) - 1)
        return self._results[idx]


def _readiness_runner(checker, agent=None):
    return TestRunner(
        config=RunnerConfig(output_dir="test_results", max_retries=0),
        agent=agent or _make_agent(),
        screenshot_manager=_make_screenshot_manager(),
        device_readiness_checker=checker,
    )


class TestRunSuiteReadinessRecovery:
    """未就绪 → 恢复 → 复检：能救的救回来，救不了的照旧拦截。"""

    @pytest.mark.parametrize(
        "classification", [DEVICE_LOCKED, DEVICE_BLACK_SCREEN, DEVICE_NOT_HOME]
    )
    def test_recoverable_classification_recovers_and_runs_all_cases(
        self, classification, caplog
    ):
        """锁屏/黑屏/非桌面：恢复后复检就绪 → 用例照常全跑，不再 SKIPPED。"""
        suite = _make_suite()
        agent = _make_agent()
        checker = _SequenceReadinessChecker(
            _readiness_result(ready=False, classification=classification),
            _readiness_result(ready=True, classification=DEVICE_READY),
        )
        runner = _readiness_runner(checker, agent)
        reset = MagicMock()
        runner._reset_to_home = reset

        with patch("autoglm_test.runner.TestCaseLoader") as MockLoader:
            MockLoader.return_value.load_suite.return_value = suite
            with caplog.at_level("INFO"):
                result = runner.run_suite("fake_path.yaml")

        assert checker.calls == 2                    # 首检 + 复检
        assert reset.called                          # 真的做了恢复动作
        assert result.total == 2
        assert result.passed == 2
        assert result.skipped == 0
        assert "尝试恢复" in caplog.text
        assert "设备已恢复就绪" in caplog.text
        assert "跳过全部用例" not in caplog.text

    def test_stale_oobe_flags_are_restored_and_cases_run(self, caplog):
        """已激活设备被用例改坏 OOBE 标记 → 回写标记后救回，用例照常全跑。

        线上回归（2026-09-21 整机 daily 冒烟 CO9MDAYA17000004）：`app-oobe` 的用例
        setup 把 `device_provisioned` / `user_setup_complete` 置 0 测开机向导，
        teardown 却从不回写。结果同一轮里**剩余 34 个套件预检全判 DEVICE_OOBE、
        整套 SKIPPED** —— 319 条只跑了 33 条、286 条被连带跳过，平台侧还显示 PASS。

        判据是"已 boot_completed 且前台是桌面"：设备都跑到桌面了，
        provisioned=0 只可能是被写回去的（真 OOBE 态到不了桌面）。
        """
        suite = _make_suite()
        agent = _make_agent()
        checker = _SequenceReadinessChecker(
            _readiness_result(
                ready=False,
                classification=DEVICE_OOBE,
                boot_completed="1",
                device_provisioned="0",
                user_setup_complete="0",
                is_home_foreground=True,
            ),
            _readiness_result(ready=True, classification=DEVICE_READY),
        )
        runner = _readiness_runner(checker, agent)
        runner._reset_to_home = MagicMock()
        restore = MagicMock()
        runner._restore_oobe_flags = restore

        with patch("autoglm_test.runner.TestCaseLoader") as MockLoader:
            MockLoader.return_value.load_suite.return_value = suite
            with caplog.at_level("INFO"):
                result = runner.run_suite("fake_path.yaml")

        assert restore.called                        # 真的回写了 OOBE 标记
        assert checker.calls == 2                    # 首检 + 复检
        assert result.total == 2
        assert result.passed == 2
        assert result.skipped == 0                   # 关键：不再整套跳过
        assert "标记被用例改坏" in caplog.text
        assert "跳过全部用例" not in caplog.text

    def test_stale_oobe_recovered_even_when_foreground_is_not_home(self, caplog):
        """本轮曾见设备已激活 → 即便前台**不是桌面**也要判成"被改坏"并救回。

        线上回归（2026-09-23 run ef137599…）：`app-oobe` 跑完后设备停在
        `com.transsion.personalization/.homepage.PersonalizationHome`，
        既不是桌面也不是向导页 → `is_home_foreground=False`。
        只看前台的判据不触发，结果 34 个套件、296 条用例照旧整套跳过。
        而同一轮里 OOBE 套件自己的预检明明是 DEVICE_READY(provisioned=1 setup=1)，
        那个事实才是可靠依据。
        """
        import autoglm_test.runner as runner_module

        serial = "CO9MDAYA17000001"
        runner_module._PROVISIONED_OBSERVED.discard(serial)

        # 先模拟"前一个套件预检到设备已激活"
        runner_module._note_provisioned_state(
            serial,
            _readiness_result(
                ready=True, classification=DEVICE_READY,
                boot_completed="1", device_provisioned="1", user_setup_complete="1",
            ),
        )

        broken = _readiness_result(
            ready=False,
            classification=DEVICE_OOBE,
            boot_completed="1",
            device_provisioned="0",
            user_setup_complete="0",
            is_home_foreground=False,          # 关键：前台不是桌面
            foreground_activity="com.transsion.personalization/.homepage.PersonalizationHome",
        )
        try:
            assert runner_module._is_stale_oobe_state(broken, serial) is True
            # 没有"曾已激活"这条证据时，同样的结果不该被判成可恢复
            assert runner_module._is_stale_oobe_state(broken, "OTHER-SERIAL") is False
        finally:
            runner_module._PROVISIONED_OBSERVED.discard(serial)

    def test_provisioned_observation_is_recorded_across_suites(self):
        """预检一旦看到 provisioned=1 且 setup=1 就记档，供后续套件判定。

        这个记档必须是**进程级**的：插件对每个套件新建 TestRunner，
        实例级状态跨不过套件边界，而判定恰恰需要"上个套件设备还是好的"。
        """
        import autoglm_test.runner as runner_module

        serial = "TEST-PROV-OBSERVE"
        runner_module._PROVISIONED_OBSERVED.discard(serial)
        try:
            # 未激活的结果不记档
            runner_module._note_provisioned_state(
                serial,
                _readiness_result(
                    ready=False, classification=DEVICE_OOBE,
                    device_provisioned="0", user_setup_complete="0",
                ),
            )
            assert serial not in runner_module._PROVISIONED_OBSERVED

            runner_module._note_provisioned_state(
                serial,
                _readiness_result(
                    ready=True, classification=DEVICE_READY,
                    device_provisioned="1", user_setup_complete="1",
                ),
            )
            assert serial in runner_module._PROVISIONED_OBSERVED
        finally:
            runner_module._PROVISIONED_OBSERVED.discard(serial)

    def test_restore_oobe_flags_writes_back_provisioning_settings(self):
        """回写动作落到具体 adb 命令上；单条失败不影响其余（逐条降级）。"""
        runner = _readiness_runner(_FakeReadinessChecker(
            _readiness_result(ready=True, classification=DEVICE_READY)
        ))
        calls: list[list[str]] = []

        def fake_adb(args, timeout, label):
            calls.append(list(args))
            if "user_setup_complete" in args:
                raise RuntimeError("需要 WRITE_SECURE_SETTINGS")
            return ""

        runner._adb_run = fake_adb
        runner._restore_oobe_flags()          # 不得抛出

        flat = [" ".join(c) for c in calls]
        assert any("global device_provisioned 1" in f for f in flat)
        assert any("secure user_setup_complete 1" in f for f in flat)
        assert any("global setup_wizard_has_run 1" in f for f in flat)
        assert any("setprop persist.sys.oobe 0" in f for f in flat)

    @pytest.mark.parametrize(
        ("boot_completed", "is_home"),
        [
            ("1", False),   # 前台是向导页 → 真 OOBE
            ("1", None),    # 前台解析不到 → 没证据，不动手
            (None, True),   # 没 boot_completed 证据 → 不动手
        ],
    )
    def test_genuine_oobe_is_still_not_recovered(self, boot_completed, is_home, caplog):
        """真·未走完 OOBE（或证据不足）仍照旧不恢复 —— 硬写标记会跳过真实初始化。"""
        suite = _make_suite()
        agent = _make_agent()
        checker = _FakeReadinessChecker(
            _readiness_result(
                ready=False,
                classification=DEVICE_OOBE,
                boot_completed=boot_completed,
                is_home_foreground=is_home,
            )
        )
        runner = _readiness_runner(checker, agent)
        restore = MagicMock()
        runner._restore_oobe_flags = restore
        reset = MagicMock()
        runner._reset_to_home = reset

        with patch("autoglm_test.runner.TestCaseLoader") as MockLoader:
            MockLoader.return_value.load_suite.return_value = suite
            with caplog.at_level("WARNING"):
                result = runner.run_suite("fake_path.yaml")

        assert not restore.called
        assert not reset.called
        assert checker.calls == 1
        assert result.skipped == 2
        assert "不做自动恢复" in caplog.text

    def test_readiness_skip_carries_reason(self):
        """整套因设备未就绪跳过时，每条用例都要带可读的 skip_reason。

        原先这条路径构造 CaseResult 不带 skip_reason，报告里只有"跳过"两个字，
        上层插件也只能给出"用例被跳过" —— 286 条被跳过时靠报告查不出任何原因。
        """
        suite = _make_suite()
        checker = _FakeReadinessChecker(
            _readiness_result(
                ready=False,
                classification=DEVICE_OOBE,
                boot_completed=None,
                device_provisioned="0",
                user_setup_complete="0",
            )
        )
        runner = _readiness_runner(checker, _make_agent())

        with patch("autoglm_test.runner.TestCaseLoader") as MockLoader:
            MockLoader.return_value.load_suite.return_value = suite
            result = runner.run_suite("fake_path.yaml")

        assert result.skipped == 2
        for case_result in result.case_results:
            reason = case_result.skip_reason
            assert reason.startswith("DEVICE_NOT_READY:")   # 供上层归因用的前缀
            assert DEVICE_OOBE in reason                    # 分类要能看到
            assert "provisioned=0" in reason                # 判定依据要能看到

    def test_oobe_is_not_recovered_and_still_blocks(self, caplog):
        """OOBE 未完成不做自动恢复：adb 层救不了，硬跑只会得到一堆假失败。"""
        suite = _make_suite()
        agent = _make_agent()
        checker = _FakeReadinessChecker(
            _readiness_result(ready=False, classification=DEVICE_OOBE)
        )
        runner = _readiness_runner(checker, agent)
        reset = MagicMock()
        runner._reset_to_home = reset

        with patch("autoglm_test.runner.TestCaseLoader") as MockLoader:
            MockLoader.return_value.load_suite.return_value = suite
            with caplog.at_level("WARNING"):
                result = runner.run_suite("fake_path.yaml")

        assert checker.calls == 1                    # 不可恢复 → 不复检
        assert not reset.called                      # 不做恢复动作
        assert result.skipped == 2
        assert agent.run.call_args_list == []
        assert "不做自动恢复" in caplog.text
        assert "跳过全部用例" in caplog.text

    def test_recovery_failure_still_blocks(self, caplog):
        """恢复后复检仍未就绪：照旧拦截，真坏的设备不能放行。"""
        suite = _make_suite()
        agent = _make_agent()
        checker = _FakeReadinessChecker(
            _readiness_result(ready=False, classification=DEVICE_LOCKED)
        )
        runner = _readiness_runner(checker, agent)
        runner._reset_to_home = MagicMock()

        with patch("autoglm_test.runner.TestCaseLoader") as MockLoader:
            MockLoader.return_value.load_suite.return_value = suite
            with caplog.at_level("WARNING"):
                result = runner.run_suite("fake_path.yaml")

        assert result.skipped == 2
        assert agent.run.call_args_list == []
        assert "设备恢复后仍未就绪" in caplog.text
        assert "跳过全部用例" in caplog.text

    def test_recovery_action_exception_does_not_crash_suite(self, caplog):
        """恢复动作抛异常也不能让整套崩掉：仍走复检，由复检定结论。"""
        suite = _make_suite()
        checker = _SequenceReadinessChecker(
            _readiness_result(ready=False, classification=DEVICE_LOCKED),
            _readiness_result(ready=True, classification=DEVICE_READY),
        )
        runner = _readiness_runner(checker)
        # 只让"恢复"那一次抛异常；后续每条用例前的归位照常成功
        # （真实 _reset_to_home 内部自己吞异常，不会抛到外面）
        runner._reset_to_home = MagicMock(side_effect=[RuntimeError("adb boom"), None, None])

        with patch("autoglm_test.runner.TestCaseLoader") as MockLoader:
            MockLoader.return_value.load_suite.return_value = suite
            with caplog.at_level("WARNING"):
                result = runner.run_suite("fake_path.yaml")

        assert "设备恢复动作失败" in caplog.text
        assert result.passed == 2          # 复检就绪 → 照常执行

    def test_recheck_exception_keeps_original_verdict(self, caplog):
        """复检本身异常：保留首检结论（拦截），不能因复检挂了就放行。"""
        suite = _make_suite()
        agent = _make_agent()

        class _RecheckBoom:
            def __init__(self):
                self.calls = 0

            def check(self):
                self.calls += 1
                if self.calls == 1:
                    return _readiness_result(ready=False, classification=DEVICE_LOCKED)
                raise RuntimeError("recheck boom")

        runner = _readiness_runner(_RecheckBoom(), agent)
        runner._reset_to_home = MagicMock()

        with patch("autoglm_test.runner.TestCaseLoader") as MockLoader:
            MockLoader.return_value.load_suite.return_value = suite
            with caplog.at_level("WARNING"):
                result = runner.run_suite("fake_path.yaml")

        assert "设备就绪复检异常" in caplog.text
        assert result.skipped == 2
        assert agent.run.call_args_list == []

    def test_recovery_is_recorded_in_diagnostic_raw(self):
        """恢复过程要留档：只看最终 DEVICE_READY 看不出中间被救过一次。"""
        suite = _make_suite()
        checker = _SequenceReadinessChecker(
            _readiness_result(ready=False, classification=DEVICE_LOCKED),
            _readiness_result(ready=True, classification=DEVICE_READY),
        )
        runner = _readiness_runner(checker)
        runner._reset_to_home = MagicMock()

        with patch("autoglm_test.runner.TestCaseLoader") as MockLoader:
            MockLoader.return_value.load_suite.return_value = suite
            runner.run_suite("fake_path.yaml")

        recovery = runner._device_readiness_result.raw["recovery"]
        assert recovery["attempted"] is True
        assert recovery["classification_before"] == DEVICE_LOCKED
        assert recovery["classification_after"] == DEVICE_READY
        assert recovery["recovered"] is True

    def test_ready_device_skips_recovery_entirely(self):
        """首检就绪：不做任何恢复动作、不复检（不给正常路径加开销）。"""
        suite = _make_suite()
        checker = _FakeReadinessChecker(
            _readiness_result(ready=True, classification=DEVICE_READY)
        )
        runner = _readiness_runner(checker)
        reset = MagicMock()
        runner._reset_to_home = reset

        with patch("autoglm_test.runner.TestCaseLoader") as MockLoader:
            MockLoader.return_value.load_suite.return_value = suite
            runner.run_suite("fake_path.yaml")

        assert checker.calls == 1
        # 用例前归位仍会各跑一次，但恢复路径本身不该额外触发
        assert "recovery" not in (runner._device_readiness_result.raw or {})


class TestExplicitPlatformSkip:
    @staticmethod
    def case():
        return TestCase(
            id="SF-202608-515464-01", name="platform gate",
            steps=[TestStep(action="business")],
            setup=[TestStep(action="setup")], teardown=[TestStep(action="teardown")],
            platform_branches=[
                PlatformBranch("MTK", {"chip": "MTK"}, [TestStep(action="business")]),
                PlatformBranch("unsupported", {}, skip=True, skip_reason="MTK only"),
            ], default_branch="unsupported",
        )

    @pytest.mark.parametrize("chip", ["unknown", "高通", "展锐"])
    def test_skip_before_any_case_side_effect(self, chip):
        runner = _make_runner()
        runner._read_device_fingerprint = MagicMock(return_value=DeviceFingerprint("XOS", chip))
        for name in ("_run_setup", "_run_teardown", "_reset_to_home", "_execute_step", "_evaluate_spd_gate"):
            setattr(runner, name, MagicMock(side_effect=AssertionError(name)))
        result = runner.run_case(self.case())
        assert result.status == CaseStatus.SKIPPED
        assert result.step_results == []
        assert result.skip_reason == "MTK only"
        runner.screen_record_manager.start.assert_not_called()
        runner.agent.run.assert_not_called()

    def test_mtk_and_empty_steps_compatibility(self):
        from autoglm_test.runner import select_platform_branch
        case = self.case()
        fp = DeviceFingerprint("XOS", "MTK")
        assert select_platform_branch(case, fp).label == "MTK"
        assert select_branch(case, fp) == case.steps
        case.platform_branches[0].steps = []
        assert select_branch(case, fp) is case.steps
        assert not select_platform_branch(case, fp).skip
        assert select_branch(case, DeviceFingerprint()) is case.steps

    @pytest.mark.parametrize("mixed", [False, True])
    def test_suite_lifecycle(self, mixed):
        case = self.case()
        suite = TestSuite(name="gate", cases=[case], setup=[TestStep(action="suite setup")], teardown=[TestStep(action="suite teardown")])
        if mixed:
            suite.cases.append(TestCase(id="other", name="other", steps=[TestStep(action="normal")]))
        runner = _make_runner()
        runner._read_device_fingerprint = MagicMock(return_value=DeviceFingerprint())
        runner._execute_step = MagicMock(return_value=StepResult(step=TestStep(action="ok"), status=StepStatus.PASSED, duration=0, agent_steps=0))
        runner._generate_report = MagicMock()
        runner._finalize_diagnostics = MagicMock()
        with patch("autoglm_test.runner.TestCaseLoader.load_suite", return_value=suite):
            result = runner.run_suite("unused.yaml")
        assert result.case_results[0].status == CaseStatus.SKIPPED
        actions = [c.args[0].action for c in runner._execute_step.call_args_list]
        assert ("suite setup" in actions) is mixed
        assert ("suite teardown" in actions) is mixed
        if not mixed:
            assert actions == []

    @pytest.mark.parametrize("value", ["true", "false", 0, 1, None, [], {}])
    def test_loader_rejects_non_boolean(self, value):
        from autoglm_test.loader import TestCaseLoader
        from autoglm_test.exceptions import SuiteLoadError
        with pytest.raises(SuiteLoadError, match="skip"):
            TestCaseLoader()._parse_platform_branches([{"label": "skip", "skip": value}], "id")

    @pytest.mark.parametrize("value", ["", "  ", None, 1])
    def test_loader_rejects_empty_reason(self, value):
        from autoglm_test.loader import TestCaseLoader
        from autoglm_test.exceptions import SuiteLoadError
        with pytest.raises(SuiteLoadError, match="skip_reason"):
            TestCaseLoader()._parse_platform_branches([{"skip": True, "skip_reason": value}], "id")

    def test_loader_defaults(self):
        from autoglm_test.loader import TestCaseLoader
        branches = TestCaseLoader()._parse_platform_branches([{}, {"skip": True}], "id")
        assert branches[0].skip is False
        assert branches[1].skip is True
        assert branches[1].skip_reason.strip()


# ---------------------------------------------------------------------------
# Canonical step contract execution
# ---------------------------------------------------------------------------

class TestCanonicalStepExecution:
    def test_observe_only_screenshots_and_judges(self):
        agent = _make_agent()
        checker = _make_assertion_checker()
        mgr = _make_screenshot_manager()
        runner = _make_runner(agent=agent, checker=checker, screenshot_mgr=mgr)

        result = runner._execute_step(TestStep(
            action="observe", action_type="observe", assertion="画面可见",
            assertion_type="visual", screenshot_after=True,
        ))

        agent.run.assert_not_called()
        agent.step.assert_not_called()
        checker.check.assert_called_once_with("abc123", "画面可见")
        assert result.status == StepStatus.PASSED
        assert result.action_kind == "observe"
        assert result.assertion_kind == "visual"
        assert result.executor == "observe"
        assert result.judge == "assertion_checker"
        assert result.fallback_used is False

    def test_explicit_tap_uses_replay_helper(self):
        runner = _make_runner(agent=_make_agent())
        runner._run_replay_tap = MagicMock()
        step = TestStep(
            action="tap", action_type="tap",
            action_params={"x": 0.25, "y": 0.5}, screenshot_after=False,
        )

        result = runner._execute_step(step)

        runner._run_replay_tap.assert_called_once_with([0.25, 0.5], 60, "tap", None)
        runner.agent.run.assert_not_called()
        assert result.action_kind == "tap"
        assert result.executor == "adb_replay"

    def test_explicit_swipe_uses_replay_helper_with_duration(self):
        runner = _make_runner(agent=_make_agent())
        runner._run_replay_swipe = MagicMock()
        step = TestStep(
            action="swipe", action_type="swipe",
            action_params={"x1": 0.1, "y1": 0.8, "x2": 0.9, "y2": 0.2, "duration_ms": 450},
            screenshot_after=False,
        )

        result = runner._execute_step(step)

        runner._run_replay_swipe.assert_called_once_with(
            [0.1, 0.8, 0.9, 0.2, 450], 60, "swipe", None
        )
        runner.agent.run.assert_not_called()
        assert result.action_kind == "swipe"
        assert result.executor == "adb_replay"

    def test_explicit_text_uses_adb_input_not_agent(self):
        runner = _make_runner(agent=_make_agent())
        runner._input_text = MagicMock()
        step = TestStep(
            action="text", action_type="text",
            action_params={"text": "hello world"}, screenshot_after=False,
        )

        result = runner._execute_step(step)

        runner._input_text.assert_called_once_with("hello world", 60, "text")
        runner.agent.run.assert_not_called()
        assert result.action_kind == "text"
        assert result.executor == "adb"

    def test_explicit_agent_receives_contract_prompt(self):
        agent = _make_agent()
        runner = _make_runner(agent=agent)
        step = TestStep(
            action="打开设置", action_type="agent",
            action_params={"target": "设置页面"}, screenshot_after=False,
        )

        runner._execute_step(step)

        prompt = agent.run.call_args.args[0]
        assert prompt.startswith("打开设置")
        assert "[单步约束]" in prompt
        assert "设置页面" in prompt

    @pytest.mark.parametrize("assertion, assertion_type, helper, judge", [
        ("@adb:shell true", "cmd", "_run_cmd_assertion", "adb"),
        ("@luma:region=full,matcher=absolute,threshold=0.5", "luma", "_run_luma_assertion", "luma"),
    ])
    def test_deterministic_assertion_selects_canonical_helper(
        self, assertion, assertion_type, helper, judge
    ):
        runner = _make_runner(agent=_make_agent())
        expected = AssertResult(True, assertion, "ok", 1.0)
        setattr(runner, helper, MagicMock(return_value=expected))
        step = TestStep(
            action="observe", action_type="observe", assertion=assertion,
            assertion_type=assertion_type, screenshot_after=False,
        )

        result = runner._execute_step(step)

        getattr(runner, helper).assert_called_once_with(step)
        assert result.assertion_kind == assertion_type
        assert result.judge == judge

    def test_none_assertion_does_not_call_checker(self):
        checker = _make_assertion_checker()
        runner = _make_runner(agent=_make_agent(), checker=checker)
        step = TestStep(
            action="observe", action_type="observe", assertion_type="none",
            assertion=None, screenshot_after=False,
        )

        result = runner._execute_step(step)

        checker.check.assert_not_called()
        assert result.assertion_kind == "none"
        assert result.judge is None


@pytest.mark.parametrize("mode", ["agent", "replay"])
@pytest.mark.parametrize("explicit", [False, True])
def test_loaded_yaml_action_prompt_contract(tmp_path, monkeypatch, mode, explicit):
    import yaml
    from autoglm_test.loader import TestCaseLoader
    action = "滚动查找目标并点击打开"
    step = {"action": action, "screenshot_after": False}
    if explicit:
        step["action_type"] = "agent"
    raw = {"id": "SF-202601-100001-01", "name": "prompt", "exec_mode": mode,
           "setup": [{"action": "确认权限", "screenshot_after": False}], "steps": [step]}
    path = tmp_path / "case.yaml"
    path.write_text(yaml.safe_dump(raw, allow_unicode=True), encoding="utf-8")
    case = TestCaseLoader().load_case(str(path))
    agent = _ReplayAgent()
    runner = _make_replay_runner(agent, tmp_path)
    monkeypatch.setattr("autoglm_test.runner.subprocess.run", lambda *a, **k: pytest.fail("device access"))
    result = runner.run_case(case)
    assert result.status == CaseStatus.PASSED
    prompts = agent.run_calls if mode == "agent" else agent.step_calls
    assert len(prompts) == 2
    assert prompts[-1].startswith(action + "\n[单步约束]")
    assert prompts[-1].count("[单步约束]") == 1
    assert "允许 finish" in prompts[-1]
    assert "查找、滚动" in prompts[-1]
    assert "禁止替后续步骤操作" in prompts[-1]
    assert case.steps[0].action == action
    assert result.step_results[-1].step.action == action
    assert not (agent.step_calls if mode == "agent" else agent.run_calls)


@pytest.mark.parametrize("mode", ["agent", "replay"])
def test_vision_fallback_uses_current_step_prompt(tmp_path, mode):
    agent = _ReplayAgent()
    runner = _make_replay_runner(agent, tmp_path)
    runner.assertion_checker = _make_assertion_checker()
    step = TestStep(action="点击目标", assertion="目标可见", screenshot_after=False)
    runner._run_vision_fallback(step, mode)
    prompts = agent.run_calls if mode == "agent" else agent.step_calls
    assert len(prompts) == 1
    assert "允许 finish" in prompts[0]
    assert step.action == "点击目标"


# ---------------------------------------------------------------------------
# F1 有进展的超时：不做步骤级重试 + 用例级重试只放宽超时那一步 / F3 超时归因
# ---------------------------------------------------------------------------

def _timeout_exc(step_count, timeout=60):
    exc = StepTimeoutError(f"步骤执行超时: 超过 {timeout} 秒")
    exc.diagnostic = {"step_count": step_count, "timeout_seconds": timeout,
                      "cancel_requested": True, "thread_alive_after_cleanup": False}
    return exc


class TestProgressedTimeout:
    @staticmethod
    def _runner(*, max_retries=1, scale=1.5, step_retries=1):
        config = RunnerConfig(
            output_dir="test_results", max_retries=max_retries,
            step_timeout_retries=step_retries, step_retry_backoff=0.0,
            step_retry_backoff_cap=0.0, progressed_timeout_retry_scale=scale,
            crash_evidence=False,
        )
        return TestRunner(config=config, agent=_make_agent())

    @staticmethod
    def _script(runner, outcomes):
        """按调用顺序返回/抛出 outcomes；记录每次调用拿到的步骤超时。"""
        seen: list[int] = []
        queue = list(outcomes)

        def _fake(action, timeout):
            seen.append(timeout)
            item = queue.pop(0) if queue else AgentResult(steps=1)
            if isinstance(item, BaseException):
                raise item
            return item

        runner._run_agent_with_timeout = _fake
        return seen

    @staticmethod
    def _case(n=3, step_timeout=60, case_timeout=300):
        steps = [TestStep(action=f"步骤{i + 1}", timeout=step_timeout, screenshot_after=False)
                 for i in range(n)]
        case = _make_case(steps=steps)
        case.timeout = case_timeout
        return case

    # ---- 步骤级 ----

    def test_progressed_timeout_skips_step_retry_and_backfills_steps(self):
        runner = self._runner()
        seen = self._script(runner, [_timeout_exc(5), AgentResult(steps=1)])
        res = runner._execute_step(TestStep(action="打开设置", timeout=60))
        assert seen == [60]                       # 没有步骤级重试
        assert res.status == StepStatus.ERROR
        assert res.error_message == "步骤执行超时"
        assert res.agent_steps == 5               # F3：回填 step_count，分类器判 step_timeout

    @pytest.mark.parametrize("step_count", [1, 0, None])
    def test_stalled_or_unknown_timeout_still_retries(self, step_count):
        runner = self._runner()
        seen = self._script(runner, [_timeout_exc(step_count), AgentResult(steps=2)])
        res = runner._execute_step(TestStep(action="打开设置", timeout=60))
        assert seen == [60, 60]                   # 保持现有步骤级重试
        assert res.status == StepStatus.PASSED

    def test_threshold_zero_disables_progress_check(self):
        runner = self._runner()
        runner.config.progressed_timeout_min_steps = 0
        seen = self._script(runner, [_timeout_exc(9), AgentResult(steps=2)])
        runner._execute_step(TestStep(action="打开设置", timeout=60))
        assert seen == [60, 60]

    # ---- 用例级 ----

    def test_case_retry_relaxes_only_the_timed_out_step(self):
        runner = self._runner()
        seen = self._script(runner, [
            AgentResult(steps=1), _timeout_exc(7),                      # 第 1 次：第 2 步有进展超时
            AgentResult(steps=1), AgentResult(steps=3), AgentResult(steps=1),  # 重试全过
        ])
        case = self._case()
        res = runner.run_case(case)
        assert res.status == CaseStatus.PASSED
        assert seen == [60, 60, 60, 90, 60]       # 只有第 2 步 ×1.5，且首次没有步骤级重试
        rec = res.retry_records[0]
        assert rec["retry_reason"] == "progressed_step_timeout"
        assert rec["failed_step_index"] == 1 and rec["relaxed_step_index"] == 1
        assert rec["original_timeout"] == 60 and rec["effective_timeout"] == 90
        assert rec["capped_by_case_budget"] is False and rec["result"] == "passed"
        # 报告口径：只留最后一次，步骤仍指向原始步骤
        assert len(res.step_results) == 3
        assert res.step_results[1].step is case.steps[1]
        assert res.step_results[1].metadata["relaxed_timeout"]["effective_timeout"] == 90

    def test_relaxed_timeout_capped_by_case_remaining_budget(self):
        runner = self._runner()
        seen = self._script(runner, [_timeout_exc(4), AgentResult(steps=1)])
        res = runner.run_case(self._case(n=1, step_timeout=60, case_timeout=80))
        rec = res.retry_records[0]
        assert rec["scaled_timeout"] == 90
        assert 60 <= rec["effective_timeout"] <= 80 and rec["effective_timeout"] == seen[1]
        assert rec["capped_by_case_budget"] is True
        assert rec["case_remaining"] is not None and rec["case_remaining"] <= 80

    def test_relaxed_timeout_never_below_original(self):
        runner = self._runner()
        seen = self._script(runner, [_timeout_exc(4), AgentResult(steps=1)])
        runner.run_case(self._case(n=1, step_timeout=60, case_timeout=30))
        assert seen == [60, 60]

    def test_scale_one_means_no_relaxation(self):
        runner = self._runner(scale=1.0)
        seen = self._script(runner, [_timeout_exc(4), AgentResult(steps=1)])
        res = runner.run_case(self._case(n=1))
        assert seen == [60, 60]
        rec = res.retry_records[0]
        assert rec["retry_reason"] == "progressed_step_timeout"
        assert rec["relaxed_step_index"] is None and rec["effective_timeout"] is None

    def test_stalled_timeout_case_retry_not_relaxed(self):
        runner = self._runner()
        seen = self._script(runner, [
            _timeout_exc(1), _timeout_exc(1),     # 第 1 次：步骤级重试后仍卡住
            AgentResult(steps=1),                 # 用例级重试通过
        ])
        res = runner.run_case(self._case(n=1))
        assert seen == [60, 60, 60]
        assert res.status == CaseStatus.PASSED
        assert res.retry_records[0]["retry_reason"] == "stalled_step_timeout"
        assert res.retry_records[0]["relaxed_step_index"] is None

    def test_non_timeout_failure_reason_keeps_status_value(self):
        runner = self._runner()
        self._script(runner, [RuntimeError("boom"), AgentResult(steps=1)])
        res = runner.run_case(self._case(n=1))
        assert res.retry_records[0]["retry_reason"] == "error"

    def test_retry_records_in_report_dict(self):
        from autoglm_test.reporter import TestReporter
        runner = self._runner()
        self._script(runner, [_timeout_exc(4), AgentResult(steps=1)])
        res = runner.run_case(self._case(n=1))
        d = TestReporter._case_result_to_dict(res)
        assert d["retry_records"][0]["retry_reason"] == "progressed_step_timeout"
        no_retry = self._runner()
        self._script(no_retry, [AgentResult(steps=1)])
        assert TestReporter._case_result_to_dict(no_retry.run_case(self._case(n=1)))[
            "retry_records"] == []


class TestAdbTimeoutMessage:
    def test_adb_run_timeout_message_keeps_command(self, monkeypatch):
        import subprocess as sp
        import autoglm_test.runner as runner_module

        def _raise(*a, **k):
            raise sp.TimeoutExpired(cmd="adb", timeout=5)

        monkeypatch.setattr(runner_module.subprocess, "run", _raise)
        runner = TestRunner(config=RunnerConfig(output_dir="test_results"), agent=_make_agent())
        with pytest.raises(StepTimeoutError) as ei:
            runner._adb_run(["shell", "input", "keyevent", "3"], 5, "@adb:home")
        assert str(ei.value) == "@adb 指令执行超时: 超过 5 秒（@adb:home）"

    def test_adb_step_timeout_keeps_original_error(self):
        runner = TestRunner(config=RunnerConfig(output_dir="test_results"), agent=_make_agent())

        def _boom(action, timeout):
            raise StepTimeoutError(f"@adb 指令执行超时: 超过 {timeout} 秒（{action}）")

        runner._run_adb_shortcut = _boom
        res = runner._execute_step(TestStep(action="@adb:home", timeout=5, screenshot_after=False))
        assert res.status == StepStatus.ERROR
        assert res.error_message.startswith("@adb 指令执行超时: 超过 5 秒")
        assert res.agent_steps == 0
