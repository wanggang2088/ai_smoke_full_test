"""黑屏恢复与归因：截图全黑时先唤醒解锁重拍，救不回来就判 platform_failure。

为什么单独成文件（别按文件名当遗留删掉）
--------------------------------------
这条链路横跨 screenshot_diagnostics（判近黑）、runner（恢复 + 改判定）、
device_readiness（亮屏解析）三处，且**回归的是一次具体的线上事故**，
集中在一个文件里才能把因果讲清楚。

事故回放（2026-09-23 整机冒烟 run 3bb0a65e，设备 CO9MDAYA17000004）::

    mScreenOffTimeoutSetting=15000     ← 屏幕 15 秒就灭
    Wake Locks: size=0

AI 单步推理 30~150 秒 → 每条用例执行**途中**必然息屏 → screencap 全黑。
当时的行为链：
  1. `device_readiness._parse_screen_on` 只翻 dumpsys power，而该 ROM 的
     `Display Power:` 后面是对象地址、没有 state= → screen_on 恒 None；
  2. `runner._diagnose_shot` 把套件**开场**的 readiness 快照当实时状态传下去
     （interactive 恒 True，一个套件 30 分钟所有截图共用）；
  3. `screenshot_diagnostics` 见 screen_on 不是 True → 判 True_Black_Screen
     → **跳过重拍**（那轮 61 张全黑图 recaptured 全是 false）；
  4. 黑图原样喂给视觉裁判，裁判答"当前屏幕为纯黑色，无搜索输入框"、confidence=1.0；
  5. 插件 failure_classifier 见 FAILED + 高置信度 → business_failed → **拦住研发 MR**。

base + Launcher 两个仓库 40 条非通过用例里，33 条是这条链路造成的假失败。
"""
from __future__ import annotations

import base64
import io
from types import SimpleNamespace

import pytest
from PIL import Image

from autoglm_test import runner as runner_module
from autoglm_test.device_readiness import _parse_screen_on
from autoglm_test.models import AssertResult, RunnerConfig, StepStatus, TestStep
from autoglm_test.runner import BLACK_SCREEN_UNRECOVERED_PREFIX, TestRunner


def _png_b64(color: tuple[int, int, int], size=(16, 24)) -> str:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, "PNG")
    return base64.b64encode(buf.getvalue()).decode()


BLACK = _png_b64((0, 0, 0))
BRIGHT = _png_b64((200, 200, 200))


@pytest.fixture(autouse=True)
def _no_real_sleep(monkeypatch):
    """掐掉 _wake_and_unlock 里的真实等待。

    它为等唤醒动画有 3 处 time.sleep，不掐的话本文件要跑 20 秒 ——
    单测里等的是真实时间，换不来任何额外覆盖。
    """
    monkeypatch.setattr(runner_module.time, "sleep", lambda _s: None)


class _FakeShotManager:
    """按序返回预置截图的 ScreenshotManager 替身。

    最后一张之后重复返回最后一张 —— 恢复重拍次数不该被测试的队列长度绑死。
    """

    def __init__(self, b64_sequence: list[str]):
        self._seq = list(b64_sequence)
        self._index = 0
        self.captured_labels: list[str] = []
        self._latest = None

    def set_context(self, *args, **kwargs) -> None:  # pragma: no cover - 接口占位
        pass

    def capture(self, label: str):
        self.captured_labels.append(label)
        b64 = self._seq[min(self._index, len(self._seq) - 1)]
        self._index += 1
        shot = SimpleNamespace(path=f"/tmp/{label}_{self._index}.png", base64_content=b64)
        self._latest = shot
        return shot

    def get_latest(self):
        return self._latest


class _StubChecker:
    """记录每次裁判看到的截图 base64，用于验证"断言用的是恢复后的新图"。"""

    def __init__(self, passed: bool = True):
        self.seen: list[str] = []
        self._passed = passed

    def check(self, screenshot_b64: str, assertion: str) -> AssertResult:
        self.seen.append(screenshot_b64)
        return AssertResult(
            passed=self._passed, assertion=assertion,
            explanation="stub", confidence=1.0,
        )


def _make_runner(tmp_path, shots: list[str], *, checker=None, screen_state="OFF",
                 wakefulness="Asleep") -> tuple[TestRunner, _FakeShotManager, list[list[str]]]:
    """造一个开了截图诊断、且所有 adb 调用都被拦截的 runner。"""
    config = RunnerConfig(
        output_dir=str(tmp_path),
        device_id="dev-black",
        max_retries=0,
        screenshot_diagnostics_enabled=True,
        case_home_reset=False,
    )
    mgr = _FakeShotManager(shots)
    runner = TestRunner(
        config=config,
        agent=None,
        assertion_checker=checker,
        screenshot_manager=mgr,
        screen_record_manager=None,
    )

    adb_calls: list[list[str]] = []

    def fake_adb_run(args, timeout, action):
        adb_calls.append(list(args))
        joined = " ".join(args)
        if "mScreenState" in joined:
            return f"  mScreenState={screen_state}"
        if "mWakefulness" in joined:
            return f"  mWakefulness={wakefulness}"
        return ""

    runner._adb_run = fake_adb_run  # type: ignore[method-assign]
    return runner, mgr, adb_calls


def _step(assertion: str = "") -> TestStep:
    # 用 @adb:home 当动作：走 adb 直通分支，不需要 agent，动作本身必定成功
    return TestStep(
        action="@adb:home", assertion=assertion,
        screenshot_after=True, screenshot_before=False, timeout=10,
    )


class TestUnrecoveredBlackScreenBecomesError:
    """救不回来的黑屏必须判 ERROR —— 那是 platform_failure 的入口。"""

    # 这几条都带**视觉断言**：黑屏恢复的存在意义就是"别让裁判看黑图"，
    # 所以它只在 assertion_type=visual 时才触发（见 runner 里 allow_black_recovery
    # 的注释、以及下面 TestRecoverySuppressedWhenAssertionIgnoresScreenshot）。
    # 原先这里用无断言的 _step()，那只是图省事的载体；断言类型成为判据后必须写明，
    # 否则测的是"被豁免"的路径，和 docstring 描述的意图不符。
    def test_step_marked_error_with_contract_prefix(self, tmp_path):
        """全黑 + 唤醒后仍全黑 → ERROR，消息带跨包契约前缀。"""
        runner, mgr, _ = _make_runner(tmp_path, [BLACK, BLACK])

        result = runner._execute_step(_step("页面显示搜索框"))

        assert result.status == StepStatus.ERROR
        assert result.error_message.startswith(BLACK_SCREEN_UNRECOVERED_PREFIX)

    def test_error_message_names_the_cause(self, tmp_path):
        """消息要写明"屏幕已熄灭"而不只是"黑屏"。

        灭屏（改 screen_off_timeout）和亮屏抓不到画面（截图链路/合成层）
        是两种完全不同的处理方式，报告里必须分得出来。
        """
        runner, _, _ = _make_runner(tmp_path, [BLACK, BLACK], screen_state="OFF")

        result = runner._execute_step(_step("页面显示搜索框"))

        assert "屏幕已熄灭" in result.error_message
        assert "screen_on=False" in result.error_message

    def test_bright_screen_but_black_shot_reported_differently(self, tmp_path):
        """屏幕亮着却抓到全黑 → 归因写"截图链路/合成层"，不是灭屏。"""
        runner, _, _ = _make_runner(
            tmp_path, [BLACK, BLACK], screen_state="ON", wakefulness="Awake"
        )

        result = runner._execute_step(_step())

        assert result.status == StepStatus.ERROR
        assert "截图链路" in result.error_message

    def test_black_shot_never_reaches_the_judge(self, tmp_path):
        """核心：黑图不许喂给视觉裁判。

        这是那轮 33 条假失败的直接成因 —— 裁判会对着黑图给出
        "当前屏幕为纯黑色" + confidence=1.0，被归成业务失败拦住 MR。
        """
        checker = _StubChecker(passed=False)
        runner, _, _ = _make_runner(tmp_path, [BLACK, BLACK], checker=checker)

        result = runner._execute_step(_step("页面显示搜索框"))

        assert result.status == StepStatus.ERROR
        assert checker.seen == [], "黑屏未恢复时不该调用视觉裁判"


class TestRecoveredBlackScreen:
    """唤醒能救回来时，用例要照常验证，不能白白判失败。"""

    def test_recovered_step_not_marked_error(self, tmp_path):
        """全黑 → 唤醒后变亮 → 步骤不判 ERROR。"""
        runner, _, _ = _make_runner(tmp_path, [BLACK, BRIGHT])

        result = runner._execute_step(_step())

        assert result.status == StepStatus.PASSED
        assert not (result.error_message or "")

    def test_assertion_uses_recovered_shot(self, tmp_path):
        """断言必须看恢复后的新图。

        这是"走 screenshot_manager.capture() 而不是自己调 screencap"的理由：
        capture() 会更新 manager 的 _latest，步骤 5 的 get_latest() 才能拿到新图。
        自己抓的话裁判还是看那张黑图，恢复就白做了。
        """
        checker = _StubChecker(passed=True)
        runner, _, _ = _make_runner(tmp_path, [BLACK, BRIGHT], checker=checker)

        result = runner._execute_step(_step("页面显示搜索框"))

        assert result.status == StepStatus.PASSED
        assert checker.seen == [BRIGHT], "裁判应看到恢复后的亮图"

    def test_recovery_shot_recorded_in_screenshots(self, tmp_path):
        """恢复图路径要进 screenshots，报告里能看到"黑屏 → 恢复后"这一对。"""
        runner, _, _ = _make_runner(tmp_path, [BLACK, BRIGHT])

        result = runner._execute_step(_step("页面显示搜索框"))

        assert len(result.screenshots) == 2, f"缺恢复图: {result.screenshots}"
        assert "black_screen_recovery" in result.screenshots[1]

    def test_recovery_sends_wakeup_not_power(self, tmp_path):
        """恢复必须用 KEYCODE_WAKEUP：POWER 在亮屏时会把屏幕关掉。"""
        runner, _, adb_calls = _make_runner(tmp_path, [BLACK, BRIGHT])

        runner._execute_step(_step("页面显示搜索框"))

        flat = " | ".join(" ".join(c) for c in adb_calls)
        assert "KEYCODE_WAKEUP" in flat
        assert "KEYCODE_POWER" not in flat
        assert "dismiss-keyguard" in flat


class TestNoOverheadOnNormalFrames:
    """正常亮图不该付出任何恢复代价。"""

    def test_bright_frame_triggers_no_recapture(self, tmp_path):
        """亮图：只截一张，不重拍、不唤醒。"""
        runner, mgr, adb_calls = _make_runner(tmp_path, [BRIGHT])

        result = runner._execute_step(_step())

        assert result.status == StepStatus.PASSED
        assert mgr.captured_labels == ["after_@adb:home"]
        flat = " | ".join(" ".join(c) for c in adb_calls)
        assert "KEYCODE_WAKEUP" not in flat

    def test_bright_frame_skips_dumpsys(self, tmp_path):
        """亮图不该读 dumpsys —— 每步多两次重量级 dump 是实打实的耗时。"""
        runner, _, adb_calls = _make_runner(tmp_path, [BRIGHT])

        runner._execute_step(_step())

        flat = " | ".join(" ".join(c) for c in adb_calls)
        assert "mScreenState" not in flat
        assert "mWakefulness" not in flat


class TestLiveDeviceStateReader:
    """_read_device_screen_state：亮屏走 dumpsys display，可交互走 dumpsys power。"""

    def test_reads_on_and_awake(self, tmp_path):
        runner, _, _ = _make_runner(
            tmp_path, [BRIGHT], screen_state="ON", wakefulness="Awake"
        )
        assert runner._read_device_screen_state() == (True, True)

    def test_doze_is_not_screen_on(self, tmp_path):
        """DOZE（AOD）下 screencap 同样近黑，不能当亮屏。"""
        runner, _, _ = _make_runner(
            tmp_path, [BRIGHT], screen_state="DOZE", wakefulness="Dozing"
        )
        assert runner._read_device_screen_state() == (False, False)

    def test_unreadable_state_is_none_not_guess(self, tmp_path):
        """读不到就返回 None，不猜 —— 猜错会把黑屏归错因。"""
        runner, _, _ = _make_runner(tmp_path, [BRIGHT])
        runner._adb_run = lambda args, timeout, action: ""  # type: ignore[method-assign]
        assert runner._read_device_screen_state() == (None, None)

    def test_adb_failure_does_not_raise(self, tmp_path):
        """adb 抛异常时按未知处理，不能让诊断把步骤带崩。"""
        runner, _, _ = _make_runner(tmp_path, [BRIGHT])

        def boom(args, timeout, action):
            raise RuntimeError("device offline")

        runner._adb_run = boom  # type: ignore[method-assign]
        assert runner._read_device_screen_state() == (None, None)


class TestParseScreenOnFromDisplayDump:
    """亮屏解析必须认 dumpsys display 的 mScreenState。

    实测 CO9m-17.0.0.036 的 dumpsys power 片段（run 3bb0a65e 的真实内容）里
    `Display Power:` 后面是对象地址，既没有 state= 也没有 mScreenOn/mInteractive。
    """

    # 真机 dump 原文（截取），不是编造的格式
    REAL_POWER_DUMP = (
        "Power Manager State:\n"
        "  mWakefulness=Awake\n"
        "  mWakefulnessChanging=false\n"
        "  mIsPowered=true\n"
        "  mScreenOffTimeoutSetting=15000\n"
        "  Display Power: com.android.server.power.PowerManagerService$2@7f23629\n"
    )

    def test_power_dump_alone_yields_none(self):
        """只给 power dump：这台设备上解析不出亮屏状态（这就是原 bug 的成因）。"""
        assert _parse_screen_on(self.REAL_POWER_DUMP) is None

    def test_display_dump_provides_screen_state(self):
        """补上 dumpsys display 后能正确判亮屏。"""
        assert _parse_screen_on(self.REAL_POWER_DUMP, "  mScreenState=ON\n") is True
        assert _parse_screen_on(self.REAL_POWER_DUMP, "  mScreenState=OFF\n") is False

    def test_doze_is_not_on(self):
        assert _parse_screen_on("", "  mScreenState=DOZE\n") is False

    def test_display_dump_wins_over_legacy_power_field(self):
        """两者都有时以 display 为准：它是实时的屏幕状态。"""
        power = "Display Power: state=ON\n"
        assert _parse_screen_on(power, "  mScreenState=OFF\n") is False

    def test_aosp_power_format_still_works(self):
        """AOSP 原生格式（有 state=）不受影响。"""
        assert _parse_screen_on("Display Power: state=ON\n") is True
        assert _parse_screen_on("Display Power: state=OFF\n") is False

    def test_legacy_mscreenon_still_works(self):
        assert _parse_screen_on("mScreenOn=true\n") is True
        assert _parse_screen_on("mScreenOn=false\n") is False


def test_prefix_matches_plugin_contract():
    """跨包契约：前缀改了必须同步插件 failure_classifier，否则黑屏会归错责任人。

    插件侧 `_BLACK_SCREEN_ERROR_PREFIX` 靠这个字符串把该步归成
    platform_failure/black_screen（owner=lab）。不一致时会掉到
    REASON_FRAMEWORK_ERROR 兜底 —— owner 变成模块研发，而这明明是设备环境问题。
    插件包在另一个工程、不随框架分发，只能靠这条断言把字面值锁死。
    """
    assert BLACK_SCREEN_UNRECOVERED_PREFIX == "BLACK_SCREEN_UNRECOVERED:"


class TestRecoverySuppressedWhenAssertionIgnoresScreenshot:
    """回归 run 26635f85：黑屏恢复不能破坏"以灭屏为验证目标"的用例。

    事故链（LK7KDEVA17000031，MTK/高通都复现）：
      1. 用例 `@adb:shell input keyevent 26` 成功灭屏，该步 passed；
      2. 执行后截图全黑 → 诊断判 TRUE_BLACK_SCREEN；
      3. 回调 `_recapture_after_wake` 发 KEYCODE_WAKEUP，**把屏幕又点亮**；
      4. 紧接着的命令断言读 mWakefulness/mScreenState → Awake/ON → 判否。
    报告上表现为"灭屏那步 passed、下一步却说屏幕是亮的"，自相矛盾极难定位；
    截图序列能看到 灭屏 → black_screen_recovery 又亮屏 这一对。

    而且它是**竞态**：断言自带 within 轮询，抢在恢复动作之前读到 Asleep 就通过。
    NAS case_stats 里这两条用例曾连续 20 次全通过（20 台设备），某次却全挂 ——
    正是这个竞态，不是机型差异，也不是用例写错。

    判据是"本步断言要不要看图"，不是"动作像不像灭屏"：
    失败用例的灭屏步 assertion 为空（assertion_type=none），断言在后续步骤，
    所以只豁免 cmd 类型是不够的。
    """

    def test_no_assertion_black_screen_not_woken(self, tmp_path):
        """assertion_type=none：没人看这张图，不该唤醒（正是事故现场）。"""
        runner, mgr, adb_calls = _make_runner(tmp_path, [BLACK, BRIGHT])

        result = runner._execute_step(_step())

        flat = " | ".join(" ".join(c) for c in adb_calls)
        assert "KEYCODE_WAKEUP" not in flat, "灭屏被框架唤醒了，会毁掉后续状态断言"
        assert mgr.captured_labels == ["after_@adb:home"], "不该有恢复重拍"
        assert result.status == StepStatus.PASSED, "预期内的黑屏不该判 ERROR"

    def test_cmd_assertion_black_screen_not_woken(self, tmp_path):
        """命令断言读 adb 值、压根不看图 → 恢复纯属副作用。"""
        runner, mgr, adb_calls = _make_runner(tmp_path, [BLACK, BRIGHT])
        step = _step("@adb:shell dumpsys power | grep -c mWakefulness=Asleep => gt 0")

        runner._execute_step(step)

        flat = " | ".join(" ".join(c) for c in adb_calls)
        assert "KEYCODE_WAKEUP" not in flat
        assert mgr.captured_labels == ["after_@adb:home"]

    def test_luma_assertion_black_screen_not_woken(self, tmp_path):
        """亮度断言测的就是暗 —— 唤醒会直接篡改被测量的对象。"""
        runner, mgr, adb_calls = _make_runner(tmp_path, [BLACK, BRIGHT])
        step = _step("@luma:full => lt 10")

        runner._execute_step(step)

        flat = " | ".join(" ".join(c) for c in adb_calls)
        assert "KEYCODE_WAKEUP" not in flat
        assert mgr.captured_labels == ["after_@adb:home"]

    def test_suppressed_black_screen_never_marked_error(self, tmp_path):
        """豁免时即便"仍然全黑"也不判 ERROR：这黑屏是用例要的结果。"""
        runner, _, _ = _make_runner(tmp_path, [BLACK, BLACK])

        result = runner._execute_step(_step())

        assert result.status == StepStatus.PASSED
        assert not (result.error_message or "")

    def test_visual_assertion_still_recovers(self, tmp_path):
        """另一侧不能修坏：视觉断言要看图，黑屏必须照旧唤醒重拍。"""
        checker = _StubChecker(passed=True)
        runner, mgr, adb_calls = _make_runner(tmp_path, [BLACK, BRIGHT], checker=checker)

        result = runner._execute_step(_step("页面显示搜索框"))

        flat = " | ".join(" ".join(c) for c in adb_calls)
        assert "KEYCODE_WAKEUP" in flat, "视觉断言的黑屏恢复被误关掉了"
        assert "black_screen_recovery" in mgr.captured_labels[1]
        assert result.status == StepStatus.PASSED
        assert checker.seen == [BRIGHT], "裁判仍应看到恢复后的亮图"

    def test_visual_assertion_unrecovered_still_errors(self, tmp_path):
        """视觉断言 + 救不回来 → 仍要判 ERROR（platform_failure 入口不能丢）。"""
        checker = _StubChecker(passed=False)
        runner, _, _ = _make_runner(tmp_path, [BLACK, BLACK], checker=checker)

        result = runner._execute_step(_step("页面显示搜索框"))

        assert result.status == StepStatus.ERROR
        assert result.error_message.startswith(BLACK_SCREEN_UNRECOVERED_PREFIX)
        assert checker.seen == []


class TestRecoverySuppressedFlagInDiagnosis:
    """诊断结果要能区分"没救"和"刻意不救"，否则排查会以为机制又失效了。"""

    def test_flag_set_when_suppressed(self):
        from autoglm_test.screenshot_diagnostics import (
            TRUE_BLACK_SCREEN,
            ScreenshotDiagnostics,
        )

        d = ScreenshotDiagnostics(recapture=lambda: BRIGHT.encode())
        r = d.analyze(
            base64.b64decode(BLACK), screen_on=False, interactive=False,
            allow_recovery=False,
        )

        assert r.classification == TRUE_BLACK_SCREEN
        assert r.recovery_suppressed is True
        assert r.recaptured is False
        assert r.needs_manual_analysis is False
        assert r.to_dict()["recovery_suppressed"] is True

    def test_flag_absent_when_recovery_allowed(self):
        from autoglm_test.screenshot_diagnostics import ScreenshotDiagnostics

        d = ScreenshotDiagnostics(recapture=lambda: base64.b64decode(BRIGHT))
        r = d.analyze(
            base64.b64decode(BLACK), screen_on=False, interactive=False,
            allow_recovery=True,
        )

        assert r.recovery_suppressed is False
        assert r.recaptured is True
