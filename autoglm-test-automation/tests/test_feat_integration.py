"""跨 FEAT 接缝集成测试：需求 A（Tap Guard / Early Stop）× 需求 B（Crash/ANR 证据）。

各自的单元/集成测试（test_agent_hooks.py、test_crash_evidence_runner.py）都把另一侧替身化：
A27 用 lambda 顶掉 _execute_step 造 hook 明细，R 组用 MagicMock agent（不可挂接、无 hook）。
这里让真实代理（FakePhoneAgent 可挂接）与真实证据采集在同一次 run_case 里跑，覆盖接缝：
- Agent 的 Launch 动作 → AgentHookHandle.after_execute → runner._note_evidence_package(pkg, "agent_launch")
  → 证据上下文登记被测包 → 改判；
- _execute_step 包装层先写回 hook 字段、再做前台采样；run_case 包装层改判后再裁 raw_data 预算，
  hook 明细与合成步骤、证据摘要共用 2KB；
- report.json 里步骤扁平键与用例 crash_evidence 键同时恒在。

adb 全部替身化（不碰真机），不执行 logcat -c；夹具沿用两份测试文件的合成夹具。
"""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from autoglm_test import assertion as assertion_mod
from autoglm_test import crash_evidence as ce
from autoglm_test import runner as runner_mod
from autoglm_test.models import CaseStatus, RunnerConfig, StepStatus, TestStep
from autoglm_test.reporter import TestReporter
from autoglm_test.runner import TestRunner
from tests.test_agent_hooks import (
    NEAR_MISS, ON_ROW, FakeAdb, FakeChecker, FakePhoneAgent, FakeShots, _ar, do, finish,
)
from tests.test_crash_evidence_runner import (
    SETTINGS, T31, RunnerAdb, Shots, _variable_bytes, case, checker, crash_listing,
    crash_print, first_bad, java_logcat, launch, synth,
)

pytestmark = pytest.mark.real_crash_evidence


@pytest.fixture(autouse=True)
def _isolate(monkeypatch):
    """进程级状态清零 + 去掉 launch 的 settle 等待（同两份源测试文件的 autouse 夹具）。"""
    monkeypatch.setattr(assertion_mod, "_last_throttle_at", None)
    runner_mod._HOOK_SESSION_WARNED.clear()
    for name in list(__import__("os").environ):
        if name.startswith("AUTOGLM_AGENT_"):
            monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(runner_mod.time, "sleep", lambda s: None)
    monkeypatch.setenv("AUTOGLM_LAUNCH_SETTLE_MS", "1")
    monkeypatch.delenv("AUTOGLM_API_KEY", raising=False)


class HookCrashAdb(RunnerAdb):
    """uiautomator dump 交给 FakeAdb（Tap Guard 三段输出），其余命令按 RunnerAdb 分派。"""

    def __init__(self, *, crash: bool = True, **kw):
        if crash:
            kw.setdefault("logcat", java_logcat())
            kw.setdefault("listing", crash_listing())
            kw.setdefault("prints", {(T31, "data_app_crash"): crash_print()})
        super().__init__(**kw)
        self.dumper = FakeAdb()

    def run(self, args, timeout, action):
        if args and "uiautomator dump" in args[-1]:
            assert "logcat -c" not in " ".join(args)
            return self.dumper.run(args, timeout, action)
        return super().run(args, timeout, action)


def make_runner(tmp_path, agent, adb, *, chk=None, shots=None, **cfg) -> TestRunner:
    config = RunnerConfig(output_dir=str(tmp_path), max_retries=0, step_timeout_retries=0,
                          case_home_reset=False, **cfg)
    r = TestRunner(config=config, agent=agent, assertion_checker=chk or checker(),
                   screenshot_manager=shots or Shots(), screen_record_manager=MagicMock())
    adb.install(r)
    return r


def agent_rows(res):
    return [sr for sr in res.step_results if sr.action_kind == "agent"]


# ---------------------------------------------------------------------------
# Agent Launch → agent_launch 被测包来源
# ---------------------------------------------------------------------------

class TestAgentLaunchSeam:
    def test_agent_launch_registers_package_and_overrides(self, tmp_path):
        agent = FakePhoneAgent([do("Launch", app="设置"), finish()])
        a = HookCrashAdb()
        r = make_runner(tmp_path, agent, a, agent_early_stop=False)
        res = r.run_case(case([TestStep(action="打开设置", assertion="进入设置首页")]))
        # 没有 @adb:launch、前台采样为空：被测包只能来自 Agent 的 Launch
        assert res.crash_evidence["test_packages"][SETTINGS] == ["agent_launch"]
        assert res.status == CaseStatus.FAILED
        s = synth(res)
        assert first_bad(res) is s and s.assert_result.confidence == 1.0
        assert s.error_message.startswith(f"CRASH_DETECTED: crash {SETTINGS}:")
        # 代理已卸下，ctx 已清空
        assert type(agent.action_handler).__name__ == "FakeActionHandler"
        assert r._crash_ctx is None

    def test_agent_launch_needs_hook_session(self, tmp_path, monkeypatch):
        """现状口径（design §4.4）：agent_launch 由 Tap Guard 代理登记，A 侧两开关全关时不登记。"""
        monkeypatch.setenv("AUTOGLM_AGENT_TAP_GUARD", "0")
        monkeypatch.setenv("AUTOGLM_AGENT_EARLY_STOP", "0")
        agent = FakePhoneAgent([do("Launch", app="设置"), finish()])
        res = make_runner(tmp_path, agent, HookCrashAdb()).run_case(
            case([TestStep(action="打开设置", assertion="进入设置首页")]))
        assert SETTINGS not in res.crash_evidence["test_packages"]
        assert res.status == CaseStatus.PASSED
        assert res.crash_evidence["decisive"] is False

    def test_failed_launch_not_registered(self, tmp_path, monkeypatch):
        agent = FakePhoneAgent([do("Launch", app="设置"), finish()])
        real_execute = agent.action_handler.execute

        def execute(action, w, h):
            res = real_execute(action, w, h)
            if action.get("action") == "Launch":
                res.success = False
            return res

        agent.action_handler.execute = execute
        res = make_runner(tmp_path, agent, HookCrashAdb(), agent_early_stop=False).run_case(
            case([TestStep(action="打开设置", assertion="进入设置首页")]))
        assert SETTINGS not in res.crash_evidence["test_packages"]
        assert res.status == CaseStatus.PASSED


# ---------------------------------------------------------------------------
# Tap Guard 明细 × 崩溃改判：包装层顺序、预算共用、报告键
# ---------------------------------------------------------------------------

SORT_STEP = dict(action="点击排序按钮", assertion="排序菜单可见")


class TestHookMetadataWithOverride:
    def _run(self, tmp_path, **cfg):
        agent = FakePhoneAgent([NEAR_MISS, ON_ROW, finish()])
        a = HookCrashAdb()
        r = make_runner(tmp_path, agent, a, agent_early_stop=False, **cfg)
        res = r.run_case(case([launch(), TestStep(**SORT_STEP)]))
        return res, agent, a

    def test_blocked_metadata_survives_override(self, tmp_path):
        res, agent, a = self._run(tmp_path)
        assert res.status == CaseStatus.FAILED
        assert [sr.status for sr in res.step_results] == [
            StepStatus.PASSED, StepStatus.PASSED, StepStatus.FAILED]
        assert res.step_results[-1].executor == ce.SYNTHETIC_EXECUTOR   # 无坏步骤 → 追加末尾
        [row] = agent_rows(res)
        assert row.tap_guard_blocked == 1 and row.early_stopped is False
        assert row.metadata["tap_guard"]["ev"][0]["v"] == "blocked"
        assert agent.action_handler.taps == [(540, 415)]
        # 包装层：hook 写回后才做前台采样，Agent 步骤采样 1 次、@adb 步骤 0 次
        assert len(a.focus_samples) == 1
        assert len(a.dumper.dump_cmds) == 2              # 被拦的一次 + 放行的一次

        cr = TestReporter._case_result_to_dict(res)
        assert cr["status"] == "failed" and cr["crash_evidence"]["overridden"] is True
        assert "snippets" not in cr["crash_evidence"]
        for sd in cr["step_results"]:
            assert {"tap_guard_blocked", "early_stopped"} <= set(sd)
        s_b, synth_b, hooks = _variable_bytes(cr)
        assert s_b <= 768 and synth_b <= 1024 and s_b + synth_b + hooks <= 2048
        assert hooks > 0                                 # 余量够，明细保留

    def test_squeezed_budget_drops_hook_metadata_keeps_flat(self, tmp_path, monkeypatch):
        monkeypatch.setattr(ce, "CASE_EXTRA_MAX_BYTES", 1)
        res, _, _ = self._run(tmp_path)
        assert res.status == CaseStatus.FAILED
        [row] = agent_rows(res)
        assert row.tap_guard_blocked == 1
        assert "tap_guard" not in (row.metadata or {})
        cr = TestReporter._case_result_to_dict(res)
        assert not any(k in (sd.get("metadata") or {}) for sd in cr["step_results"]
                       for k in ("tap_guard", "early_stop"))

    def test_evidence_off_keeps_hooks_and_null_key(self, tmp_path, monkeypatch):
        monkeypatch.setenv("AUTOGLM_CRASH_EVIDENCE", "0")
        res, _, a = self._run(tmp_path)
        assert res.status == CaseStatus.PASSED and res.crash_evidence is None
        assert a.captures == [] and a.focus_samples == []
        [row] = agent_rows(res)
        assert row.tap_guard_blocked == 1 and "tap_guard" in row.metadata
        assert TestReporter._case_result_to_dict(res)["crash_evidence"] is None


# ---------------------------------------------------------------------------
# Early Stop × 崩溃改判
# ---------------------------------------------------------------------------

class TestEarlyStopWithOverride:
    def test_early_stopped_step_then_crash(self, tmp_path):
        agent = FakePhoneAgent([ON_ROW, ON_ROW, ON_ROW, finish()])
        chk = FakeChecker(probe=[_ar(True, 0.9, "菜单已展开")], formal=_ar(True, 0.95))
        r = make_runner(tmp_path, agent, HookCrashAdb(), chk=chk, shots=FakeShots(tmp_path),
                        agent_tap_guard=False)
        res = r.run_case(case([launch(), TestStep(**SORT_STEP)]))
        [row] = agent_rows(res)
        assert row.early_stopped is True and row.status == StepStatus.PASSED
        assert len(agent.model_client.requests) == 1
        assert res.status == CaseStatus.FAILED
        assert res.step_results[-1].executor == ce.SYNTHETIC_EXECUTOR
        cr = TestReporter._case_result_to_dict(res)
        agent_dict = cr["step_results"][1]
        assert agent_dict["early_stopped"] is True
        s_b, synth_b, hooks = _variable_bytes(cr)
        assert s_b + synth_b + hooks <= 2048
