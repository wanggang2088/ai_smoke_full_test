"""用例前归位清理「最近任务」后台应用 + `@adb:launch` 冷启动直通指令。

为什么单独成文件（别按文件名当遗留删掉）
--------------------------------------
**一、归位只杀前台，漏掉后台 task 栈**
16306705AR100136（Infinix X6878）只读实测：teardown `@adb:home` 后前台是 launcher，
`_force_stop_foreground_app` 什么都不杀；`dumpsys activity recents` 里却挂着 12 个
后台 task，Settings 停在 `Settings$DisplaySettingsActivity`。下一条用例点图标 /
`am start` 回到的是这个子页面而不是首页。用例里因此手写了十几处
`am force-stop com.android.settings`。

**二、自然语言"在桌面点击设置图标"偶发找错应用**
`@adb:launch <package>` / `@adb:launch action=<intent.action>` 让启动变成确定性操作：
force-stop → 启动 → 轮询 mCurrentFocus 确认焦点落到目标包，不成立判 ERROR。

全部用 mock，不连真机。
"""
from __future__ import annotations

import pytest

from autoglm_test import runner as runner_module
from autoglm_test.models import RunnerConfig
from autoglm_test.runner import TestRunner, _parse_recent_task_packages

# 16306705AR100136 实测 `dumpsys activity recents` 片段（保留真实缩进与字段）
RECENTS_REAL = """\
ACTIVITY MANAGER RECENT TASKS (dumpsys activity recents)
  RecentTasks:
  * Recent #0: Task{7ef1dc2 #314 type=home I=com.transsion.launcher3/com.android.launcher3.uioverrides.QuickstepLauncher}
    userId=0 effectiveUid=u0a160 mCallingUid=0 mUserSetupComplete=true mCallingPackage=null
    intent={act=android.intent.action.MAIN cat=[android.intent.category.HOME] flg=0x10000100 cmp=com.transsion.launcher3/com.android.launcher3.uioverrides.QuickstepLauncher}
    realActivity={com.transsion.launcher3/com.android.launcher3.uioverrides.QuickstepLauncher}
  * Recent #1: Task{c3b7048 #348 type=standard A=1000:com.android.settings nonResizable}
    userId=0 effectiveUid=1000 mCallingUid=1000 mUserSetupComplete=true mCallingPackage=com.android.settings
    realActivity={com.android.settings/com.android.settings.Settings$DisplaySettingsActivity}
  * Recent #2: Task{5545d7d #342 type=standard A=1000:com.android.settings.root nonResizable}
    realActivity={com.android.settings/com.android.settings.homepage.SettingsHomepageActivity}
  * Recent #3: Task{3f35dc0 #321 type=standard A=10199:com.google.android.gm}
    realActivity={com.google.android.gm/com.google.android.gm.ui.MailActivityGmail}
  * Recent #7: Task{f0421f0 #299 type=standard A=10148:com.transsion.camera.app.CameraActivity nonResizable}
    realActivity={com.transsion.camera/com.transsion.camera.app.CameraActivity}
  * Recent #8: Task{aa11bb2 #298 type=standard A=10050:com.android.adbkeyboard}
    realActivity={com.android.adbkeyboard/com.android.adbkeyboard.SettingsActivity}
  * Recent #9: Task{bb22cc3 #297 type=standard A=10060:com.transsion.launcher3}
    realActivity={com.transsion.launcher3/com.transsion.launcher3.setting.TrSettingActivity}
"""

# 16306705AR100136 完整 dump 的真实结构（节选）：Task 块里是 `mActivityComponent=`，
# `realActivity={}` 只出现在后面的 `Visible recent tasks` 段 —— 按"Task 块内找
# realActivity"解析会把所有 realActivity 归到最后一个 Task 块，只解析出 1 个包
# （首轮真机跑就是这么漏的）。
RECENTS_REAL_FULL = """\
ACTIVITY MANAGER RECENT TASKS (dumpsys activity recents)
mRecentsUid=10237
mRecentsComponent=ComponentInfo{com.transsion.launcher3/com.android.quickstep.RecentsActivity}
mHiddenTasks=[Task{e514f9 #307 type=standard A=1000:com.android.settings nonResizable}]
  Recent tasks:
  * Recent #0: Task{7ef1dc2 #314 type=home I=com.transsion.launcher3/com.android.launcher3.uioverrides.QuickstepLauncher}
    intent={act=android.intent.action.MAIN cat=[android.intent.category.HOME] flg=0x10000100 cmp=com.transsion.launcher3/com.android.launcher3.uioverrides.QuickstepLauncher}
    mActivityComponent=com.transsion.launcher3/com.android.launcher3.uioverrides.QuickstepLauncher
    autoRemoveRecents=false isPersistable=true activityType=2
  * Recent #1: Task{ad71394 #362 type=standard A=1000:com.android.settings nonResizable}
    affinity=1000:com.android.settings
    intent={act=android.settings.DISPLAY_SETTINGS flg=0x10000000 xflg=0x4 cmp=com.android.settings/.Settings$DisplaySettingsActivity}
    mActivityComponent=com.android.settings/.Settings$DisplaySettingsActivity
    Activities=[]
  * Recent #2: Task{c416e13 #359 type=standard A=10133:android.task.contacts nonResizable minWidth=810 minHeight=1200}
    affinity=10133:android.task.contacts
    mActivityComponent=com.sh.smart.caller/com.android.dialer.main.impl.MainActivity
    Activities=[ActivityRecord{95142074 u0 com.google.android.permissioncontroller/com.android.permissioncontroller.permission.ui.GrantPermissionsActivity t359}]
  * Recent #9: Task{f0421f0 #299 type=standard A=10148:com.transsion.camera.app.CameraActivity nonResizable}
    mActivityComponent=com.transsion.camera/.app.CameraActivity
  Visible recent tasks (most recent first):
  * RecentTaskInfo #0: 
    id=362 userId=0 hasTask=false lastActiveTime=441131018
    baseIntent=Intent { act=android.settings.DISPLAY_SETTINGS flg=0x10000000 cmp=com.android.settings/.Settings$DisplaySettingsActivity }
    realActivity={com.android.settings/com.android.settings.Settings$DisplaySettingsActivity}
    isExcluded=false activityType=standard windowingMode=fullscreen supportsMultiWindow=false
     * RecentTaskInfo #1: 
    id=359 userId=0 hasTask=true lastActiveTime=440919298
    realActivity={com.sh.smart.caller/com.android.dialer.main.impl.MainActivity}
     * RecentTaskInfo #2: 
    id=299 userId=0 hasTask=false
    realActivity={com.transsion.camera/com.transsion.camera.app.CameraActivity}
     * RecentTaskInfo #3: 
    id=400 userId=0 hasTask=true
    realActivity={com.google.android.gm/com.google.android.gm.ui.MailActivityGmail}
     * RecentTaskInfo #4: 
    id=314 userId=0 hasTask=true
    realActivity={com.other.home/com.other.home.Home}
    isExcluded=false activityType=home windowingMode=fullscreen
"""

FOCUS_LAUNCHER = (
    "  mCurrentFocus=Window{4815306 u0 "
    "com.transsion.launcher3/com.android.launcher3.uioverrides.QuickstepLauncher}"
)
FOCUS_SETTINGS = (
    "  mCurrentFocus=Window{eb7112c u0 com.android.settings/com.android.settings.Settings}"
)
FOCUS_SHADE = "  mCurrentFocus=Window{c7b00b1 u0 NotificationShade}"


@pytest.fixture(autouse=True)
def _no_real_sleep(monkeypatch):
    monkeypatch.setattr(runner_module.time, "sleep", lambda _s: None)


def _runner(tmp_path, responses=None, **config_kwargs):
    """造 runner 并拦截 adb，返回 (runner, calls)。

    responses: [(子串, 返回值或异常), ...]，按顺序匹配第一条包含该子串的命令。
    """
    config = RunnerConfig(
        output_dir=str(tmp_path), device_id="dev-x", max_retries=0, **config_kwargs,
    )
    runner = TestRunner(
        config=config, agent=None, assertion_checker=None,
        screenshot_manager=None, screen_record_manager=None,
    )
    calls: list[list[str]] = []
    table = list(responses or [])

    def fake_adb_run(args, timeout, action):
        calls.append(list(args))
        joined = " ".join(args)
        for needle, value in table:
            if needle in joined:
                if isinstance(value, Exception):
                    raise value
                return value(joined) if callable(value) else value
        if "mScreenState" in joined:
            return "  mScreenState=ON"
        return ""

    runner._adb_run = fake_adb_run  # type: ignore[method-assign]
    return runner, calls


def _joined(calls) -> list[str]:
    return [" ".join(c) for c in calls]


# ---------------------------------------------------------------------------
# 一、recents 解析
# ---------------------------------------------------------------------------

class TestParseRecentTaskPackages:
    def test_real_output_takes_real_activity_not_affinity(self):
        pkgs = _parse_recent_task_packages(RECENTS_REAL)
        # affinity `com.android.settings.root` / `...camera.app.CameraActivity` 不能当包名
        assert "com.android.settings.root" not in pkgs
        assert "com.transsion.camera.app.CameraActivity" not in pkgs
        assert "com.transsion.camera" in pkgs

    def test_home_task_skipped(self):
        pkgs = _parse_recent_task_packages(RECENTS_REAL)
        # Recent #0 是 type=home；Recent #9 的 launcher 设置页不是 home task，解析会保留，
        # 由白名单在清理阶段排除
        assert pkgs.count("com.transsion.launcher3") == 1

    def test_dedup_keeps_order(self):
        pkgs = _parse_recent_task_packages(RECENTS_REAL)
        assert pkgs == [
            "com.android.settings",
            "com.google.android.gm",
            "com.transsion.camera",
            "com.android.adbkeyboard",
            "com.transsion.launcher3",
        ]

    def test_real_full_dump_component_and_visible_section(self):
        """真实结构：Task 块取 mActivityComponent，Visible 段取 realActivity，合并去重。"""
        pkgs = _parse_recent_task_packages(RECENTS_REAL_FULL)
        assert pkgs == [
            "com.android.settings",
            "com.sh.smart.caller",          # 取 mActivityComponent，而非 affinity android.task.contacts
            "com.transsion.camera",
            "com.google.android.gm",        # 只在 Visible 段出现的也要收
        ]

    def test_header_lines_outside_blocks_ignored(self):
        """mRecentsComponent / mHiddenTasks 等表头不属于任何 task 块，不能误收。"""
        pkgs = _parse_recent_task_packages(RECENTS_REAL_FULL)
        assert "com.transsion.launcher3" not in pkgs

    def test_visible_section_home_activity_type_skipped(self):
        assert "com.other.home" not in _parse_recent_task_packages(RECENTS_REAL_FULL)

    @pytest.mark.parametrize("text", ["", "   \n", None, "Failed to write while dumping"])
    def test_empty_or_garbage(self, text):
        assert _parse_recent_task_packages(text) == []

    def test_only_home(self):
        text = (
            "  * Recent #0: Task{1 #1 type=home I=com.x.launcher/.L}\n"
            "    realActivity={com.x.launcher/.L}\n"
        )
        assert _parse_recent_task_packages(text) == []


# ---------------------------------------------------------------------------
# 二、_clear_recent_apps / 归位集成
# ---------------------------------------------------------------------------

class TestClearRecentApps:
    def test_kills_non_whitelisted_in_one_shell(self, tmp_path):
        runner, calls = _runner(tmp_path, [("dumpsys activity recents", RECENTS_REAL)])

        killed = runner._clear_recent_apps()

        assert killed == [
            "com.android.settings", "com.google.android.gm", "com.transsion.camera",
        ]
        stops = [c for c in _joined(calls) if "force-stop" in c]
        assert len(stops) == 1, f"应合并成一次 adb shell: {stops}"
        assert stops[0] == (
            "shell am force-stop com.android.settings; "
            "am force-stop com.google.android.gm; am force-stop com.transsion.camera"
        )

    def test_whitelist_and_adbkeyboard_excluded(self, tmp_path):
        runner, calls = _runner(tmp_path, [("dumpsys activity recents", RECENTS_REAL)])

        runner._clear_recent_apps()

        stop = next(c for c in _joined(calls) if "force-stop" in c)
        assert "launcher3" not in stop
        assert "adbkeyboard" not in stop

    def test_already_stopped_foreground_not_repeated(self, tmp_path):
        runner, _ = _runner(tmp_path, [("dumpsys activity recents", RECENTS_REAL)])

        killed = runner._clear_recent_apps(already_stopped="com.android.settings")

        assert "com.android.settings" not in killed

    def test_empty_recents_no_force_stop(self, tmp_path):
        runner, calls = _runner(tmp_path, [("dumpsys activity recents", "")])

        assert runner._clear_recent_apps() == []
        assert not any("force-stop" in c for c in _joined(calls))

    def test_total_timeout_capped(self, tmp_path):
        seen = {}
        runner, _ = _runner(tmp_path, [("dumpsys activity recents", RECENTS_REAL)])
        inner = runner._adb_run

        def spy(args, timeout, action):
            if "force-stop" in " ".join(args):
                seen["timeout"] = timeout
            return inner(args, timeout, action)

        runner._adb_run = spy  # type: ignore[method-assign]
        runner._clear_recent_apps(timeout=600)
        assert seen["timeout"] == runner_module._RECENTS_CLEAR_TIMEOUT_SEC


class TestResetToHomeClearsRecents:
    def _prep(self, runner):
        runner._find_dismiss_button = lambda timeout, action: None  # type: ignore[method-assign]

    def test_order_after_foreground_before_home(self, tmp_path):
        runner, calls = _runner(tmp_path, [
            ("mCurrentFocus", FOCUS_SETTINGS),
            ("dumpsys activity recents", RECENTS_REAL),
        ])
        self._prep(runner)

        runner._reset_to_home()

        j = _joined(calls)
        fg = j.index("shell am force-stop com.android.settings")
        rec = next(i for i, c in enumerate(j) if "dumpsys activity recents" in c)
        home = next(i for i, c in enumerate(j) if "KEYCODE_HOME" in c)
        assert fg < rec < home
        # 前台已杀过的 settings 不在 recents 批量命令里重复
        batch = next(c for c in j if "am force-stop com.google.android.gm" in c)
        assert "com.android.settings" not in batch

    def test_runs_when_skip_home(self, tmp_path):
        runner, calls = _runner(tmp_path, [
            ("mCurrentFocus", FOCUS_LAUNCHER),
            ("dumpsys activity recents", RECENTS_REAL),
        ])
        self._prep(runner)

        runner._reset_to_home(skip_home=True)

        j = _joined(calls)
        assert any("am force-stop com.google.android.gm" in c for c in j)
        assert not any("KEYCODE_HOME" in c for c in j)

    def test_config_switch_off(self, tmp_path):
        runner, calls = _runner(
            tmp_path,
            [("mCurrentFocus", FOCUS_LAUNCHER), ("dumpsys activity recents", RECENTS_REAL)],
            case_clear_recents=False,
        )
        self._prep(runner)

        runner._reset_to_home()

        assert not any("dumpsys activity recents" in c for c in _joined(calls))

    def test_env_switch_off(self, tmp_path, monkeypatch):
        monkeypatch.setenv("AUTOGLM_CASE_CLEAR_RECENTS", "0")
        runner, calls = _runner(tmp_path, [
            ("mCurrentFocus", FOCUS_LAUNCHER), ("dumpsys activity recents", RECENTS_REAL),
        ])
        self._prep(runner)

        runner._reset_to_home()

        assert not any("dumpsys activity recents" in c for c in _joined(calls))

    def test_env_overrides_config_on(self, tmp_path, monkeypatch):
        monkeypatch.setenv("AUTOGLM_CASE_CLEAR_RECENTS", "1")
        runner, calls = _runner(
            tmp_path,
            [("mCurrentFocus", FOCUS_LAUNCHER), ("dumpsys activity recents", RECENTS_REAL)],
            case_clear_recents=False,
        )
        self._prep(runner)

        runner._reset_to_home()

        assert any("dumpsys activity recents" in c for c in _joined(calls))

    def test_dumpsys_failure_only_warns(self, tmp_path, caplog):
        runner, calls = _runner(tmp_path, [
            ("mCurrentFocus", FOCUS_LAUNCHER),
            ("dumpsys activity recents", RuntimeError("device offline")),
        ])
        self._prep(runner)

        runner._reset_to_home()  # 不抛

        assert "清最近任务后台应用" in caplog.text
        # 失败后 home 照做
        assert any("KEYCODE_HOME" in c for c in _joined(calls))

    def test_force_stop_failure_only_warns(self, tmp_path, caplog):
        runner, calls = _runner(tmp_path, [
            ("mCurrentFocus", FOCUS_LAUNCHER),
            ("dumpsys activity recents", RECENTS_REAL),
            ("am force-stop com.android.settings;", RuntimeError("returncode=1")),
        ])
        self._prep(runner)

        runner._reset_to_home()

        assert "清最近任务后台应用" in caplog.text
        assert any("KEYCODE_HOME" in c for c in _joined(calls))


# ---------------------------------------------------------------------------
# 三、@adb:launch
# ---------------------------------------------------------------------------

RESOLVE_SETTINGS = (
    "priority=0 preferredOrder=0 match=0x108000 specificIndex=-1 isDefault=true\n"
    "com.android.settings/.Settings"
)
RESOLVE_SOUND = (
    "priority=1 preferredOrder=0 match=0x108000 specificIndex=-1 isDefault=true\n"
    "com.android.settings/.Settings$SoundSettingsActivity"
)
AM_START_OK = "Starting: Intent { ... }\nStatus: ok\nLaunchState: COLD\nTotalTime: 512"


@pytest.fixture
def clock(monkeypatch):
    """假时钟：sleep 推进时间，避免焦点超时用例真等。"""
    now = {"t": 1000.0}
    monkeypatch.setattr(runner_module.time, "time", lambda: now["t"])
    monkeypatch.setattr(
        runner_module.time, "sleep", lambda s: now.__setitem__("t", now["t"] + s),
    )
    return now


class TestAdbLaunch:
    def test_package_form_command_sequence(self, tmp_path, clock):
        runner, calls = _runner(tmp_path, [
            ("resolve-activity", RESOLVE_SETTINGS),
            ("am start", AM_START_OK),
            ("mCurrentFocus", FOCUS_SETTINGS),
        ])

        assert runner._run_adb_shortcut("@adb:launch com.android.settings", 30) == 0

        assert calls[:3] == [
            ["shell", "cmd", "package", "resolve-activity", "--brief",
             "-a", "android.intent.action.MAIN",
             "-c", "android.intent.category.LAUNCHER", "com.android.settings"],
            ["shell", "am", "force-stop", "com.android.settings"],
            ["shell", "am", "start", "-W", "-n", "'com.android.settings/.Settings'"],
        ]
        assert "mCurrentFocus" in " ".join(calls[3])

    def test_action_form_command_sequence(self, tmp_path, clock):
        runner, calls = _runner(tmp_path, [
            ("resolve-activity", RESOLVE_SOUND),
            ("am start", AM_START_OK),
            ("mCurrentFocus", FOCUS_SETTINGS),
        ])

        runner._run_adb_shortcut("@adb:launch action=android.settings.SOUND_SETTINGS", 30)

        assert calls[:3] == [
            ["shell", "cmd", "package", "resolve-activity", "--brief",
             "-a", "android.settings.SOUND_SETTINGS"],
            ["shell", "am", "force-stop", "com.android.settings"],
            ["shell", "am", "start", "-W", "-a", "android.settings.SOUND_SETTINGS"],
        ]

    def test_component_with_dollar_is_quoted(self, tmp_path, clock):
        """组件含 `$` 时必须单引号包住，否则设备端 sh 会把 `$Xxx` 展开成空串。"""
        runner, calls = _runner(tmp_path, [
            ("resolve-activity", RESOLVE_SOUND),
            ("am start", AM_START_OK),
            ("mCurrentFocus", FOCUS_SETTINGS),
        ])

        runner._run_adb_shortcut("@adb:launch com.android.settings", 30)

        start = next(c for c in calls if c[:3] == ["shell", "am", "start"])
        assert start[-1] == "'com.android.settings/.Settings$SoundSettingsActivity'"

    def test_package_case_preserved(self, tmp_path, clock):
        """包名大小写敏感，关键字匹配的 lower() 不能波及参数。"""
        focus = "  mCurrentFocus=Window{1 u0 com.transsion.XOSLauncher/com.x.Main}"
        runner, calls = _runner(tmp_path, [
            ("resolve-activity", "com.transsion.XOSLauncher/com.x.Main"),
            ("am start", AM_START_OK),
            ("mCurrentFocus", focus),
        ])

        runner._run_adb_shortcut("@adb:LAUNCH com.transsion.XOSLauncher", 30)

        assert ["shell", "am", "force-stop", "com.transsion.XOSLauncher"] in calls

    def test_action_case_preserved_and_key_case_insensitive(self, tmp_path, clock):
        runner, calls = _runner(tmp_path, [
            ("resolve-activity", RESOLVE_SOUND),
            ("am start", AM_START_OK),
            ("mCurrentFocus", FOCUS_SETTINGS),
        ])

        runner._run_adb_shortcut("@adb:Launch ACTION=android.settings.SOUND_SETTINGS", 30)

        assert ["shell", "am", "start", "-W", "-a", "android.settings.SOUND_SETTINGS"] in calls

    def test_focus_polls_until_target(self, tmp_path, clock):
        """冷启动闪屏期间焦点可能还在桌面，轮询到目标包即成功。"""
        seq = iter([FOCUS_LAUNCHER, FOCUS_LAUNCHER, FOCUS_SETTINGS])
        runner, calls = _runner(tmp_path, [
            ("resolve-activity", RESOLVE_SETTINGS),
            ("am start", AM_START_OK),
            ("mCurrentFocus", lambda _j: next(seq)),
        ])

        runner._run_adb_shortcut("@adb:launch com.android.settings", 30)

        assert sum("mCurrentFocus" in c for c in _joined(calls)) == 3

    def test_focus_timeout_is_error(self, tmp_path, clock):
        runner, _ = _runner(tmp_path, [
            ("resolve-activity", RESOLVE_SETTINGS),
            ("am start", AM_START_OK),
            ("mCurrentFocus", FOCUS_LAUNCHER),
        ])

        with pytest.raises(RuntimeError, match="期望 com.android.settings.*实际焦点 com.transsion.launcher3"):
            runner._run_adb_shortcut("@adb:launch com.android.settings", 10)

    def test_focus_timeout_on_shade_gives_hint(self, tmp_path, clock):
        runner, _ = _runner(tmp_path, [
            ("resolve-activity", RESOLVE_SETTINGS),
            ("am start", AM_START_OK),
            ("mCurrentFocus", FOCUS_SHADE),
        ])

        with pytest.raises(RuntimeError, match="NotificationShade"):
            runner._run_adb_shortcut("@adb:launch com.android.settings", 10)

    def test_package_resolve_fail_falls_back_to_monkey(self, tmp_path, clock):
        runner, calls = _runner(tmp_path, [
            ("resolve-activity", "No activity found"),
            ("monkey", "Events injected: 1"),
            ("mCurrentFocus", FOCUS_SETTINGS),
        ])

        runner._run_adb_shortcut("@adb:launch com.android.settings", 30)

        assert ["shell", "monkey", "-p", "com.android.settings",
                "-c", "android.intent.category.LAUNCHER", "1"] in calls
        assert not any(c[:3] == ["shell", "am", "start"] for c in calls)

    def test_package_not_installed_is_error(self, tmp_path, clock):
        runner, _ = _runner(tmp_path, [
            ("resolve-activity", "No activity found"),
            ("monkey", "** No activities found to run, monkey aborted."),
        ])

        with pytest.raises(RuntimeError, match="未找到桌面入口"):
            runner._run_adb_shortcut("@adb:launch com.not.exist", 30)

    def test_action_resolve_fail_is_error(self, tmp_path, clock):
        runner, calls = _runner(tmp_path, [("resolve-activity", "No activity found")])

        with pytest.raises(RuntimeError, match="无法解析 intent action"):
            runner._run_adb_shortcut("@adb:launch action=android.settings.NOPE", 30)
        # 不知道包名时不应盲目 force-stop / am start
        assert not any("force-stop" in c or "am start" in c for c in _joined(calls))

    def test_action_resolves_to_chooser_is_error(self, tmp_path, clock):
        runner, _ = _runner(tmp_path, [
            ("resolve-activity", "android/com.android.internal.app.ResolverActivity"),
        ])

        with pytest.raises(RuntimeError, match="多个应用"):
            runner._run_adb_shortcut("@adb:launch action=android.intent.action.VIEW", 30)

    def test_am_start_error_output_is_error(self, tmp_path, clock):
        runner, _ = _runner(tmp_path, [
            ("resolve-activity", RESOLVE_SOUND),
            ("am start", "Error: Activity not started, unable to resolve Intent"),
        ])

        with pytest.raises(RuntimeError, match="启动失败"):
            runner._run_adb_shortcut("@adb:launch action=android.settings.SOUND_SETTINGS", 30)

    @pytest.mark.parametrize("action, match", [
        ("@adb:launch", "缺少参数"),
        ("@adb:launch   ", "缺少参数"),
        ("@adb:launch com.android.settings extra", "格式错误"),
        ("@adb:launch settings", "包名不合法"),
        ("@adb:launch com.android.settings;reboot", "包名不合法"),
        ("@adb:launch action=", "intent action 不合法"),
        ("@adb:launch action=a.b;reboot", "intent action 不合法"),
    ])
    def test_bad_arguments(self, tmp_path, clock, action, match):
        runner, calls = _runner(tmp_path)

        with pytest.raises(ValueError, match=match):
            runner._run_adb_shortcut(action, 30)
        assert calls == []

    def test_settle_wait_env_override(self, tmp_path, clock, monkeypatch):
        slept = []
        monkeypatch.setattr(runner_module.time, "sleep", lambda s: slept.append(s))
        monkeypatch.setenv("AUTOGLM_LAUNCH_SETTLE_MS", "3000")
        runner, _ = _runner(tmp_path, [
            ("resolve-activity", RESOLVE_SETTINGS),
            ("am start", AM_START_OK),
            ("mCurrentFocus", FOCUS_SETTINGS),
        ])

        runner._run_adb_shortcut("@adb:launch com.android.settings", 30)

        assert slept[-1] == 3.0
