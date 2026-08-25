"""`@luma:` 在 runner 里的接线：分发、基准跟踪、跨用例隔离、loader 校验。"""
from __future__ import annotations

import base64
import io
from datetime import datetime

import pytest

from autoglm_test.loader import TestCaseLoader
from autoglm_test.models import (
    CaseStatus,
    RunnerConfig,
    Screenshot,
    StepStatus,
    TestCase,
    TestStep,
)
from autoglm_test.runner import TestRunner


def _png_b64(rgb, size=(30, 30)) -> str:
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", size, rgb).save(buf, format="PNG")
    return base64.b64encode(buf.getvalue()).decode("ascii")


class _FakeShots:
    """按顺序吐出预置截图，模拟每步执行后的 get_latest()。"""

    def __init__(self, b64_list):
        self._list = list(b64_list)
        self._idx = -1
        self.captured = 0

    def set_context(self, *a, **kw):
        pass

    def capture(self, label):
        self.captured += 1
        self._idx = min(self._idx + 1, len(self._list) - 1)
        return self._current()

    def get_latest(self):
        return self._current()

    def _current(self):
        i = max(0, self._idx)
        return Screenshot(
            path="", label="s%d" % i, timestamp=datetime.now(),
            base64_content=self._list[i],
        )


class _NoAgent:
    """@luma: 与 @adb: 步骤都不该调 agent；调了就让测试失败。"""

    def run(self, action):
        raise AssertionError("不应调用 agent: %r" % action)

    def reset(self):
        pass


def _runner(tmp_path, shots, monkeypatch, max_retries=0):
    import autoglm_test.runner as rm

    class _Completed:
        returncode = 0
        stdout = ""
        stderr = ""

    monkeypatch.setattr(rm.subprocess, "run", lambda cmd, **kw: _Completed())
    monkeypatch.setattr(rm.time, "sleep", lambda s: None)
    cfg = RunnerConfig(output_dir=str(tmp_path), device_id="dev1",
                       max_retries=max_retries)
    return TestRunner(
        config=cfg, agent=_NoAgent(), assertion_checker=None,
        screenshot_manager=shots, screen_record_manager=None,
    )


BRIGHT = (112, 157, 211)   # 实测 OFF 态壁纸均值 → luma≈150
DARK = (79, 110, 148)      # 实测 ON  态壁纸均值 → luma≈105


class TestLumaDispatch:
    def test_absolute_assertion_passes_without_agent(self, tmp_path, monkeypatch):
        """@luma: 走确定性判定，不调 agent、不需要 assertion_checker。"""
        shots = _FakeShots([_png_b64(BRIGHT)])
        runner = _runner(tmp_path, shots, monkeypatch)
        step = TestStep(action="@adb:home",
                        assertion="@luma:0,0,1,1 => range 140..160", timeout=5)
        r = runner._execute_step(step)
        assert r.status == StepStatus.PASSED
        assert r.assert_result.confidence == 1.0

    def test_absolute_assertion_fails_out_of_range(self, tmp_path, monkeypatch):
        shots = _FakeShots([_png_b64(DARK)])
        runner = _runner(tmp_path, shots, monkeypatch)
        step = TestStep(action="@adb:home",
                        assertion="@luma:0,0,1,1 => range 140..160", timeout=5)
        r = runner._execute_step(step)
        assert r.status == StepStatus.FAILED

    def test_missing_baseline_fails_not_errors(self, tmp_path, monkeypatch):
        """首步就写 darker → 业务失败(FAILED)，不是 ERROR（不该被归平台问题）。"""
        shots = _FakeShots([_png_b64(DARK)])
        runner = _runner(tmp_path, shots, monkeypatch)
        step = TestStep(action="@adb:home",
                        assertion="@luma:0,0,1,1 => darker 15%", timeout=5)
        r = runner._execute_step(step)
        assert r.status == StepStatus.FAILED
        assert "没有可比的上一次采样" in r.assert_result.explanation


class TestBaselineTracking:
    def test_darker_detected_across_two_steps(self, tmp_path, monkeypatch):
        """复现线上场景：先采亮态作基准，下一步判变暗。"""
        shots = _FakeShots([_png_b64(BRIGHT), _png_b64(DARK)])
        runner = _runner(tmp_path, shots, monkeypatch)

        r1 = runner._execute_step(TestStep(
            action="@adb:home", assertion="@luma:0,0,1,1 => range 140..160", timeout=5))
        assert r1.status == StepStatus.PASSED

        r2 = runner._execute_step(TestStep(
            action="@adb:home", assertion="@luma:0,0,1,1 => darker 15%", timeout=5))
        assert r2.status == StepStatus.PASSED
        # explanation 要带上基准→当前与幅度，便于看报告时复核（线上实测约暗 30%）
        expl = r2.assert_result.explanation
        assert "149" in expl and "105" in expl
        assert "29." in expl or "30." in expl

    def test_brighter_detected_across_two_steps(self, tmp_path, monkeypatch):
        shots = _FakeShots([_png_b64(DARK), _png_b64(BRIGHT)])
        runner = _runner(tmp_path, shots, monkeypatch)
        runner._execute_step(TestStep(
            action="@adb:home", assertion="@luma:0,0,1,1 => range 95..115", timeout=5))
        r2 = runner._execute_step(TestStep(
            action="@adb:home", assertion="@luma:0,0,1,1 => brighter 15%", timeout=5))
        assert r2.status == StepStatus.PASSED

    def test_baseline_updates_even_on_failure(self, tmp_path, monkeypatch):
        """判否也要更新基准：下一步比的是"相对刚才那一屏"。

        只在通过时更新，会让连续两次变化里的第二次拿到过期基准而判错。
        """
        shots = _FakeShots([_png_b64(BRIGHT), _png_b64(DARK)])
        runner = _runner(tmp_path, shots, monkeypatch)
        # 首步写 darker → 无基准判否，但应把 150 记为基准
        r1 = runner._execute_step(TestStep(
            action="@adb:home", assertion="@luma:0,0,1,1 => darker 15%", timeout=5))
        assert r1.status == StepStatus.FAILED
        # 次步就能用上基准
        r2 = runner._execute_step(TestStep(
            action="@adb:home", assertion="@luma:0,0,1,1 => darker 15%", timeout=5))
        assert r2.status == StepStatus.PASSED

    def test_regions_do_not_share_baseline(self, tmp_path, monkeypatch):
        """不同区域各自记基准，互不串扰。"""
        shots = _FakeShots([_png_b64(BRIGHT), _png_b64(DARK)])
        runner = _runner(tmp_path, shots, monkeypatch)
        runner._execute_step(TestStep(
            action="@adb:home", assertion="@luma:0,0,1,0.5 => range 140..160", timeout=5))
        # 换区域 → 无基准
        r = runner._execute_step(TestStep(
            action="@adb:home", assertion="@luma:0,0.5,1,1 => darker 15%", timeout=5))
        assert r.status == StepStatus.FAILED
        assert "没有可比的上一次采样" in r.assert_result.explanation


class TestCaseIsolation:
    def test_tracker_reset_per_case(self, tmp_path, monkeypatch):
        """跨用例必须清基准，否则"变暗"会判到上一条用例的画面上。"""
        shots = _FakeShots([_png_b64(BRIGHT)])
        runner = _runner(tmp_path, shots, monkeypatch)
        runner.luma_tracker.set("0.0000,0.0000,1.0000,1.0000", 150.0)

        case = TestCase(
            id="LUMA-ISO", name="iso",
            steps=[TestStep(action="@adb:home",
                            assertion="@luma:0,0,1,1 => darker 15%", timeout=5)],
            timeout=30,
        )
        result = runner.run_case(case)
        # 基准被 reset → 首步无基准 → 判否（若未 reset 会误判为通过）
        assert result.status == CaseStatus.FAILED
        assert "没有可比的上一次采样" in result.step_results[0].assert_result.explanation


class TestLoaderValidation:
    """写错的 @luma: 必须在加载期被拦住 —— 跑到那一步才报错的代价太高：
    要等整轮冒烟走到该步才 ERROR，且会被归成平台问题。"""

    def _case(self, assertion: str) -> TestCase:
        return TestCase(
            id="SF-202608-000001-01", name="x",
            steps=[TestStep(action="a", assertion=assertion, timeout=5)],
            timeout=30,
        )

    def test_illegal_matcher_reported(self):
        errors = TestCaseLoader().validate(self._case("@luma:0,0,1,1 => dimmer 15%"))
        assert any("亮度断言写法不合法" in e for e in errors)

    def test_illegal_region_reported(self):
        errors = TestCaseLoader().validate(self._case("@luma:0,0,1 => darker 15%"))
        assert any("亮度断言写法不合法" in e for e in errors)

    def test_legal_luma_assertion_passes(self):
        errors = TestCaseLoader().validate(
            self._case("@luma:0.05,0.13,0.95,0.36 => darker 15%")
        )
        assert errors == []

    def test_plain_text_assertion_unaffected(self):
        """普通视觉断言不该被亮度校验碰到。"""
        assert TestCaseLoader().validate(self._case("开关呈蓝色开启状态")) == []


class TestLintSkipsLumaAssertion:
    """@luma: 不该被视觉断言 lint 挑刺。

    它的判据是确定性数值比较、不存在"模型判否"的假失败；而区域坐标里的逗号会被
    并列项规则数成 4 个"校验点"、整条又超 40 字，全是噪声。lint 一旦误报，
    研发就会整体忽略它的输出 —— 这与 @adb: 命令断言被跳过的理由一致。
    """

    def test_luma_assertion_produces_no_issues(self):
        from autoglm_test import assertion_lint

        assert assertion_lint.lint_assertion(
            "@luma:0.05,0.13,0.95,0.36 => darker 15%"
        ) == []

    def test_luma_assertion_not_counted_as_checked(self):
        """"检查 N 条"不该把跳过的算进去，否则看报告的人以为它们也过了体检。"""
        from autoglm_test import assertion_lint

        report = assertion_lint.lint_cases([{
            "id": "C1",
            "steps": [
                {"action": "a", "assertion": "@luma:0,0,1,1 => darker 15%"},
                {"action": "b", "assertion": "@adb:getprop x => eq 1"},
                {"action": "c", "assertion": "页面标题为 Home Screen Settings"},
            ],
        }])
        assert report.checked == 1        # 只有那条文字断言被检查

    def test_plain_assertion_still_linted(self):
        """确认跳过逻辑没把正常的视觉断言也放过。"""
        from autoglm_test import assertion_lint

        issues = assertion_lint.lint_assertion(
            "页面显示A、B、C、D、E 等五个选项且顶部标题为X并且底部有Y还有Z按钮可见"
        )
        assert issues
