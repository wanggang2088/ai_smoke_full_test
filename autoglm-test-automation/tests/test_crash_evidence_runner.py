"""Crash/ANR 证据 run_case 集成测试（design §8 R1–R17 + A27 端到端体积）。

全部用 RunnerAdb 替换 runner._adb_run / _adb_capture，不碰真机；夹具为合成夹具
（见 test_crash_evidence.py 文件头）。模块级 marker 让 conftest 不关证据采集。
时间约定：起点 12:00:00 +0800，终点 12:00:45（设备耗时 45s，host 耗时≈0，<60s 不触发 clock_skew），
事件放在 12:00:31（晚于 START_GRACE=20s）。
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from autoglm_test import crash_evidence as ce
from autoglm_test.assertion import AssertionChecker
from autoglm_test.cmd_assertion import CmdOutput
from autoglm_test.exceptions import DeviceConnectionError, StepTimeoutError
from autoglm_test.models import (
    AssertResult, CaseResult, CaseStatus, RunnerConfig, StepResult, StepStatus,
    TestCase, TestStep, TestSuite,
)
from autoglm_test.reporter import TestReporter
from autoglm_test.runner import AgentResult, TestRunner
from autoglm_test.screenshot import ScreenshotManager

pytestmark = pytest.mark.real_crash_evidence

FX = Path(__file__).parent / "fixtures" / "crash_evidence"
SETTINGS = "com.android.settings"
START_LINE = "1792555200 2026-10-21 12:00:00 +0800"
PRE_LINE = "1792555240 2026-10-21 12:00:40 +0800"
END_LINE = "1792555245 2026-10-21 12:00:45 +0800"
T31 = "2026-10-21 12:00:31"
CASE_ID = "SF-202610-000123-01"
LONG_DIR = ("aismoke_autoglm-test-automation_scripts_team_smoke_test_results_"
            "20261021_120000_run_0123456789abcdef_X6878_16306705AR100136")
WIN_SHOT = ("D:\\aismoke\\autoglm-test-automation\\scripts\\team_smoke\\test_results\\"
            "20261021_120000_run_0123456789abcdef\\16306705AR100136\\screenshots\\app-settings\\"
            "SF-202610-000123-01\\execution\\")


def fx(name: str) -> str:
    return (FX / name).read_text(encoding="utf-8")


def listing(*rows: tuple[str, str, str]) -> str:
    out = ["Drop box contents: 9 entries", "Max entries: 1000", ""]
    for head, tag, preview in rows:
        out += [f"{head} {tag} (text, 1000 bytes)", f"    {preview}"]
    return "\n".join(out) + "\n"


def crash_listing(head=T31, tag="data_app_crash", proc=SETTINGS) -> str:
    return listing((head, tag, f"Process: {proc}/PID: 12345/UID: 1000"))


def crash_print(head=T31, pkg=SETTINGS) -> str:
    return fx("dropbox_print_crash.txt").replace("2026-10-21 12:00:41", head).replace(SETTINGS, pkg)


def java_logcat(epoch="1792555231.123", pkg=SETTINGS) -> str:
    return fx("logcat_java_epoch.txt").replace("1792555241.123", epoch).replace(SETTINGS, pkg)


def crash_adb(pkg=SETTINGS, **kw) -> "RunnerAdb":
    return RunnerAdb(logcat=java_logcat(pkg=pkg), listing=crash_listing(proc=pkg),
                     prints={(T31, "data_app_crash"): crash_print(pkg=pkg)}, **kw)


def _kind(cmd: str) -> str:
    if cmd.startswith("date "):
        return "date"
    if cmd.startswith("logcat"):
        return "logcat"
    if "--print" in cmd:
        return "print"
    if cmd.startswith("dumpsys dropbox"):
        return "list"
    return "other"

class RunnerAdb:
    """替换 runner._adb_run / _adb_capture；按命令内容分派，记录全部调用。"""

    def __init__(self, *, dates=None, logcat="", listing_text="", listing=None, prints=None,
                 focus="", focus_exc=None, cap_exc=None, launch_error=False):
        self.dates = list(dates if dates is not None else [START_LINE, END_LINE])
        self.logcat = logcat
        self.listing = listing if listing is not None else listing_text
        self.prints = prints or {}
        self.focus = focus
        self.focus_exc = focus_exc
        self.cap_exc = cap_exc or {}
        self.launch_error = launch_error
        self.launched = ""
        self.captures: list[list[str]] = []
        self.runs: list[tuple[list[str], int, str]] = []
        self.order: list[str] = []

    def install(self, runner: TestRunner) -> "RunnerAdb":
        runner._adb_run = self.run
        runner._adb_capture = self.capture
        return self

    def kinds(self, kind: str) -> list[list[str]]:
        return [a for a in self.captures if _kind(a[-1]) == kind]

    @property
    def focus_samples(self) -> list[tuple[list[str], int, str]]:
        return [r for r in self.runs if r[2] == ce.FOCUS_ACTION]

    def capture(self, args, timeout, action):
        assert "logcat -c" not in " ".join(args)
        self.captures.append(list(args))
        k = _kind(args[-1])
        self.order.append(k)
        if k in self.cap_exc:
            raise self.cap_exc[k]
        if k == "date":
            item = self.dates.pop(0) if len(self.dates) > 1 else self.dates[0]
            if isinstance(item, BaseException):
                raise item
            return CmdOutput(0, item, "")
        if k == "logcat":
            return CmdOutput(0, self.logcat, "")
        if k == "print":
            m = re.search(r"--print '([^']+)' (\S+)", args[-1])
            return CmdOutput(0, self.prints.get((m.group(1), m.group(2)), ""), "")
        if k == "list":
            return CmdOutput(0, self.listing, "")
        return CmdOutput(0, "1", "")

    def run(self, args, timeout, action):
        joined = " ".join(args)
        assert "logcat -c" not in joined
        self.runs.append((list(args), timeout, action))
        if action == ce.FOCUS_ACTION:
            if self.focus_exc is not None:
                raise self.focus_exc
            return self.focus
        for marker, exc in (("boom_lost", DeviceConnectionError("device lost")),
                            ("boom_timeout", StepTimeoutError("@adb 指令执行超时")),
                            ("boom_offline", RuntimeError("error: device offline")),
                            ("boom_fail", RuntimeError("@adb 指令失败 returncode=1"))):
            if marker in joined:
                raise exc
        if "resolve-activity" in joined:
            return f"{args[-1]}/.Main"
        if "force-stop" in joined:
            self.launched = args[-1]
            return ""
        if "am start" in joined:
            return "Error: Activity not started" if self.launch_error else "Status: ok"
        if "mCurrentFocus" in joined:
            return f"  mCurrentFocus=Window{{1 u0 {self.launched}/.Main}}"
        if "sys.boot_completed" in joined:
            return "1"
        return ""


class Shots:
    """截图管理器替身：每次 capture 返回一条不同的（可很长的）路径。"""

    def __init__(self, prefix="/tmp/shot_"):
        self.prefix = prefix
        self.n = 0
        self.latest = None

    def set_context(self, case_id, step_label, module=""):
        pass

    def current_save_dir(self):
        return Path(self.prefix)

    def capture(self, label, **kw):
        self.n += 1
        self.latest = SimpleNamespace(path=f"{self.prefix}{self.n:03d}_{label}.png",
                                      base64_content="abc", label=label)
        return self.latest

    def get_latest(self):
        return self.latest


def checker(*results: bool) -> MagicMock:
    c = MagicMock(spec=AssertionChecker)
    seq = [AssertResult(passed=p, assertion="a", explanation="ok" if p else "判否",
                        confidence=0.9) for p in results] or [
        AssertResult(passed=True, assertion="a", explanation="ok", confidence=0.9)]
    c.check.side_effect = lambda *a, **k: seq.pop(0) if len(seq) > 1 else seq[0]
    return c


def make_runner(tmp_path, adb: RunnerAdb, *, max_retries=0, shots=None, chk=None,
                output_dir=None) -> TestRunner:
    agent = MagicMock()
    agent.run.return_value = AgentResult(steps=1)
    cfg = RunnerConfig(output_dir=str(output_dir or tmp_path), max_retries=max_retries,
                       step_timeout_retries=0, case_home_reset=False)
    r = TestRunner(config=cfg, agent=agent, assertion_checker=chk or checker(),
                   screenshot_manager=shots or Shots(), screen_record_manager=MagicMock())
    adb.install(r)
    return r


def case(steps, *, setup=None, precondition=None, teardown=None, timeout=300, cid=CASE_ID):
    return TestCase(id=cid, name="crash case", module="app-settings", steps=steps,
                    setup=setup or [], precondition=precondition or [],
                    teardown=teardown or [], timeout=timeout)


def launch(pkg=SETTINGS) -> TestStep:
    return TestStep(action=f"@adb:launch {pkg}", screenshot_after=False)


def agent_step(text="点击Display", assertion="进入 Display 页面", **kw) -> TestStep:
    return TestStep(action=text, assertion=assertion, **kw)


def adb(cmd: str) -> TestStep:
    return TestStep(action=f"@adb:shell {cmd}", screenshot_after=False)


@pytest.fixture(autouse=True)
def _fast(monkeypatch):
    import autoglm_test.runner as runner_module
    monkeypatch.setattr(runner_module.time, "sleep", lambda s: None)
    monkeypatch.setenv("AUTOGLM_LAUNCH_SETTLE_MS", "1")
    monkeypatch.delenv("AUTOGLM_API_KEY", raising=False)


def _load_classifier():
    override = os.environ.get("FANGZHOU_PLUGIN_SRC")
    rel = "fangzhou_smoke_plugin/failure_classifier.py"
    if override:
        p = Path(override)
        path = p if p.is_file() else (p / rel if (p / rel).exists() else p / "src" / rel)
    else:
        path = (Path(__file__).resolve().parents[3]
                / "方舟1.0-研发自测冒烟/04-工具/fangzhou-smoke-plugin/src" / rel)
    if not path.exists():
        pytest.skip(f"插件 failure_classifier 不存在: {path}")
    name = "_fz_failure_classifier_under_test"
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def first_bad(result: CaseResult) -> StepResult:
    return next(sr for sr in result.step_results if sr.status in (StepStatus.FAILED, StepStatus.ERROR))


def synth(result: CaseResult) -> StepResult:
    return next(sr for sr in result.step_results if sr.executor == ce.SYNTHETIC_EXECUTOR)

# ---------------------------------------------------------------------------
# R1–R5 采集与判定
# ---------------------------------------------------------------------------

class TestR1ToR5:
    def test_r1_date_argv_and_no_logcat_clear(self, tmp_path):
        a = RunnerAdb()
        r = make_runner(tmp_path, a)
        res = r.run_case(case([launch(), agent_step()]))
        assert a.captures[0] == ["shell", "date '+%s %Y-%m-%d %H:%M:%S %z'"]
        assert all("logcat -c" not in " ".join(c) for c in a.captures + [x[0] for x in a.runs])
        assert res.status == CaseStatus.PASSED
        assert res.crash_evidence["status"] == "ok" and res.crash_evidence["events"] == []
        assert r._crash_ctx is None and r._crash_evidence is None

    def test_r2_passed_launch_fatal_becomes_failed(self, tmp_path):
        r = make_runner(tmp_path, crash_adb())
        res = r.run_case(case([launch(), agent_step()]))
        assert res.status == CaseStatus.FAILED
        last = res.step_results[-1]
        assert last.executor == ce.SYNTHETIC_EXECUTOR and last.assert_result.confidence == 1.0
        assert first_bad(res) is last                         # 不依赖插件的断言
        assert res.crash_evidence["overridden"] is True
        assert res.crash_evidence["original_status"] == "passed"
        verdict = _load_classifier().classify_case(res)
        assert verdict.verdict == "business_failed"
        assert SETTINGS in verdict.detail and "java.lang.NullPointerException" in verdict.detail

    def test_r3_system_server_watchdog_without_test_packages(self, tmp_path):
        wd = fx("dropbox_print_watchdog.txt").replace("2026-10-21 12:00:55", T31)
        a = RunnerAdb(listing=listing((T31, "system_server_watchdog", "Process: system_server")),
                      prints={(T31, "system_server_watchdog"): wd})
        res = make_runner(tmp_path, a).run_case(case([TestStep(action="@adb:home",
                                                               screenshot_after=False)]))
        assert res.status == CaseStatus.FAILED
        assert synth(res).error_message == "CRASH_DETECTED: watchdog system_server: WATCHDOG"
        assert list(res.crash_evidence["test_packages"]) == ["system_server"]

    def test_r4_test_package_anr(self, tmp_path):
        anr = fx("dropbox_print_anr.txt").replace("2026-10-21 12:00:41", T31)
        a = RunnerAdb(listing=crash_listing(tag="data_app_anr"), prints={(T31, "data_app_anr"): anr})
        res = make_runner(tmp_path, a).run_case(case([launch(), agent_step()]))
        assert res.status == CaseStatus.FAILED
        s = synth(res)
        assert "Input dispatching timed out" in s.assert_result.explanation
        assert s.error_message == f"CRASH_DETECTED: anr {SETTINGS}: ANR"

    def test_r5_non_test_package_only_evidence(self, tmp_path):
        res = make_runner(tmp_path, crash_adb(pkg="com.other.app")).run_case(
            case([launch(), agent_step()]))
        assert res.status == CaseStatus.PASSED
        evs = res.crash_evidence["events"]
        assert evs and all(e["is_test_package"] is False for e in evs)
        assert res.crash_evidence["decisive"] is False


# ---------------------------------------------------------------------------
# R6 / R7 setup ERROR、超时、设备掉线
# ---------------------------------------------------------------------------

class TestR6R7:
    def test_r6_setup_launch_error_becomes_failed(self, tmp_path):
        a = crash_adb(launch_error=True)
        res = make_runner(tmp_path, a).run_case(case([agent_step()], setup=[launch()]))
        assert res.status == CaseStatus.FAILED
        assert res.step_results[0].executor == ce.SYNTHETIC_EXECUTOR
        assert res.step_results[1].status == StepStatus.ERROR
        assert res.crash_evidence["original_status"] == "error"
        assert _load_classifier().classify_case(res).verdict == "business_failed"

    def test_r7_step_timeout_error_becomes_failed(self, tmp_path):
        res = make_runner(tmp_path, crash_adb()).run_case(case([launch(), adb("boom_timeout")]))
        assert res.status == CaseStatus.FAILED
        assert res.step_results[1].executor == ce.SYNTHETIC_EXECUTOR
        # @adb 超时保留原始报错（不再覆盖成通用的"步骤执行超时"）
        assert res.step_results[2].error_message.startswith("@adb 指令执行超时")

    def test_r7_case_timeout_synthetic_appended(self, tmp_path):
        # launch 放 setup：setup 不受用例超时约束；用例超时预检在第 1 步前就命中 → 全部补 SKIPPED
        res = make_runner(tmp_path, crash_adb()).run_case(
            case([agent_step(), agent_step("点击返回")], setup=[launch()], timeout=1e-9))
        assert res.status == CaseStatus.FAILED
        assert res.step_results[-2].status == StepStatus.SKIPPED
        assert res.step_results[-1].executor == ce.SYNTHETIC_EXECUTOR
        assert res.crash_evidence["original_status"] == "error"

    def test_r7_device_offline_error_not_overridden(self, tmp_path):
        res = make_runner(tmp_path, crash_adb()).run_case(case([launch(), adb("boom_offline")]))
        assert res.status == CaseStatus.ERROR
        assert all(sr.executor != ce.SYNTHETIC_EXECUTOR for sr in res.step_results)
        assert "device_lost_no_override" in res.crash_evidence["notes"]

# ---------------------------------------------------------------------------
# R8 case 级重试
# ---------------------------------------------------------------------------

class TestR8Retry:
    def _run(self, tmp_path, a, steps=None, **kw):
        r = make_runner(tmp_path, a, max_retries=1)
        budgets = []
        orig = r._finish_crash_evidence

        def spy():
            ev = orig()
            budgets.append(r._crash_ctx.budget_used if r._crash_ctx else None)
            return ev
        r._finish_crash_evidence = spy
        res = r.run_case(case(steps or [adb("boom_fail")], setup=[launch()], **kw))
        return r, res, budgets

    def test_hit_blocks_retry_without_print(self, tmp_path):
        a = RunnerAdb(dates=[START_LINE, PRE_LINE, END_LINE], listing=crash_listing(),
                      prints={(T31, "data_app_crash"): crash_print()})
        r, res, budgets = self._run(tmp_path, a)
        r.agent.reset.assert_not_called()
        assert sum("force-stop" in " ".join(x[0]) for x in a.runs) == 1     # setup 只执行一次
        dates = [i for i, k in enumerate(a.order) if k == "date"]
        assert "print" not in a.order[dates[1]:dates[2]]                    # 预采集不 --print
        assert res.status == CaseStatus.FAILED and res.crash_evidence["retry_blocked"] is True
        assert budgets[0] <= ce.DEFAULT_BUDGET_SEC

    def test_no_hit_retries_normally(self, tmp_path):
        a = RunnerAdb()
        r, res, _ = self._run(tmp_path, a)
        assert r.agent.reset.call_count == 1
        assert sum("force-stop" in " ".join(x[0]) for x in a.runs) == 2
        assert res.status == CaseStatus.ERROR and res.crash_evidence["retry_blocked"] is False

    def test_final_date_failure_uses_pre_events(self, tmp_path):
        a = RunnerAdb(dates=[START_LINE, PRE_LINE, RuntimeError("date failed")],
                      listing=crash_listing())
        r, res, _ = self._run(tmp_path, a, steps=[adb("boom_timeout")])
        assert res.status == CaseStatus.FAILED
        ev = res.crash_evidence
        assert ev["status"] == "partial" and ev["reason"] == "final_collection_failed"
        assert ev["retry_blocked"] is True
        assert _load_classifier().classify_case(res).verdict == "business_failed"

    def test_pre_hit_later_non_decisive(self, tmp_path, caplog):
        late = fx("dropbox_print_anr_late.txt").replace("2026-10-21 12:00:05", T31)
        a = RunnerAdb(dates=[START_LINE, PRE_LINE, END_LINE], listing=crash_listing(tag="data_app_anr"),
                      prints={(T31, "data_app_anr"): late})
        with caplog.at_level("WARNING"):
            r, res, _ = self._run(tmp_path, a)
        r.agent.reset.assert_not_called()
        assert res.status == CaseStatus.ERROR                       # 不改判
        assert "retry_blocked_non_decisive" in res.crash_evidence["notes"]
        assert any(CASE_ID in rec.getMessage() and "非判定性" in rec.getMessage()
                   for rec in caplog.records)


# ---------------------------------------------------------------------------
# R9 失败隔离 / R12 录屏 / R13 掉线 / R14 前台采样 + 开关
# ---------------------------------------------------------------------------

class TestR9ToR14:
    @pytest.mark.parametrize("exc_kinds,status", [(("logcat", "list"), "failed"), (("logcat",), "partial")])
    def test_r9_collection_failures_keep_verdict(self, tmp_path, caplog, exc_kinds, status):
        a = crash_adb(cap_exc={k: RuntimeError("adb boom") for k in exc_kinds})
        with caplog.at_level("WARNING"):
            res = make_runner(tmp_path, a).run_case(case([launch(), agent_step()]))
        assert res.crash_evidence["status"] == status
        if status == "failed":
            assert res.status == CaseStatus.PASSED
        assert any(CASE_ID in rec.getMessage() for rec in caplog.records)

    def test_r12_record_kept_on_override(self, tmp_path):
        r = make_runner(tmp_path, crash_adb())
        r.run_case(case([launch(), agent_step()]))
        r.screen_record_manager.stop.assert_called_once_with(passed=False)

    def test_r13_device_connection_error_no_collection(self, tmp_path):
        a = crash_adb()
        r = make_runner(tmp_path, a)
        with pytest.raises(DeviceConnectionError):
            r.run_case(case([launch(), adb("boom_lost")]))
        assert [_kind(c[-1]) for c in a.captures] == ["date"]
        assert r._crash_ctx is None

    def test_r14_foreground_sampling_and_switch(self, tmp_path, monkeypatch):
        a = RunnerAdb(focus="  mCurrentFocus=Window{9 u0 com.android.settings/.Settings}")
        res = make_runner(tmp_path, a).run_case(
            case([TestStep(action="@adb:home", screenshot_after=False), agent_step()]))
        assert len(a.focus_samples) == 1
        assert res.crash_evidence["test_packages"][SETTINGS] == ["foreground"]
        monkeypatch.setenv("AUTOGLM_CRASH_EVIDENCE", "0")
        b = RunnerAdb()
        res2 = make_runner(tmp_path, b).run_case(case([launch(), agent_step()]))
        assert b.captures == [] and b.focus_samples == [] and res2.crash_evidence is None
        assert TestReporter._case_result_to_dict(res2)["crash_evidence"] is None


# ---------------------------------------------------------------------------
# R11 门禁跳过零采集；套件级步骤不采样
# ---------------------------------------------------------------------------

class TestR11Gates:
    def test_precondition_skip_zero_calls(self, tmp_path):
        a = RunnerAdb()
        res = make_runner(tmp_path, a).run_case(
            case([agent_step()], precondition=[adb("boom_fail")]))
        assert res.status == CaseStatus.SKIPPED and res.crash_evidence is None
        assert a.captures == [] and a.focus_samples == []

    @pytest.mark.parametrize("gate", ["_evaluate_platform_gate", "_evaluate_spd_gate"])
    def test_platform_and_spd_gate_zero_calls(self, tmp_path, gate):
        a = RunnerAdb()
        r = make_runner(tmp_path, a)
        c = case([agent_step()])
        skipped = CaseResult(case=c, status=CaseStatus.SKIPPED, step_results=[], duration=0.0,
                             skip_reason="gate")
        setattr(r, gate, lambda _c: skipped)
        res = r.run_case(c)
        assert res.crash_evidence is None and a.captures == [] and a.focus_samples == []

    def test_suite_teardown_and_next_precondition_not_sampled(self, tmp_path):
        a = RunnerAdb(focus="  mCurrentFocus=Window{9 u0 com.android.settings/.Settings}")
        r = make_runner(tmp_path, a)
        c1 = case([agent_step()], cid="SF-202610-000123-01")
        c2 = case([TestStep(action="@adb:home", screenshot_after=False)],
                  precondition=[agent_step("确认在桌面", "桌面可见")], cid="SF-202610-000124-01")
        suite = TestSuite(name="s", cases=[c1, c2], teardown=[agent_step("回到桌面", None)])
        with patch("autoglm_test.runner.TestCaseLoader") as ML:
            ML.return_value.load_suite.return_value = suite
            ML.return_value.validate_suite.return_value = []
            ML.return_value.duplicate_ids.return_value = {}
            r.run_suite("fake.yaml")
        assert len(a.focus_samples) == 1        # 只有 c1 的 Agent 步骤

# ---------------------------------------------------------------------------
# R10 run_suite 端到端：report.json / HTML / 体积
# ---------------------------------------------------------------------------

def _long_out(tmp_path: Path, total: int = 125) -> Path:
    """≥120 字符的绝对输出目录（不超过 MAX_PATH：evidence 文件路径还要再加 ~70 字符）。"""
    pad = max(8, total - len(str(tmp_path)) - 1)
    out = tmp_path / ("run_" + "x" * (pad - 4))
    assert len(str(out)) >= 120
    return out


def _variable_bytes(cr: dict) -> tuple[int, int, int]:
    summary = ce.compact_bytes(cr["crash_evidence"]) if cr["crash_evidence"] else 0
    synth_b = sum(ce.compact_bytes(s) for s in cr["step_results"]
                  if s.get("executor") == ce.SYNTHETIC_EXECUTOR)
    hooks = sum(ce.compact_bytes({k: s["metadata"][k] for k in ("tap_guard", "early_stop")
                                  if k in s["metadata"]})
                for s in cr["step_results"] if s.get("metadata"))
    return summary, synth_b, hooks


class TestR10Report:
    def test_run_suite_report_json_and_html(self, tmp_path):
        out = _long_out(tmp_path)
        r = make_runner(tmp_path, crash_adb(), shots=Shots(WIN_SHOT), output_dir=out)
        suite = TestSuite(name="s", cases=[case([agent_step()], setup=[launch()])])
        with patch("autoglm_test.runner.TestCaseLoader") as ML:
            ML.return_value.load_suite.return_value = suite
            ML.return_value.validate_suite.return_value = []
            ML.return_value.duplicate_ids.return_value = {}
            r.run_suite("fake.yaml")
        data = json.loads((out / "report.json").read_text(encoding="utf-8"))
        cr = data["case_results"][0]
        assert cr["status"] == "failed"
        summary = cr["crash_evidence"]
        assert summary["decisive"] is True and "snippets" not in summary
        assert summary["artifact"] == f"screenshots/app-settings/{CASE_ID}/evidence/crash_evidence.json"
        assert (out / summary["artifact"]).exists()
        assert (out / summary["artifact"]).with_name("crash_raw.txt").exists()
        html = (out / "report.html").read_text(encoding="utf-8")
        assert "<details>" in html and "💥 崩溃改判" in html
        s_b, synth_b, hooks = _variable_bytes(cr)
        assert s_b <= 768 and synth_b <= 1024 and s_b + synth_b + hooks <= 2048

    def test_summary_exception_still_writes_report(self, tmp_path, caplog):
        """N4：report_summary 抛异常 → WARNING + 摘要降级为 null，report.json / html 照常写出。"""
        c = case([agent_step()])
        cr = CaseResult(case=c, status=CaseStatus.PASSED, step_results=[], duration=1.0)
        cr.crash_evidence = {"status": "ok", "events": []}
        suite = TestSuite(name="s", cases=[c])
        from autoglm_test.models import SuiteResult
        sr = SuiteResult(suite=suite, case_results=[cr], total=1, passed=1, failed=0,
                         error=0, skipped=0, duration=1.0)
        with patch.object(ce, "report_summary", side_effect=RuntimeError("summary boom")), \
                caplog.at_level("WARNING"):
            TestReporter(str(tmp_path / "out")).generate(sr)
        data = json.loads((tmp_path / "out" / "report.json").read_text(encoding="utf-8"))
        assert "crash_evidence" in data["case_results"][0]
        assert data["case_results"][0]["crash_evidence"] is None
        assert (tmp_path / "out" / "report.html").exists()
        assert any("crash_evidence 摘要生成失败" in rec.getMessage() for rec in caplog.records)


# ---------------------------------------------------------------------------
# R15 合成步骤截图 / R16 reboot 与运行期登记 / R17 前台采样失败
# ---------------------------------------------------------------------------

class TestR15ToR17:
    def _two_shot_case(self, tmp_path, shots):
        r = make_runner(tmp_path, crash_adb(), shots=shots, chk=checker(True, False))
        res = r.run_case(case([agent_step(), agent_step("点击排序", screenshot_before=True)],
                              setup=[launch()]))
        s, bad = res.step_results[1], res.step_results[2]
        assert s.executor == ce.SYNTHETIC_EXECUTOR and len(bad.screenshots) == 2
        return res, s, bad

    def test_r15_takes_last_shot_of_replaced_step(self, tmp_path):
        res, s, bad = self._two_shot_case(tmp_path, Shots())
        assert s.screenshots == [bad.screenshots[-1]]
        assert s.assert_result.screenshot_path == bad.screenshots[-1]
        # ≥120 字符的 Windows 风格路径：按阶梯裁剪后 ≤1024B，screenshot_path 仍保留（提单插件两者都收）
        res2, s2, bad2 = self._two_shot_case(tmp_path / "win", Shots(WIN_SHOT))
        assert len(bad2.screenshots[-1]) >= 120
        assert ce.compact_bytes(TestReporter._step_result_to_dict(s2)) <= 1024
        assert s2.assert_result.screenshot_path == bad2.screenshots[-1]
        assert s2.screenshots in ([], [bad2.screenshots[-1]])
        assert "synthetic_shot_dropped" not in res2.crash_evidence["notes"]
        assert s.error_message == f"CRASH_DETECTED: crash {SETTINGS}: java.lang.NullPointerException"
        assert s.assert_result.explanation.startswith(s.error_message)
        assert len(s.assert_result.explanation) > len(s.error_message)

    def test_r15_bad_step_without_shot_uses_case_last(self, tmp_path):
        r = make_runner(tmp_path, crash_adb(), shots=Shots())
        res = r.run_case(case([agent_step(), adb("boom_fail")], setup=[launch()]))
        s = synth(res)
        assert res.step_results[1] is s and res.step_results[2].screenshots == []
        assert s.screenshots == [res.step_results[0].screenshots[-1]]

    def test_r15_overlong_path_drops_shot(self, tmp_path):
        prefix = "D:\\" + "very_long_directory_name\\" * 24
        r = make_runner(tmp_path, crash_adb(), shots=Shots(prefix))
        res = r.run_case(case([agent_step()], setup=[launch()]))
        s = synth(res)
        assert s.screenshots == [] and s.assert_result.screenshot_path is None
        assert "synthetic_shot_dropped" in res.crash_evidence["notes"]
        assert ce.compact_bytes(TestReporter._step_result_to_dict(s)) <= 1024

    def test_r16_reboot_flag(self, tmp_path):
        res = make_runner(tmp_path, RunnerAdb()).run_case(
            case([TestStep(action="@adb:reboot", screenshot_after=False)]))
        assert "reboot_in_window" in res.crash_evidence["notes"]

    def test_r16_unexecuted_launch_not_registered(self, tmp_path):
        a = crash_adb(pkg="com.x.app")
        res = make_runner(tmp_path, a).run_case(
            case([adb("boom_fail"), agent_step(), agent_step(), agent_step(), launch("com.x.app")]))
        assert "com.x.app" not in res.crash_evidence["test_packages"]
        assert res.status == CaseStatus.ERROR and res.crash_evidence["decisive"] is False

    def test_r17_two_failures_disable_sampling(self, tmp_path):
        a = RunnerAdb(focus_exc=StepTimeoutError("focus timeout"))
        res = make_runner(tmp_path, a).run_case(case([agent_step(), agent_step(), agent_step()]))
        assert len(a.focus_samples) == 2
        assert all(x[0] == ["shell", "dumpsys window | grep -m 1 mCurrentFocus; true"]
                   and x[1] == 3 for x in a.focus_samples)
        assert "foreground_disabled" in res.crash_evidence["notes"]

    def test_r17_empty_output_not_failure(self, tmp_path):
        a = RunnerAdb(focus="")
        res = make_runner(tmp_path, a).run_case(case([agent_step(), agent_step(), agent_step()]))
        assert len(a.focus_samples) == 3
        assert "foreground_disabled" not in res.crash_evidence["notes"]

    def test_r17_parse_or_register_exception_fail_open(self, tmp_path, caplog, monkeypatch):
        """N3：parse_focus / 被测包登记抛异常只告警，步骤结论与用例结论不变。"""
        a = RunnerAdb(focus="  mCurrentFocus=Window{9 u0 com.android.settings/.Settings}")
        r = make_runner(tmp_path, a)

        def boom(*_a, **_k):
            raise ValueError("parse boom")
        monkeypatch.setattr(ce, "parse_focus", boom)
        with caplog.at_level("WARNING"):
            res = r.run_case(case([agent_step(), agent_step()]))
        assert len(a.focus_samples) == 2                         # 不因异常停采
        assert res.status == CaseStatus.PASSED
        assert all(sr.status == StepStatus.PASSED for sr in res.step_results)
        assert any("前台采样解析/登记失败" in rec.getMessage() for rec in caplog.records)

        monkeypatch.undo()
        b = RunnerAdb(focus="  mCurrentFocus=Window{9 u0 com.android.settings/.Settings}")
        r2 = make_runner(tmp_path, b)
        r2._note_evidence_package = boom
        res2 = r2.run_case(case([agent_step()]))
        assert res2.status == CaseStatus.PASSED and res2.step_results[0].status == StepStatus.PASSED


# ---------------------------------------------------------------------------
# A27 metadata 预算端到端
# ---------------------------------------------------------------------------

def _hook_step(step: TestStep, i: int) -> StepResult:
    if i % 2 == 0:
        tg = {"blk": 1, "exh": 0, "ev": [{"v": "blocked", "r": "near_miss", "note": True,
                                         "hint": "排序按钮 " * 8}] * 3}
    else:
        tg = {"blk": 0, "exh": 0, "skip_r": {"ime_unknown": 3},
              "ev": [{"v": "skipped", "r": "ime_unknown"}] * 3}
    return StepResult(step=step, status=StepStatus.PASSED, duration=1.0, agent_steps=2,
                      screenshots=[f"{WIN_SHOT}{i:03d}_after.png"],
                      metadata={"tap_guard": tg, "pre_fallback_recheck": {"x": 1}},
                      action_kind="agent", tap_guard_blocked=1 if i % 2 == 0 else 0)


class TestA27Budget:
    def _run(self, tmp_path):
        wd = fx("dropbox_print_watchdog.txt").replace("2026-10-21 12:00:55", T31)
        a = RunnerAdb(listing=listing((T31, "system_server_watchdog", "Process: system_server")),
                      prints={(T31, "system_server_watchdog"): wd})
        r = make_runner(tmp_path, a, output_dir=_long_out(tmp_path))
        steps = [agent_step(f"步骤{i}") for i in range(10)]
        counter = iter(range(100))
        r._execute_step = lambda step, **kw: _hook_step(step, next(counter))
        return r.run_case(case(steps))

    def test_trimmed_within_budgets(self, tmp_path):
        res = self._run(tmp_path)
        cr = TestReporter._case_result_to_dict(res)
        s_b, synth_b, hooks = _variable_bytes(cr)
        assert res.status == CaseStatus.FAILED
        assert s_b <= 768 and synth_b <= 1024 and s_b + synth_b + hooks <= 2048
        normal = [sr for sr in res.step_results if sr.executor != ce.SYNTHETIC_EXECUTOR]
        assert [sr.tap_guard_blocked for sr in normal] == [1, 0] * 5           # 扁平字段完整
        kept = [i for i, sr in enumerate(normal) if sr.metadata and "tap_guard" in sr.metadata]
        if any(i % 2 == 0 and i not in kept for i in range(10)):
            assert all(i % 2 == 0 for i in kept)       # blocked 被删前 skipped 已全部删掉
        assert any(i % 2 == 0 for i in kept)
        assert all(sr.metadata and sr.metadata.get("pre_fallback_recheck") for sr in normal)

    def test_zero_remaining_budget_drops_all(self, tmp_path, monkeypatch):
        monkeypatch.setattr(ce, "CASE_EXTRA_MAX_BYTES", 1)
        res = self._run(tmp_path)
        normal = [sr for sr in res.step_results if sr.executor != ce.SYNTHETIC_EXECUTOR]
        assert all("tap_guard" not in (sr.metadata or {}) for sr in normal)
        assert [sr.tap_guard_blocked for sr in normal] == [1, 0] * 5
