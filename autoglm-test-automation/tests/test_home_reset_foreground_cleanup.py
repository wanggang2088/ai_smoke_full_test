"""用例前归位的两项加固：收起通知栏 + 清掉前台残留应用。

为什么单独成文件（别按文件名当遗留删掉）
--------------------------------------
回归的是 run 3bb0a65e（2026-09-23 整机冒烟）里 Launcher 套件两类连锁失败，
每一类都不是被测代码的问题，而是归位没做干净：

**一、全屏游戏霸屏 5 分钟，连废 5 条用例**
`SF-202608-310477-01`（a-z 抽屉搜索）在视觉兜底阶段误点启动了 Mobile Legends。
22:41:49 起截图从 408 KB（正常 A-Z 页）变成 3.5 MB（游戏画面，带 GameSpace
性能浮层），一直持续到 22:46:52。期间 270809 / 826163 / 622605 / 310478 四条用例
的 `@adb:edit_mode` 全在游戏界面上执行，裁判理由是"底部显示对话气泡
Follow my move. Let's set off!"。**归位每条都发了 `@adb:home`，一次都没退出去**
—— 全屏游戏用 immersive 模式并拦截 HOME 键，按键按不掉。

**二、通知栏占住焦点，app-recent 15 条全死在 setup**
`am start` 拉起目标 Activity 后，`dumpsys window | grep mCurrentFocus` 读到的是
`Window{c7b00b1 u0 NotificationShade}`，焦点断言永远不成立。15 条用例一条都没跑到
Recent 的真实验证，全被记成 platform_failure「用例执行异常」。
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from autoglm_test import runner as runner_module
from autoglm_test.models import RunnerConfig
from autoglm_test.runner import TestRunner

# run 3bb0a65e 实测的 mCurrentFocus 原文
FOCUS_LAUNCHER = (
    "  mCurrentFocus=Window{56df3a4 u0 "
    "com.transsion.launcher3/com.android.launcher3.uioverrides.QuickstepLauncher}"
)
FOCUS_LAUNCHER_SETTINGS = (
    "  mCurrentFocus=Window{5197778 u0 "
    "com.transsion.launcher3/com.transsion.launcher3.setting.TrSettingActivity}"
)
FOCUS_SHADE = "  mCurrentFocus=Window{c7b00b1 u0 NotificationShade}"
FOCUS_SETTINGS = (
    "  mCurrentFocus=Window{eb7112c u0 com.android.settings/com.android.settings.Settings}"
)
FOCUS_GAME = (
    "  mCurrentFocus=Window{9a1b2c3 u0 com.mobile.legends/com.mobile.legends.MainActivity}"
)
FOCUS_SYSTEMUI = "  mCurrentFocus=Window{1234567 u0 com.android.systemui/...ImageWallpaper}"
FOCUS_IME = (
    "  mCurrentFocus=Window{abc1234 u0 com.android.adbkeyboard/com.android.adbkeyboard.AdbIME}"
)
FOCUS_NULL = "  mCurrentFocus=null"


@pytest.fixture(autouse=True)
def _no_real_sleep(monkeypatch):
    monkeypatch.setattr(runner_module.time, "sleep", lambda _s: None)


def _runner(tmp_path, focus_line: str = FOCUS_LAUNCHER):
    """造 runner 并拦截所有 adb 调用，返回 (runner, calls)。"""
    config = RunnerConfig(output_dir=str(tmp_path), device_id="dev-reset", max_retries=0)
    runner = TestRunner(
        config=config, agent=None, assertion_checker=None,
        screenshot_manager=None, screen_record_manager=None,
    )
    calls: list[str] = []

    def fake_adb_run(args, timeout, action):
        joined = " ".join(args)
        calls.append(joined)
        if "mCurrentFocus" in joined:
            return focus_line
        if "mScreenState" in joined:
            return "  mScreenState=ON"
        return ""

    runner._adb_run = fake_adb_run  # type: ignore[method-assign]
    return runner, calls


class TestForceStopForegroundApp:
    """前台残留应用必须被 force-stop —— home 按不掉 immersive 应用。"""

    def test_game_is_force_stopped(self, tmp_path):
        """霸屏的游戏要被杀掉，这是那 5 条连锁失败的止损点。"""
        runner, calls = _runner(tmp_path, FOCUS_GAME)

        killed = runner._force_stop_foreground_app()

        assert killed == "com.mobile.legends"
        assert any("am force-stop com.mobile.legends" in c for c in calls)

    def test_settings_is_force_stopped(self, tmp_path):
        """归位时停在设置页是上一条用例的残留，该清掉。

        实测 SF-202608-606686-01「通知存在性检查」就因为起点是 Settings 而判否
        （裁判：当前显示的是手机设置界面，而非桌面）。
        """
        runner, calls = _runner(tmp_path, FOCUS_SETTINGS)

        killed = runner._force_stop_foreground_app()

        assert killed == "com.android.settings"

    def test_launcher_is_kept_alive(self, tmp_path):
        """桌面绝不能杀 —— 杀了就没有桌面可归。"""
        runner, calls = _runner(tmp_path, FOCUS_LAUNCHER)

        killed = runner._force_stop_foreground_app()

        assert killed == ""
        assert not any("force-stop" in c for c in calls)

    def test_launcher_own_settings_page_is_kept_alive(self, tmp_path):
        """Launcher 的桌面设置页属于 launcher 进程，杀它等于杀桌面。

        实测 SF-202609-076705-01 遇到的残留正是
        com.transsion.launcher3/...TrSettingActivity。它该由 home 退出，不是 force-stop。
        """
        runner, calls = _runner(tmp_path, FOCUS_LAUNCHER_SETTINGS)

        assert runner._force_stop_foreground_app() == ""
        assert not any("force-stop" in c for c in calls)

    def test_systemui_is_kept_alive(self, tmp_path):
        """杀 SystemUI 会让状态栏/导航栏短暂消失，后续手势与截图都受影响。"""
        runner, calls = _runner(tmp_path, FOCUS_SYSTEMUI)

        assert runner._force_stop_foreground_app() == ""
        assert not any("force-stop" in c for c in calls)

    def test_input_method_is_kept_alive(self, tmp_path):
        """杀输入法会连带废掉后续所有 @adb:text 与文字输入用例。"""
        runner, calls = _runner(tmp_path, FOCUS_IME)

        assert runner._force_stop_foreground_app() == ""
        assert not any("force-stop" in c for c in calls)

    def test_notification_shade_is_not_force_stopped(self, tmp_path):
        """通知栏是系统窗口、没有包名，force-stop 无从下手（由 collapse 处理）。"""
        runner, calls = _runner(tmp_path, FOCUS_SHADE)

        assert runner._force_stop_foreground_app() == ""
        assert not any("force-stop" in c for c in calls)

    def test_null_focus_does_nothing(self, tmp_path):
        """读不到焦点窗口时不动手 —— 宁可不清，也不要乱杀。"""
        runner, calls = _runner(tmp_path, FOCUS_NULL)

        assert runner._force_stop_foreground_app() == ""
        assert not any("force-stop" in c for c in calls)

    def test_unreadable_focus_does_nothing(self, tmp_path):
        """dumpsys 返回空：同样不动手。"""
        runner, calls = _runner(tmp_path, "")

        assert runner._force_stop_foreground_app() == ""
        assert not any("force-stop" in c for c in calls)


class TestReadForegroundPackage:
    def test_parses_package_from_focus_line(self, tmp_path):
        runner, _ = _runner(tmp_path, FOCUS_GAME)
        assert runner._read_foreground_package() == "com.mobile.legends"

    def test_shade_yields_empty(self, tmp_path):
        runner, _ = _runner(tmp_path, FOCUS_SHADE)
        assert runner._read_foreground_package() == ""

    def test_null_yields_empty(self, tmp_path):
        runner, _ = _runner(tmp_path, FOCUS_NULL)
        assert runner._read_foreground_package() == ""


class TestResetToHomeOrdering:
    """归位顺序：唤醒 → 收通知栏 → 杀前台 → home → 清弹窗。"""

    def test_full_sequence_on_game_foreground(self, tmp_path):
        runner, calls = _runner(tmp_path, FOCUS_GAME)
        # 弹窗检测走 uiautomator dump，这里让它读不到控件即视为无弹窗
        runner._find_dismiss_button = lambda timeout, action: None  # type: ignore[method-assign]

        runner._reset_to_home()

        def idx(needle: str) -> int:
            for i, c in enumerate(calls):
                if needle in c:
                    return i
            raise AssertionError(f"归位未执行 {needle}: {calls}")

        assert idx("KEYCODE_WAKEUP") < idx("statusbar collapse")
        assert idx("statusbar collapse") < idx("force-stop")
        # 先杀掉占前台的 app，再按 home 才能真正落到桌面
        assert idx("force-stop") < idx("KEYCODE_HOME")

    def test_collapse_runs_even_when_foreground_is_launcher(self, tmp_path):
        """通知栏收起是无条件的：shade 展开时前台包名仍可能是 launcher。"""
        runner, calls = _runner(tmp_path, FOCUS_LAUNCHER)
        runner._find_dismiss_button = lambda timeout, action: None  # type: ignore[method-assign]

        runner._reset_to_home()

        assert any("statusbar collapse" in c for c in calls)
        assert not any("force-stop" in c for c in calls)

    def test_skip_home_still_collapses_and_cleans(self, tmp_path):
        """skip_home=True（用例 setup 自己写了 home）时，收通知栏和清前台照做。

        用例里的 `@adb:home` 同样按不掉 immersive 游戏、也收不起通知栏，
        跳过这两步等于把坑留给用例。
        """
        runner, calls = _runner(tmp_path, FOCUS_GAME)
        runner._find_dismiss_button = lambda timeout, action: None  # type: ignore[method-assign]

        runner._reset_to_home(skip_home=True)

        assert any("statusbar collapse" in c for c in calls)
        assert any("force-stop com.mobile.legends" in c for c in calls)
        assert not any("KEYCODE_HOME" in c for c in calls)

    def test_reset_survives_adb_failures(self, tmp_path):
        """每一步都失败时归位不抛异常 —— 归位是尽力而为，不该让用例判错。"""
        runner, _ = _runner(tmp_path)

        def boom(args, timeout, action):
            raise RuntimeError("device offline")

        runner._adb_run = boom  # type: ignore[method-assign]

        runner._reset_to_home()  # 不抛即通过


class TestCollapseStatusBar:
    def test_uses_cmd_statusbar_collapse(self, tmp_path):
        runner, calls = _runner(tmp_path)

        runner._collapse_status_bar()

        assert any("cmd statusbar collapse" in c for c in calls)

    def test_tolerates_unsupported_command(self, tmp_path):
        """部分机型没有 cmd statusbar：命令里已带 `; true`，不该因非 0 退出码抛错。"""
        runner, calls = _runner(tmp_path)

        runner._collapse_status_bar()

        collapse = next(c for c in calls if "statusbar collapse" in c)
        assert "true" in collapse, f"缺少失败兜底: {collapse}"
