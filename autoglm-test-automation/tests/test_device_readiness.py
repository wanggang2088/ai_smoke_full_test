"""DeviceReadinessChecker 单元测试（需求 15）。

覆盖只读预检与分类（DEVICE_READY / DEVICE_LOCKED / DEVICE_OOBE /
DEVICE_BLACK_SCREEN / DEVICE_NOT_HOME）、纯函数解析器，以及**只读边界断言**：
预检过程绝不发起任何唤醒/解锁/回桌面等恢复类 adb 命令。

adb 全部通过注入 adb_runner mock，不依赖真机。
"""
from __future__ import annotations

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from autoglm_test.device_readiness import (
    DEVICE_BLACK_SCREEN,
    DEVICE_LOCKED,
    DEVICE_NOT_HOME,
    DEVICE_OOBE,
    DEVICE_READY,
    DeviceReadinessChecker,
    DeviceReadinessResult,
    _clean,
    _is_home,
    _is_oobe,
    _parse_foreground_activity,
    _parse_foreground_window,
    _parse_interactive,
    _parse_keyguard_locked,
    _parse_screen_on,
)

# ---------------------------------------------------------------------------
# 恢复类 adb 命令关键字：只读预检绝不允许出现这些（唤醒/解锁/回桌面）。
# ---------------------------------------------------------------------------
_RECOVERY_TOKENS = (
    "keyevent",
    "wakeup",
    "input ",
    "dismiss-keyguard",
    "keycode_home",
    "keycode_wakeup",
    "keycode_power",
    "am start",
    "monkey",
    "svc power",
    "reboot",
    "user_rotation",
    "accelerometer_rotation",
    "settings put",  # 只读预检只应 settings get，绝不 settings put
    "wm ",
    "swipe",
    "tap",
)


class _AdbMock:
    """可注入的 adb_runner mock：按 args 关键字返回预置 dumpsys/getprop 输出，
    并记录收到的每条命令，供只读边界断言用。"""

    def __init__(self, *, power="", window="", activity="",
                 boot="1", provisioned="1", user_setup="1"):
        self._power = power
        self._window = window
        self._activity = activity
        self._boot = boot
        self._provisioned = provisioned
        self._user_setup = user_setup
        self.calls: list[list[str]] = []

    def __call__(self, args: list[str]) -> str:
        self.calls.append(list(args))
        joined = " ".join(args)
        if "getprop" in args and "sys.boot_completed" in args:
            return self._boot
        if "power" in args:
            return self._power
        if "window" in args:
            return self._window
        if "activities" in args:
            return self._activity
        if "device_provisioned" in args:
            return self._provisioned
        if "user_setup_complete" in args:
            return self._user_setup
        return ""

    def all_tokens(self) -> str:
        return " ".join(" ".join(c) for c in self.calls).lower()


# ---- 常见 dumpsys 片段 ----
_POWER_ON_AWAKE = "Display Power: state=ON\n  mWakefulness=Awake\n"
_POWER_OFF = "Display Power: state=OFF\n  mWakefulness=Asleep\n"
_WINDOW_HOME = (
    "  mCurrentFocus=Window{abc123 u0 com.android.launcher3/"
    "com.android.launcher3.Launcher}\n"
    "  mShowingLockscreen=false\n"
)
_WINDOW_LOCKED = (
    "  mCurrentFocus=Window{def456 u0 StatusBar}\n"
    "  mShowingLockscreen=true\n"
    "  mKeyguardShowing=true\n"
)
_WINDOW_NOT_HOME = (
    "  mCurrentFocus=Window{fff999 u0 com.android.settings/"
    "com.android.settings.Settings}\n"
    "  mShowingLockscreen=false\n"
)
_ACTIVITY_HOME = (
    "  mResumedActivity: ActivityRecord{111 u0 "
    "com.android.launcher3/.Launcher t1}\n"
)
_ACTIVITY_SETTINGS = (
    "  mResumedActivity: ActivityRecord{222 u0 "
    "com.android.settings/.Settings t2}\n"
)


def _ready_mock(**overrides) -> _AdbMock:
    kw = dict(
        power=_POWER_ON_AWAKE,
        window=_WINDOW_HOME,
        activity=_ACTIVITY_HOME,
        boot="1",
        provisioned="1",
        user_setup="1",
    )
    kw.update(overrides)
    return _AdbMock(**kw)


def _assert_read_only(mock: _AdbMock):
    """核心只读边界断言：mock 收到的所有命令都不含任何恢复动作关键字。"""
    tokens = mock.all_tokens()
    for bad in _RECOVERY_TOKENS:
        assert bad not in tokens, f"只读预检违规：发起了恢复类命令片段 {bad!r}: {tokens}"
    # 正面校验：全部应为只读采集命令（getprop / dumpsys / settings get）。
    for call in mock.calls:
        joined = " ".join(call).lower()
        assert (
            "getprop" in joined
            or "dumpsys" in joined
            or "settings get" in joined
        ), f"出现非只读采集命令：{call}"


# ===========================================================================
# 分类判定
# ===========================================================================
class TestClassification:
    def test_device_ready(self):
        mock = _ready_mock()
        r = DeviceReadinessChecker(adb_runner=mock).check()
        assert r.classification == DEVICE_READY
        assert r.ready is True
        assert r.screen_on is True
        assert r.interactive is True
        assert r.keyguard_locked is False
        assert r.is_home_foreground is True
        _assert_read_only(mock)

    def test_device_locked(self):
        mock = _ready_mock(window=_WINDOW_LOCKED)
        r = DeviceReadinessChecker(adb_runner=mock).check()
        assert r.classification == DEVICE_LOCKED
        assert r.ready is False
        _assert_read_only(mock)

    def test_device_oobe_provisioned(self):
        mock = _ready_mock(provisioned="0")
        r = DeviceReadinessChecker(adb_runner=mock).check()
        assert r.classification == DEVICE_OOBE
        assert r.ready is False
        _assert_read_only(mock)

    def test_device_oobe_user_setup(self):
        mock = _ready_mock(user_setup="0")
        r = DeviceReadinessChecker(adb_runner=mock).check()
        assert r.classification == DEVICE_OOBE
        _assert_read_only(mock)

    def test_device_black_screen_off(self):
        mock = _ready_mock(power=_POWER_OFF)
        r = DeviceReadinessChecker(adb_runner=mock).check()
        assert r.classification == DEVICE_BLACK_SCREEN
        assert r.ready is False
        _assert_read_only(mock)

    def test_device_not_home(self):
        mock = _ready_mock(window=_WINDOW_NOT_HOME, activity=_ACTIVITY_SETTINGS)
        r = DeviceReadinessChecker(adb_runner=mock).check()
        assert r.classification == DEVICE_NOT_HOME
        assert r.ready is False
        assert r.is_home_foreground is False
        _assert_read_only(mock)

    def test_locked_takes_priority_over_black(self):
        """锁屏优先于黑屏判定（顺序：Keyguard → OOBE → 黑屏 → 非桌面）。"""
        mock = _ready_mock(power=_POWER_OFF, window=_WINDOW_LOCKED)
        r = DeviceReadinessChecker(adb_runner=mock).check()
        assert r.classification == DEVICE_LOCKED
        _assert_read_only(mock)


# ===========================================================================
# 只读边界：截图诊断黑屏路径也不得触发恢复动作
# ===========================================================================
class TestReadOnlyBoundary:
    def test_records_raw_values(self):
        """记录每项原始采集值与总耗时（需求 15.9，只读版：无恢复动作字段）。"""
        mock = _ready_mock()
        r = DeviceReadinessChecker(adb_runner=mock).check()
        assert r.boot_completed == "1"
        assert r.device_provisioned == "1"
        assert r.user_setup_complete == "1"
        assert r.duration >= 0.0
        assert isinstance(r.raw, dict) and r.raw

    def test_screenshot_diag_true_black_no_recovery(self):
        """结合截图诊断判 True_Black_Screen 时，仍不得发起任何恢复命令。"""

        class _Diag:
            def analyze(self, png, screen_on=None, interactive=None):
                class _R:
                    classification = "True_Black_Screen"
                return _R()

        mock = _ready_mock(power=_POWER_OFF)
        r = DeviceReadinessChecker(
            adb_runner=mock,
            screenshot_diagnostics=_Diag(),
            capture_png=lambda: b"\x89PNG",
        ).check()
        assert r.classification == DEVICE_BLACK_SCREEN
        assert r.screenshot_diagnosis == "True_Black_Screen"
        _assert_read_only(mock)

    def test_collection_failure_degrades_not_recovers(self):
        """单项采集异常降级为空串留档，绝不触发恢复动作。"""

        def flaky(args):
            if "power" in args:
                raise RuntimeError("adb offline")
            return _ready_mock()(args)

        # 用一个记录器包裹，验证没有恢复命令
        calls: list[list[str]] = []

        def recording(args):
            calls.append(list(args))
            return flaky(args)

        r = DeviceReadinessChecker(adb_runner=recording).check()
        tokens = " ".join(" ".join(c) for c in calls).lower()
        for bad in _RECOVERY_TOKENS:
            assert bad not in tokens
        # 采集失败留档
        assert any("error" in str(v).lower() for v in r.raw.values())

    def test_device_id_passed_but_still_read_only(self):
        """指定 device_id 时命令仍只读（校验默认 runner 未被使用不影响 mock）。"""
        mock = _ready_mock()
        DeviceReadinessChecker(device_id="ABC123", adb_runner=mock).check()
        _assert_read_only(mock)


# ===========================================================================
# 纯函数解析器
# ===========================================================================
class TestParsers:
    def test_parse_screen_on(self):
        assert _parse_screen_on("Display Power: state=ON") is True
        assert _parse_screen_on("Display Power: state=OFF") is False
        assert _parse_screen_on("mScreenOn=true") is True
        assert _parse_screen_on("mScreenOn=false") is False
        assert _parse_screen_on("") is None
        assert _parse_screen_on("no hint here") is None

    def test_parse_interactive(self):
        assert _parse_interactive("mWakefulness=Awake") is True
        assert _parse_interactive("mWakefulness=Asleep") is False
        assert _parse_interactive("mInteractive=true") is True
        assert _parse_interactive("mInteractive=false") is False
        assert _parse_interactive("") is None

    def test_parse_keyguard_locked(self):
        assert _parse_keyguard_locked("mShowingLockscreen=true") is True
        assert _parse_keyguard_locked("mShowingLockscreen=false") is False
        assert _parse_keyguard_locked("mKeyguardShowing=true") is True
        assert _parse_keyguard_locked("") is None
        assert _parse_keyguard_locked("nothing") is None

    def test_parse_foreground_activity(self):
        got = _parse_foreground_activity(_ACTIVITY_HOME)
        assert got is not None and "launcher3" in got.lower()
        assert _parse_foreground_activity("") is None

    def test_parse_foreground_window(self):
        got = _parse_foreground_window(_WINDOW_HOME)
        assert got is not None and "launcher3" in got.lower()
        assert _parse_foreground_window("") is None

    def test_is_home(self):
        assert _is_home("com.android.launcher3/.Launcher") is True
        assert _is_home("com.miui.home/.Launcher") is True
        assert _is_home("com.android.settings/.Settings") is False
        assert _is_home(None) is None

    def test_is_oobe(self):
        assert _is_oobe("0", "1") is True
        assert _is_oobe("1", "0") is True
        assert _is_oobe("1", "1") is False
        # 采集失败(None)时保守不判 OOBE
        assert _is_oobe(None, None) is False
        assert _is_oobe(None, "1") is False

    def test_clean(self):
        assert _clean("  1  ") == "1"
        assert _clean("") is None
        assert _clean("   ") is None
        assert _clean(None) is None


# ===========================================================================
# 属性测试：解析器对任意 dumpsys 文本不抛异常，且返回值域受限
# ===========================================================================
class TestParserProperties:
    @settings(max_examples=100)
    @given(st.text(max_size=200))
    def test_screen_on_never_raises(self, text):
        """_parse_screen_on 对任意文本返回 True/False/None，绝不抛异常。"""
        assert _parse_screen_on(text) in (True, False, None)

    @settings(max_examples=100)
    @given(st.text(max_size=200))
    def test_keyguard_never_raises(self, text):
        assert _parse_keyguard_locked(text) in (True, False, None)

    @settings(max_examples=100)
    @given(st.text(max_size=200))
    def test_is_oobe_only_bool(self, text):
        """_is_oobe 对任意组合仅返回 bool。"""
        assert _is_oobe(text, None) in (True, False)
        assert _is_oobe(None, text) in (True, False)
