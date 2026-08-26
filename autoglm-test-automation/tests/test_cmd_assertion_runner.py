# -*- coding: utf-8 -*-
"""命令断言接进 runner 后的行为契约（与 test_cmd_assertion.py 分工：那边纯解析/判定）。

独立成文件而不是塞进 test_runner.py：后者当前整体是红的（引用了尚未合入的实现），
本次改动的验证不该被那些噪声埋掉。

守住的契约（每一条对应一个真问题）：
  1. 判定不成立 → **FAILED**（业务失败、enforcing 下能拦门禁）。
     原来把 `test` 塞进 shell 的写法退出码非零 → ERROR → failure_classifier 归
     platform_failure、blocks_gate=False，真 bug 门禁放行。
  2. confidence == 1.0 —— 低于 0.6 会被归 assert_unresolved「未有效验证」。
  3. **不需要 assertion_checker、不需要截图**：判据是命令输出，不是画面。
  4. 非零退出码不算执行失败（`dumpsys | grep` 找不到就退出 1）。
  5. 设备掉线仍归平台问题（DeviceConnectionError），不冒充业务失败。
  6. 幂等前置用命令断言时只读一次，不白等轮询窗口。
"""
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from autoglm_test.exceptions import DeviceConnectionError, StepTimeoutError  # noqa: E402
from autoglm_test.loader import TestCaseLoader                                # noqa: E402
from autoglm_test.models import (                                            # noqa: E402
    Priority,
    RunnerConfig,
    StepStatus,
    TestCase,
    TestStep,
)
from autoglm_test.runner import TestRunner                                   # noqa: E402


class _Proc:
    """subprocess.run 的最小返回替身。"""

    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


@pytest.fixture()
def runner(monkeypatch):
    """TestRunner（不注入 assertion_checker —— 命令断言不该依赖它），并拦掉 sleep。"""
    import autoglm_test.runner as runner_module

    monkeypatch.setattr(runner_module.time, "sleep", lambda s: None)
    r = TestRunner(RunnerConfig(device_id="dev-1", max_retries=0))
    r.screenshot_manager = None      # 命令断言不该截图；置空能证明这一点
    assert r.assertion_checker is None
    return r


def _stub_adb(monkeypatch, procs, calls=None):
    """把 subprocess.run 换成按序返回 procs 的替身（末项重复用于轮询）。"""
    seq = list(procs)
    seen = calls if calls is not None else []

    def fake_run(cmd, **kwargs):
        seen.append(list(cmd))
        return seq[min(len(seen) - 1, len(seq) - 1)]

    monkeypatch.setattr(subprocess, "run", fake_run)
    return seen


def _step(assertion, action='@adb:shell echo noop', **kwargs):
    return TestStep(
        action=action, assertion=assertion, screenshot_after=False, **kwargs
    )


class TestVerdictMapping:
    """判定结果 → 步骤状态的映射（本次改动的核心价值）。"""

    def test_成立记passed且置信度为1(self, runner, monkeypatch):
        _stub_adb(monkeypatch, [_Proc(0, "1\n")])
        result = runner._execute_step(
            _step("@adb:shell settings get global bluetooth_on => eq 1")
        )
        assert result.status == StepStatus.PASSED
        assert result.assert_result is not None
        assert result.assert_result.passed is True
        # < 0.6 会被 failure_classifier 归成 assert_unresolved「未有效验证」
        assert result.assert_result.confidence == 1.0

    def test_不成立记failed而不是error(self, runner, monkeypatch):
        """FAILED=业务失败可拦门禁；ERROR 会被归平台问题、门禁放行 —— 差别就是真 bug 能不能拦住。"""
        _stub_adb(monkeypatch, [_Proc(0, "2\n")])
        result = runner._execute_step(
            _step("@adb:shell settings get global bluetooth_on => eq 0 within 0")
        )
        assert result.status == StepStatus.FAILED
        assert result.status != StepStatus.ERROR
        assert result.error_message is None      # 不是执行异常，没有 error_message
        assert result.assert_result.passed is False
        assert result.assert_result.confidence == 1.0
        assert "实际='2'" in result.assert_result.explanation

    def test_范围断言(self, runner, monkeypatch):
        _stub_adb(monkeypatch, [_Proc(0, "95\n")])
        ok = runner._execute_step(
            _step("@adb:shell cmd battery get level => range 20..100")
        )
        assert ok.status == StepStatus.PASSED

        _stub_adb(monkeypatch, [_Proc(0, "  level: 7\n")])
        bad = runner._execute_step(
            _step("@adb:shell cmd battery get level => range 20..100 within 0")
        )
        assert bad.status == StepStatus.FAILED
        assert "实际=7" in bad.assert_result.explanation

    def test_多数字输出记error而不是判错(self, runner, monkeypatch):
        """真机 dumpsys battery 首个数字是 Max charging current，猜它会静默比错对象。

        记 ERROR（归平台问题、不拦门禁）而不是给出一个错的 PASS/FAIL。
        """
        _stub_adb(monkeypatch, [_Proc(0, "  Max charging current: 900000\n  level: 95\n")])
        result = runner._execute_step(
            _step("@adb:shell dumpsys battery => range 1..100 within 0")
        )
        assert result.status == StepStatus.ERROR
        assert "无法确定该用哪个" in (result.error_message or "")
        assert "cmd battery get level" in (result.error_message or "")


class TestNoModelNoScreenshot:
    """命令断言必须完全绕开视觉链路。"""

    def test_没有assertion_checker也能判(self, runner, monkeypatch):
        _stub_adb(monkeypatch, [_Proc(0, "1")])
        result = runner._execute_step(_step("@adb:getprop sys.boot_completed => eq 1"))
        assert runner.assertion_checker is None
        assert result.status == StepStatus.PASSED

    def test_不产生截图(self, runner, monkeypatch):
        _stub_adb(monkeypatch, [_Proc(0, "1")])
        result = runner._execute_step(_step("@adb:shell x => eq 1"))
        assert result.screenshots == []

    def test_视觉断言仍走原路径(self, runner, monkeypatch):
        """自然语言断言在没有 checker 时保持既有行为：不判、assert_result 为 None。"""
        _stub_adb(monkeypatch, [_Proc(0, "")])
        result = runner._execute_step(_step("蓝牙开关已关闭"))
        assert result.assert_result is None


class TestExitCodeIsData:
    def test_采集用check_false(self, runner, monkeypatch):
        """必须 check=False：check=True 会把 grep 找不到的退出码 1 抛成执行失败。"""
        seen = {}

        def fake_run(cmd, **kwargs):
            seen.update(kwargs)
            return _Proc(1, "", "")

        monkeypatch.setattr(subprocess, "run", fake_run)
        out = runner._adb_capture(["shell", "x"], 10, "@adb:shell x => empty")
        assert seen["check"] is False
        assert out.exit_code == 1

    def test_非零退出码不算执行失败(self, runner, monkeypatch):
        """`dumpsys x | grep y` 找不到就退出 1，在 empty 语义下是正常数据。"""
        _stub_adb(monkeypatch, [_Proc(1, "", "")])
        result = runner._execute_step(
            _step("@adb:shell dumpsys foo | grep bar => empty")
        )
        assert result.status == StepStatus.PASSED

    def test_管道命令整条交给设备侧sh(self, runner, monkeypatch):
        calls = _stub_adb(monkeypatch, [_Proc(0, "mCurrentFocus=Launcher")])
        runner._execute_step(
            _step("@adb:shell dumpsys window | grep mCurrentFocus => contains Launcher")
        )
        # 最后一次调用是断言读值：管道必须在同一个参数里，拆开会被 adb 当自己的参数
        assert calls[-1] == [
            "adb", "-s", "dev-1", "shell", "dumpsys window | grep mCurrentFocus"
        ]


class TestPlatformProblemsStayPlatform:
    def test_设备掉线抛DeviceConnectionError(self, runner, monkeypatch):
        """设备掉线是实验室问题，不能冒充业务失败去拦研发的 MR。"""
        _stub_adb(monkeypatch, [_Proc(1, "", "error: device offline")])
        with pytest.raises(DeviceConnectionError):
            runner._execute_step(_step("@adb:shell x => eq 1"))

    def test_命令超时记error(self, runner, monkeypatch):
        def fake_run(cmd, **kwargs):
            raise subprocess.TimeoutExpired(cmd, 5)

        monkeypatch.setattr(subprocess, "run", fake_run)
        result = runner._execute_step(_step("@adb:shell x => eq 1"))
        assert result.status == StepStatus.ERROR
        assert "超时" in (result.error_message or "")

    def test_写法不合法记error(self, runner, monkeypatch):
        """正常应在 loader 校验期就被拦住；跑到运行期也要报清楚，而不是静默通过。"""
        _stub_adb(monkeypatch, [_Proc(0, "1")])
        result = runner._execute_step(_step("@adb:shell settings get global bluetooth_on"))
        assert result.status == StepStatus.ERROR
        assert "分隔符" in (result.error_message or "")


class TestIdempotentPrecheck:
    def test_目标态已成立则跳过动作(self, runner, monkeypatch):
        """toggle 类步骤的幂等：靠读值判断，不用截图问模型。"""
        calls = _stub_adb(monkeypatch, [_Proc(0, "1")])
        result = runner._execute_step(
            _step("@adb:shell settings get global bluetooth_on => eq 1",
                  action="@adb:shell svc bluetooth enable"),
            idempotent=True,
        )
        assert result.status == StepStatus.SKIPPED
        assert "幂等跳过" in result.assert_result.explanation
        # 只读了一次值，没执行 action
        assert len(calls) == 1

    def test_未成立则正常执行动作(self, runner, monkeypatch):
        calls = _stub_adb(monkeypatch, [_Proc(0, "0"), _Proc(0, ""), _Proc(0, "1")])
        result = runner._execute_step(
            _step("@adb:shell settings get global bluetooth_on => eq 1",
                  action="@adb:shell svc bluetooth enable"),
            idempotent=True,
        )
        assert result.status == StepStatus.PASSED
        assert len(calls) >= 3      # 前置读值 + 执行 action + 断言读值

    def test_前置检查只读一次不吃轮询窗口(self, runner, monkeypatch):
        """前置问的是"现在是否已成立"，不是"等它成立"。

        断言写了 within 30：若前置也照常轮询，它会在窗口内读到第二个值 "1" 而误判
        「已达成」→ 跳过真实动作，且每个未达成的步骤都白等一个窗口。
        """
        calls = _stub_adb(monkeypatch, [_Proc(0, "0"), _Proc(0, "1")])
        runner._run_adb_shortcut = lambda action, timeout: 0   # 隔离 action 执行
        result = runner._execute_step(
            _step("@adb:shell settings get global bluetooth_on => eq 1 within 30",
                  action="@adb:shell svc bluetooth enable"),
            idempotent=True,
        )
        assert result.status == StepStatus.PASSED       # 动作真的执行了，不是被跳过
        assert result.status != StepStatus.SKIPPED
        # 恰好两次读值：前置一次（读到 0，不轮询）+ 动作后正式断言一次（读到 1）
        assert len(calls) == 2
        assert calls[0][-1] == "settings get global bluetooth_on"


class TestLoaderValidation:
    """写错的断言要在**加载期**报出来，而不是跑到那一步才 ERROR。"""

    def _case(self, assertion):
        return TestCase(
            id="SF-202508-000001-01",
            name="示例",
            steps=[TestStep(action="@adb:home", assertion=assertion)],
            priority=Priority.P0,
        )

    def test_合法断言无错误(self):
        errors = TestCaseLoader().validate(
            self._case("@adb:shell settings get global bluetooth_on => eq 1")
        )
        assert errors == []

    @pytest.mark.parametrize(
        "assertion, keyword",
        [
            ("@adb:shell settings get global bluetooth_on", "分隔符"),
            ("@adb:shell x => equals 1", "未支持的 matcher"),
            ("@adb:shell x => range 20-100", "lo..hi"),
            ("@adb:push a b => eq 1", "不支持的命令类型"),
        ],
    )
    def test_非法断言在校验期报错(self, assertion, keyword):
        errors = TestCaseLoader().validate(self._case(assertion))
        assert len(errors) == 1
        assert "命令断言写法不合法" in errors[0]
        assert keyword in errors[0]

    def test_自然语言断言不受影响(self):
        errors = TestCaseLoader().validate(self._case("蓝牙开关已关闭，状态显示为关"))
        assert errors == []


class TestAssertionLintSkipsCmdAssertion:
    """命令断言不该被视觉断言的 lint 规则误报。

    那四条规则全是针对视觉裁判的（并列项多/开放列举/需滚动/过长 → 模型判否）。
    命令断言判据是确定值、不存在这类假失败，一条 60+ 字的
    `@adb:shell settings get global xos_launcher_text_color => eq -14277082 within 10`
    套 too_long 会被判有问题 —— 而它恰恰是 lint 自己推荐的改写方向。
    误报一旦出现，研发就会整体忽略 lint 输出。

    注意这里的样例**不能再用**
    `@adb:shell dumpsys window | grep mCurrentFocus => contains Launcher`：
    该写法已被 `window_focus_in_assertion` 规则明令禁止（用窗口焦点冒充页面判定，
    焦点在前台≠页面渲染正常），本用例断言"无任何 issue"会与那条规则直接冲突。
    换成 settings get 这类真正的系统状态命令，测试意图不变。
    """

    def test_命令断言不报too_long(self):
        from autoglm_test import assertion_lint

        long_cmd = (
            "@adb:shell settings get global xos_launcher_text_color "
            "=> eq -14277082 within 10"
        )
        assert len(long_cmd) > assertion_lint.MAX_ASSERTION_CHARS
        assert assertion_lint.lint_assertion(long_cmd) == []

    def test_命令断言不报并列项过多(self):
        from autoglm_test import assertion_lint

        cmd = "@adb:shell settings get global a,b,c,d => not_empty"
        assert assertion_lint.lint_assertion(cmd) == []

    def test_自然语言断言仍被检查(self):
        from autoglm_test import assertion_lint

        issues = assertion_lint.lint_assertion(
            "成功进入系统设置主界面，显示网络、显示、电池等设置项列表"
        )
        assert issues, "自然语言断言的既有规则不能被顺带关掉"

    def test_命令断言不计入checked条数(self):
        from autoglm_test import assertion_lint

        report = assertion_lint.lint_cases([
            {
                "id": "SF-202508-000001-01",
                "steps": [
                    {"action": "a", "assertion": "@adb:shell x => eq 1"},
                    {"action": "b", "assertion": "页面顶部显示标题"},
                ],
            }
        ])
        assert report.checked == 1
        assert report.ok
