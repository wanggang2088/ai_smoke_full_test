"""设备卡死止损：归位后卡死检测 → 抓现场 → sleep-wake → 重启 → 不行就停跑本套件；
以及就绪预检把卡死设备判为不健康（DEVICE_FROZEN）。

为什么单独成文件（别按文件名当遗留删掉）
--------------------------------------
回归的是 TECNO LK7k 044 的两次线上事故：

**一、卡死后同套件后续用例全部白跑**（fea77dd2，连带 10 条，含 1 条误拦入库）
电源用例 515470 结束停在锁屏，下一条归位的 WAKEUP + ``wm dismiss-keyguard`` 与锁屏
10s 超时灭屏撞在同一秒，SystemUI 留下 ``AodShowing=true``，WM 一直持有 ``"keyguard"``
sleep token。之后画面黑屏 + 状态栏，``input keyevent 82`` 卡到超时，只有重启能恢复。

**二、就绪预检把卡死设备判成 DEVICE_READY**（LK7KDEVA17000029，d796a551）
``mCurrentFocus=null`` 时 ``_parse_foreground_window`` 回退到 ``mFocusedApp``（launcher），
预检放行，连跑两轮白跑 34 条。

下面的 FROZEN_* 夹具摘自 d796a551 的 diagnostic_artifact.json → device_readiness.raw
（只摘判定相关行）；LOCKED / SCREEN_OFF / HOME 夹具是 X6878（16306705AR100136）实测输出。
"""
from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from autoglm_test import device_readiness as readiness_module
from autoglm_test import runner as runner_module
from autoglm_test.cmd_assertion import CmdOutput
from autoglm_test.device_readiness import (
    DEVICE_BLACK_SCREEN,
    DEVICE_FROZEN,
    DEVICE_LOCKED,
    DEVICE_READY,
    DeviceReadinessChecker,
    DeviceReadinessResult,
    detect_frozen,
)
from autoglm_test.models import (
    CaseStatus,
    RunnerConfig,
    StepResult,
    StepStatus,
    TestCase,
    TestStep,
    TestSuite,
)
from autoglm_test.runner import DeviceFrozenError, TestRunner

# ---------------------------------------------------------------------------
# 夹具：d796a551（LK7KDEVA17000029 卡死现场，真实片段）
# ---------------------------------------------------------------------------
FROZEN_WINDOW = """\
WINDOW MANAGER DISPLAY CONTENTS (dumpsys window displays)
  Display: mDisplayId=0 (organized)
  mSleeping=true mAllSleepTokens=[{"keyguard", acquire at 2643598 (21582820 ms ago)}]
  mImeInputTarget=Window{6ba8b4f u0 com.transsion.launcher3/com.android.launcher3.uioverrides.QuickstepLauncher}
  mCurrentFocus=null
  mFocusedApp=ActivityRecord{197593570 u0 com.transsion.launcher3/com.android.launcher3.uioverrides.QuickstepLauncher t2}
    mAwake=true mScreenOnEarly=true mScreenOnFully=true
    mShowingDream=false mDreamingLockscreen=false
    isKeyguardShowing=false
"""
FROZEN_ACTIVITY = """\
ACTIVITY MANAGER ACTIVITIES (dumpsys activity activities)
      isSleeping=true
  ResumedActivity: ActivityRecord{197593570 u0 com.transsion.launcher3/com.android.launcher3.uioverrides.QuickstepLauncher t2}
  mSleeping=true mAllSleepTokens=[{"keyguard", acquire at 2643598 (21582944 ms ago)}]
  mCurrentFocus=null
  KeyguardController:
    mKeyguardShowing=false
    mAodShowing=true
   KeyguardShowing=false AodShowing=true KeyguardGoingAway=false DismissalRequested=false  Occluded=false DismissingKeyguardActivity=null TurnScreenOnActivity=null at display=0
"""
AWAKE_POWER = """\
POWER MANAGER (dumpsys power)
  mWakefulness=Awake
  mWakefulnessChanging=false
  Display Power: com.android.server.power.PowerManagerService$2@f3cc27d
mWakefulness=1
"""
SCREEN_ON_DISPLAY = "Display Power State:\n  mScreenState=ON\n"

# ---------------------------------------------------------------------------
# 夹具：X6878 实测健康状态
# ---------------------------------------------------------------------------
HOME_WINDOW = """\
  mSleeping=false mAllSleepTokens=[]
  mCurrentFocus=Window{90dba50 u0 com.transsion.launcher3/com.android.launcher3.uioverrides.QuickstepLauncher}
  mFocusedApp=ActivityRecord{30268629 u0 com.transsion.launcher3/com.android.launcher3.uioverrides.QuickstepLauncher t8}
    isKeyguardShowing=false
"""
HOME_ACTIVITY = """\
  ResumedActivity: ActivityRecord{30268629 u0 com.transsion.launcher3/com.android.launcher3.uioverrides.QuickstepLauncher t8}
  mSleeping=false mAllSleepTokens=[]
"""
# 锁屏中（WAKEUP 后未解锁）：token 非空、已 Awake，但焦点是 NotificationShade
LOCKED_WINDOW = """\
  mSleeping=true mAllSleepTokens=[{"keyguard", acquire at 518680089 (5262 ms ago)}]
  mCurrentFocus=Window{ac8fafb u0 NotificationShade}
  mFocusedApp=ActivityRecord{30268629 u0 com.transsion.launcher3/com.android.launcher3.uioverrides.QuickstepLauncher t8}
    isKeyguardShowing=true
"""
# 灭屏中（SLEEP 后）：token 非空，但 mWakefulness=Asleep
OFF_WINDOW = """\
  mSleeping=true mAllSleepTokens=[{"keyguard", acquire at 518680089 (2053 ms ago)}, {"Display-off", acquire at 518680234 (1908 ms ago)}]
  mCurrentFocus=Window{ac8fafb u0 NotificationShade}
  mFocusedApp=ActivityRecord{30268629 u0 com.transsion.launcher3/com.android.launcher3.uioverrides.QuickstepLauncher t8}
    isKeyguardShowing=true
"""
ASLEEP_POWER = "  mWakefulness=Asleep\nmWakefulness=0\n"
SCREEN_OFF_DISPLAY = "  mScreenState=OFF\n"
# 窗口切换瞬间：焦点短暂为空，但 token 为空
TRANSIENT_NULL_WINDOW = """\
  mSleeping=false mAllSleepTokens=[]
  mCurrentFocus=null
  mFocusedApp=ActivityRecord{30268629 u0 com.transsion.launcher3/com.android.launcher3.uioverrides.QuickstepLauncher t8}
"""


# ===========================================================================
# detect_frozen（纯函数）
# ===========================================================================
class TestDetectFrozen:
    def test_real_frozen_dump_is_frozen(self):
        signals = detect_frozen(FROZEN_WINDOW, AWAKE_POWER, FROZEN_ACTIVITY)
        assert signals["frozen"] is True
        assert signals["current_focus"] == "null"
        assert '"keyguard"' in signals["sleep_entries"]
        assert signals["wakefulness"] == "Awake"

    @pytest.mark.parametrize(
        "window, power",
        [
            (HOME_WINDOW, AWAKE_POWER),             # 正常前台
            (LOCKED_WINDOW, AWAKE_POWER),           # 锁屏中：焦点是 NotificationShade
            (OFF_WINDOW, ASLEEP_POWER),             # 灭屏中：Asleep
            (TRANSIENT_NULL_WINDOW, AWAKE_POWER),   # 焦点短暂为空：token 为空
        ],
        ids=["home", "locked", "screen_off", "transient_null_focus"],
    )
    def test_healthy_states_are_not_frozen(self, window, power):
        assert detect_frozen(window, power)["frozen"] is False

    def test_focus_null_and_token_but_asleep_is_not_frozen(self):
        """电源侧本来就在睡：那是正常灭屏，不是卡死。"""
        assert detect_frozen(FROZEN_WINDOW, ASLEEP_POWER)["frozen"] is False

    def test_missing_fields_do_not_conclude_frozen(self):
        """解析不到任一字段都不下卡死结论。"""
        assert detect_frozen("", AWAKE_POWER)["frozen"] is False
        assert detect_frozen(FROZEN_WINDOW, "")["frozen"] is False
        assert detect_frozen("  mCurrentFocus=null\n", AWAKE_POWER)["frozen"] is False

    def test_sleep_entries_fallback_to_activity_dump(self):
        """部分 ROM 的 window dump 不带 mAllSleepTokens，可从 activity dump 取。"""
        window = "  mCurrentFocus=null\n"
        assert detect_frozen(window, AWAKE_POWER, FROZEN_ACTIVITY)["frozen"] is True

    def test_signal_keys_avoid_redaction(self):
        """诊断产物按键名脱敏（含 token 的键会被替换），返回字段名不能含 token。"""
        assert not any("token" in k.lower() for k in detect_frozen(FROZEN_WINDOW, AWAKE_POWER))


# ===========================================================================
# DeviceReadinessChecker：卡死 → 不健康；健康状态不误判
# ===========================================================================
def _checker(dumps, *, confirm_dumps=None, tolerate=""):
    """按命令返回夹具；confirm_dumps 给定时，第二次读 window/power 返回它。"""
    reads: dict[str, int] = {}

    def runner(args):
        joined = " ".join(args)
        reads[joined] = reads.get(joined, 0) + 1
        source = dumps
        if confirm_dumps and reads[joined] > 1:
            source = confirm_dumps
        if joined == "shell getprop sys.boot_completed":
            return "1"
        if joined == "shell dumpsys power":
            return source["power"]
        if joined == "shell dumpsys display":
            return source["display"]
        if joined == "shell dumpsys window":
            return source["window"]
        if joined == "shell dumpsys activity activities":
            return source["activity"]
        if "settings get" in joined:
            return "1"
        raise AssertionError(f"unexpected adb: {joined}")

    return DeviceReadinessChecker(device_id="dev", adb_runner=runner, tolerate=tolerate)


FROZEN_DUMPS = {
    "power": AWAKE_POWER, "display": SCREEN_ON_DISPLAY,
    "window": FROZEN_WINDOW, "activity": FROZEN_ACTIVITY,
}
HOME_DUMPS = {
    "power": AWAKE_POWER, "display": SCREEN_ON_DISPLAY,
    "window": HOME_WINDOW, "activity": HOME_ACTIVITY,
}


@pytest.fixture
def _no_readiness_sleep(monkeypatch):
    monkeypatch.setattr(readiness_module.time, "sleep", lambda _s: None)


@pytest.mark.usefixtures("_no_readiness_sleep")
class TestReadinessFrozen:
    def test_real_frozen_dump_is_not_ready(self):
        """d796a551 现场：原来判 DEVICE_READY，现在必须判 DEVICE_FROZEN、不放行。"""
        result = _checker(FROZEN_DUMPS).check()
        assert result.classification == DEVICE_FROZEN
        assert result.ready is False
        assert result.raw["frozen_signals"]["confirmed"] is True

    def test_frozen_not_tolerated_even_with_all(self):
        """容忍 ALL 也不放行卡死：卡死设备上跑用例只会全部白跑。"""
        result = _checker(FROZEN_DUMPS, tolerate="ALL").check()
        assert result.classification == DEVICE_FROZEN
        assert result.ready is False

    def test_transient_frozen_on_first_read_is_not_frozen(self):
        """首读命中、复读已恢复（窗口切换瞬间）→ 保持既有判定，不误判卡死。"""
        result = _checker(FROZEN_DUMPS, confirm_dumps=HOME_DUMPS).check()
        assert result.classification == DEVICE_READY
        assert result.ready is True
        assert result.raw["frozen_signals"]["confirmed"] is False

    def test_healthy_home_is_ready(self):
        result = _checker(HOME_DUMPS).check()
        assert result.classification == DEVICE_READY
        assert "dumpsys_window_confirm" not in result.raw   # 健康设备不做复读

    def test_locked_is_still_locked(self):
        dumps = dict(HOME_DUMPS, window=LOCKED_WINDOW)
        assert _checker(dumps).check().classification == DEVICE_LOCKED

    def test_screen_off_is_still_black_screen(self):
        dumps = dict(HOME_DUMPS, window=OFF_WINDOW, power=ASLEEP_POWER,
                     display=SCREEN_OFF_DISPLAY)
        result = _checker(dumps, tolerate="DEVICE_LOCKED").check()
        # 灭屏态 isKeyguardShowing=true 先命中 LOCKED；关键是不判 FROZEN
        assert result.classification in (DEVICE_LOCKED, DEVICE_BLACK_SCREEN)
        assert result.classification != DEVICE_FROZEN

    def test_transient_null_focus_keeps_fallback(self):
        """焦点短暂为空且无 sleep token：保留 mFocusedApp 回退，照旧 READY。"""
        dumps = dict(HOME_DUMPS, window=TRANSIENT_NULL_WINDOW)
        result = _checker(dumps).check()
        assert result.classification == DEVICE_READY
        assert "launcher" in (result.foreground_window or "")


# ===========================================================================
# Runner：归位后卡死检测 + 恢复
# ===========================================================================
class _FakeDevice:
    """按命令模拟设备：state=frozen/healthy；recover_on 决定哪个动作能救回。"""

    def __init__(self, state="healthy", recover_on=None, window_healthy=HOME_WINDOW,
                 lose_adb_on=None):
        self.state = state
        self.recover_on = recover_on
        self.window_healthy = window_healthy
        # lose_adb_on="reboot"：X6766 实测重启后 USB 不回连；"sleep"：sleep-wake 后掉线
        self.lose_adb_on = lose_adb_on
        self.adb_lost = False
        self.calls: list[str] = []

    def adb_run(self, args, timeout, action):
        joined = " ".join(str(a) for a in args)
        self.calls.append(joined)
        if self.adb_lost:
            raise RuntimeError("adb: device 'dev-frozen' not found")
        if joined == "reboot" and self.lose_adb_on == "reboot":
            self.adb_lost = True
            return ""
        if "KEYCODE_SLEEP" in joined and self.lose_adb_on == "sleep":
            self.adb_lost = True
            return ""
        if "dumpsys window displays" in joined:
            return FROZEN_WINDOW if self.state == "frozen" else self.window_healthy
        if "dumpsys power" in joined:
            return AWAKE_POWER
        if "KEYCODE_SLEEP" in joined and self.recover_on == "sleep":
            self.state = "healthy"
        if joined == "reboot" and self.recover_on == "reboot":
            self.state = "healthy"
        if "getprop sys.boot_completed" in joined:
            return "1"
        if "mScreenState" in joined:
            return "  mScreenState=ON"
        return ""

    def adb_capture(self, args, timeout, action):
        joined = " ".join(str(a) for a in args)
        self.calls.append("capture: " + joined)
        if "/data/anr" in joined:
            return CmdOutput(exit_code=0, stdout="ls: /data/anr: Permission denied", stderr="")
        return CmdOutput(exit_code=0, stdout=f"<{joined}>", stderr="")

    def count(self, needle):
        return sum(1 for c in self.calls if needle in c)


@pytest.fixture
def _no_runner_sleep(monkeypatch):
    monkeypatch.setattr(runner_module.time, "sleep", lambda _s: None)


def _guard_runner(tmp_path, device: _FakeDevice, **config_kw) -> TestRunner:
    config = RunnerConfig(
        output_dir=str(tmp_path), device_id="dev-frozen", max_retries=0, **config_kw
    )
    runner = TestRunner(
        config=config, agent=None, assertion_checker=None,
        screenshot_manager=MagicMock(), screen_record_manager=MagicMock(),
    )
    runner._adb_run = device.adb_run  # type: ignore[method-assign]
    runner._adb_capture = device.adb_capture  # type: ignore[method-assign]
    runner._reset_to_home = MagicMock()  # type: ignore[method-assign]
    return runner


@pytest.mark.real_freeze_guard
@pytest.mark.usefixtures("_no_runner_sleep")
class TestFreezeGuardAfterReset:
    @pytest.mark.parametrize(
        "window", [HOME_WINDOW, LOCKED_WINDOW, TRANSIENT_NULL_WINDOW],
        ids=["home", "locked", "transient_null_focus"],
    )
    def test_healthy_device_costs_one_read_and_no_action(self, tmp_path, window):
        """健康设备只读一次 dumpsys window displays（实测约 0.26s），不读 power、不恢复。"""
        device = _FakeDevice(state="healthy", window_healthy=window)
        runner = _guard_runner(tmp_path, device)

        runner._freeze_guard_after_reset("C1")

        assert device.calls == ["shell dumpsys window displays; true"]
        assert runner._freeze_guard_events == []
        assert not (tmp_path / "freeze_guard").exists()

    def test_probe_read_failure_does_not_conclude(self, tmp_path):
        """dumpsys 读不到：不下卡死结论、不做任何恢复。"""
        device = _FakeDevice()
        runner = _guard_runner(tmp_path, device)

        def boom(args, timeout, action):
            raise RuntimeError("adb timeout")

        runner._adb_run = boom  # type: ignore[method-assign]
        runner._freeze_guard_after_reset("C1")      # 不抛
        assert runner._freeze_guard_events == []

    def test_sleep_wake_recovers(self, tmp_path):
        device = _FakeDevice(state="frozen", recover_on="sleep")
        runner = _guard_runner(tmp_path, device)

        runner._freeze_guard_after_reset("C1")      # 恢复成功：不抛

        event = runner._freeze_guard_events[0]
        assert event["recovered"] is True and event["method"] == "sleep_wake"
        assert device.count("KEYCODE_SLEEP") == 1
        assert device.count("reboot") == 0
        runner._reset_to_home.assert_called()       # 恢复后补一次常规归位
        # 现场齐全：7 份文件，/data/anr 无权限也照样落盘
        evidence = tmp_path / event["evidence_dir"]
        names = sorted(p.name for p in evidence.iterdir())
        assert names == sorted(n for n, _ in runner_module._FREEZE_EVIDENCE_COMMANDS)
        assert "Permission denied" in (evidence / "ls_data_anr.txt").read_text("utf-8")

    def test_reboot_recovers_when_sleep_wake_fails(self, tmp_path):
        device = _FakeDevice(state="frozen", recover_on="reboot")
        runner = _guard_runner(tmp_path, device, freeze_guard_reboot=True)

        runner._freeze_guard_after_reset("C1")

        event = runner._freeze_guard_events[0]
        assert event["recovered"] is True and event["method"] == "reboot"
        assert event["recovery_result"] == "recovered_reboot"
        assert [a["method"] for a in event["attempts"]] == ["sleep_wake", "reboot"]
        assert device.calls.count("reboot") == 1
        assert device.count("wait-for-device") == 1

    def test_default_does_not_reboot(self, tmp_path):
        """默认不重启（X6766 实测重启后 USB 不回连）：sleep-wake 仍卡死就停跑。"""
        assert RunnerConfig().freeze_guard_reboot is False
        device = _FakeDevice(state="frozen", recover_on="reboot")
        runner = _guard_runner(tmp_path, device)

        with pytest.raises(DeviceFrozenError) as excinfo:
            runner._freeze_guard_after_reset("C1")

        reason = excinfo.value.skip_reason
        assert device.calls.count("reboot") == 0
        assert reason.startswith("DEVICE_NOT_READY:")
        assert "sleep-wake 后未恢复（未启用重启）" in reason
        event = runner._freeze_guard_events[0]
        assert event["recovered"] is False
        assert event["recovery_result"] == "still_frozen_no_reboot"
        assert [a["method"] for a in event["attempts"]] == ["sleep_wake"]

    def test_reboot_env_on_enables_reboot(self, tmp_path, monkeypatch):
        monkeypatch.setenv("AUTOGLM_FREEZE_GUARD_REBOOT", "1")
        device = _FakeDevice(state="frozen", recover_on="reboot")
        runner = _guard_runner(tmp_path, device)

        runner._freeze_guard_after_reset("C1")

        assert device.calls.count("reboot") == 1
        assert runner._freeze_guard_events[0]["method"] == "reboot"

    def test_still_frozen_after_reboot(self, tmp_path):
        """重启后 adb 可见、仍满足卡死三条件 → 文案写"重启后仍卡死"。"""
        device = _FakeDevice(state="frozen", recover_on=None)
        runner = _guard_runner(tmp_path, device, freeze_guard_reboot=True)

        with pytest.raises(DeviceFrozenError) as excinfo:
            runner._freeze_guard_after_reset("C1")

        reason = excinfo.value.skip_reason
        assert reason.startswith("DEVICE_NOT_READY:")
        assert "重启后仍卡死" in reason
        assert "adb" not in reason
        event = runner._freeze_guard_events[0]
        assert event["recovered"] is False
        assert event["recovery_result"] == "still_frozen_after_reboot"

    def test_reboot_adb_lost_is_not_reported_as_frozen(self, tmp_path):
        """X6766 实测：重启后 USB 不回连、探测读不到 → 写"未重新连上 adb"，不写"卡死"。"""
        device = _FakeDevice(state="frozen", lose_adb_on="reboot")
        runner = _guard_runner(tmp_path, device, freeze_guard_reboot=True)

        with pytest.raises(DeviceFrozenError) as excinfo:
            runner._freeze_guard_after_reset("C1")

        reason = excinfo.value.skip_reason
        assert reason.startswith("DEVICE_NOT_READY:")
        assert "未重新连上 adb" in reason
        assert "卡死（keyguard" not in reason and "仍卡死" not in reason
        event = runner._freeze_guard_events[0]
        assert event["recovery_result"] == "reboot_adb_lost"
        reboot_attempt = event["attempts"][-1]
        assert reboot_attempt["method"] == "reboot" and reboot_attempt["frozen"] is None
        assert "not found" in reboot_attempt["error"]

    def test_unresponsive_after_sleep_wake_without_reboot(self, tmp_path):
        """sleep-wake 后探测读不到（掉线/无响应）且未启用重启 → 写"设备无响应"，不写"未恢复"。"""
        device = _FakeDevice(state="frozen", lose_adb_on="sleep")
        runner = _guard_runner(tmp_path, device)

        with pytest.raises(DeviceFrozenError) as excinfo:
            runner._freeze_guard_after_reset("C1")

        reason = excinfo.value.skip_reason
        assert reason.startswith("DEVICE_NOT_READY:")
        assert "设备无响应" in reason and "未启用重启" in reason
        assert "后未恢复" not in reason
        assert runner._freeze_guard_events[0]["recovery_result"] == "unresponsive_no_reboot"

    def test_reboot_switch_off_skips_reboot(self, tmp_path, monkeypatch):
        monkeypatch.setenv("AUTOGLM_FREEZE_GUARD_REBOOT", "0")
        device = _FakeDevice(state="frozen", recover_on="reboot")
        runner = _guard_runner(tmp_path, device, freeze_guard_reboot=True)

        with pytest.raises(DeviceFrozenError) as excinfo:
            runner._freeze_guard_after_reset("C1")

        assert device.calls.count("reboot") == 0
        assert "未启用重启" in excinfo.value.skip_reason
        assert excinfo.value.skip_reason.startswith("DEVICE_NOT_READY:")

    def test_reboot_config_off_skips_reboot(self, tmp_path):
        device = _FakeDevice(state="frozen", recover_on="reboot")
        runner = _guard_runner(tmp_path, device, freeze_guard_reboot=False)

        with pytest.raises(DeviceFrozenError):
            runner._freeze_guard_after_reset("C1")
        assert device.calls.count("reboot") == 0

    def test_guard_switch_off_does_nothing(self, tmp_path, monkeypatch):
        monkeypatch.setenv("AUTOGLM_FREEZE_GUARD", "0")
        device = _FakeDevice(state="frozen")
        runner = _guard_runner(tmp_path, device)

        runner._freeze_guard_after_reset("C1")

        assert device.calls == []

    def test_guard_config_off_does_nothing(self, tmp_path):
        device = _FakeDevice(state="frozen")
        runner = _guard_runner(tmp_path, device, freeze_guard=False)

        runner._freeze_guard_after_reset("C1")

        assert device.calls == []


# ===========================================================================
# run_case / run_suite：恢复失败 → 当前与剩余用例 DEVICE_NOT_READY，停跑本套件
# ===========================================================================
def _suite(n=3) -> TestSuite:
    return TestSuite(
        name="freeze-suite",
        cases=[
            TestCase(id=f"C{i}", name=f"用例{i}", steps=[TestStep(action="@adb:home")])
            for i in range(1, n + 1)
        ],
    )


def _suite_runner(tmp_path, **config_kw) -> TestRunner:
    config = RunnerConfig(output_dir=str(tmp_path), max_retries=0, **config_kw)
    runner = TestRunner(
        config=config, agent=None, assertion_checker=None,
        screenshot_manager=MagicMock(), screen_record_manager=MagicMock(),
    )
    runner._reset_to_home = MagicMock()  # type: ignore[method-assign]
    runner._execute_step = MagicMock(  # type: ignore[method-assign]
        side_effect=lambda step, **_: StepResult(step, StepStatus.PASSED, 0, 0)
    )
    runner._run_teardown = MagicMock()  # type: ignore[method-assign]
    return runner


@pytest.mark.real_freeze_guard
class TestRunSuiteStopsOnFreeze:
    def test_remaining_cases_marked_device_not_ready(self, tmp_path):
        runner = _suite_runner(tmp_path)
        reason = runner_module._SKIP_REASON_DEVICE_FROZEN.format(detail="重启后未恢复")
        calls = {"n": 0}

        def guard(label):
            calls["n"] += 1
            if label == "C2":
                raise DeviceFrozenError(reason)

        runner._freeze_guard_after_reset = guard  # type: ignore[method-assign]

        with patch("autoglm_test.runner.TestCaseLoader") as MockLoader:
            MockLoader.return_value.load_suite.return_value = _suite()
            result = runner.run_suite("fake.yaml")

        statuses = [r.status for r in result.case_results]
        assert statuses == [CaseStatus.PASSED, CaseStatus.SKIPPED, CaseStatus.SKIPPED]
        assert [r.skip_reason for r in result.case_results[1:]] == [reason, reason]
        assert all(r.skip_reason.startswith("DEVICE_NOT_READY:") for r in result.case_results[1:])
        assert calls["n"] == 2                       # C3 不再归位/检测
        # 卡死的 C2 不跑 teardown（卡死设备上 input 会卡到超时）；C1 照常
        assert runner._run_teardown.call_count == 1
        assert (tmp_path / "report.json").exists()

    def test_case_home_reset_off_skips_guard(self, tmp_path):
        """case_home_reset 关闭时不检测（卡死检测是归位流程的一部分）。"""
        runner = _suite_runner(tmp_path, case_home_reset=False)
        runner._freeze_guard_after_reset = MagicMock()  # type: ignore[method-assign]

        with patch("autoglm_test.runner.TestCaseLoader") as MockLoader:
            MockLoader.return_value.load_suite.return_value = _suite(2)
            result = runner.run_suite("fake.yaml")

        runner._freeze_guard_after_reset.assert_not_called()
        assert result.passed == 2

    def test_freeze_events_land_in_diagnostic_artifact(self, tmp_path, monkeypatch):
        """恢复成功的卡死事件写进 diagnostic_artifact.json 的 extra.freeze_guard。"""
        import json

        monkeypatch.setattr(runner_module.time, "sleep", lambda _s: None)
        runner = _suite_runner(tmp_path, diagnostic_artifact_enabled=True)
        device = _FakeDevice(state="frozen", recover_on="sleep")
        runner._adb_run = device.adb_run  # type: ignore[method-assign]
        runner._adb_capture = device.adb_capture  # type: ignore[method-assign]

        with patch("autoglm_test.runner.TestCaseLoader") as MockLoader:
            MockLoader.return_value.load_suite.return_value = _suite(2)
            result = runner.run_suite("fake.yaml")

        assert result.passed == 2
        data = json.loads((tmp_path / "diagnostic_artifact.json").read_text("utf-8"))
        events = data["extra"]["freeze_guard"]
        assert len(events) == 1 and events[0]["method"] == "sleep_wake"
        assert events[0]["recovery_result"] == "recovered_sleep_wake"
        assert events[0]["signals"]["sleep_entries"] != "***REDACTED***"


# ===========================================================================
# 就绪预检判 DEVICE_FROZEN → runner 走卡死恢复后复检
# ===========================================================================
class _SeqChecker:
    def __init__(self, *results):
        self.results = list(results)
        self.calls = 0

    def check(self):
        self.calls += 1
        return self.results[min(self.calls - 1, len(self.results) - 1)]


def _rr(ready, classification):
    return DeviceReadinessResult(
        ready=ready, classification=classification,
        device_provisioned="1", user_setup_complete="1",
    )


@pytest.mark.real_freeze_guard
class TestReadinessFrozenRecovery:
    def _runner(self, tmp_path, checker, **config_kw):
        runner = _suite_runner(tmp_path, **config_kw)
        runner.device_readiness_checker = checker
        runner._freeze_guard_after_reset = MagicMock()  # type: ignore[method-assign]
        runner._recover_frozen_device = MagicMock(  # type: ignore[method-assign]
            return_value={"recovered": True, "method": "reboot",
                          "attempts": [{"method": "sleep_wake"}, {"method": "reboot"}],
                          "evidence_dir": "freeze_guard/suite_readiness_x"}
        )
        return runner

    def test_frozen_recovered_runs_all_cases(self, tmp_path):
        checker = _SeqChecker(_rr(False, DEVICE_FROZEN), _rr(True, DEVICE_READY))
        runner = self._runner(tmp_path, checker)

        with patch("autoglm_test.runner.TestCaseLoader") as MockLoader:
            MockLoader.return_value.load_suite.return_value = _suite(2)
            result = runner.run_suite("fake.yaml")

        runner._recover_frozen_device.assert_called_once()
        assert checker.calls == 2
        assert result.passed == 2
        assert runner._device_readiness_result.raw["recovery"]["action"] == (
            "freeze_guard: sleep_wake + reboot"
        )

    def test_frozen_not_recovered_skips_suite_as_device_not_ready(self, tmp_path):
        checker = _SeqChecker(_rr(False, DEVICE_FROZEN), _rr(False, DEVICE_FROZEN))
        runner = self._runner(tmp_path, checker)

        with patch("autoglm_test.runner.TestCaseLoader") as MockLoader:
            MockLoader.return_value.load_suite.return_value = _suite(2)
            result = runner.run_suite("fake.yaml")

        assert result.skipped == 2
        assert all(
            r.skip_reason.startswith("DEVICE_NOT_READY:") and DEVICE_FROZEN in r.skip_reason
            for r in result.case_results
        )

    def test_guard_off_does_not_recover(self, tmp_path, monkeypatch):
        monkeypatch.setenv("AUTOGLM_FREEZE_GUARD", "0")
        checker = _SeqChecker(_rr(False, DEVICE_FROZEN))
        runner = self._runner(tmp_path, checker)

        with patch("autoglm_test.runner.TestCaseLoader") as MockLoader:
            MockLoader.return_value.load_suite.return_value = _suite(2)
            result = runner.run_suite("fake.yaml")

        runner._recover_frozen_device.assert_not_called()
        assert checker.calls == 1
        assert result.skipped == 2
