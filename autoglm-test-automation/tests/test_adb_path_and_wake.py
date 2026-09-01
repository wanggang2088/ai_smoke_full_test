"""@adb:push/pull 相对路径基准 与 用例前唤醒解锁 的回归测试。

这两件事修的是同一次线上事故里暴露的两个独立缺陷（framework-base 冒烟 22 条
里 7 条失败）：

  1. **@adb:push 相对路径基准错**：原实现把 local_path 原样透传给 adb，相对路径
     的基准是进程 CWD（Agent 工作区），而研发写用例时的心智模型是"相对我这份
     cases.yaml"。实测 `@adb:push smoke/smoke_brightness_sample.mp4` 报
     `cannot stat`，而文件确实在 `base/smoke/` 下（84KB）—— 报错指向"文件缺失"，
     把人带到"素材没同步到 NAS"的错方向。

  2. **用例前归位唤不醒灭屏设备**：一条 AOD 用例 `input keyevent 26` 熄屏等 AOD，
     AOD 没起来就停在纯黑灭屏；它的 teardown 只 WAKEUP 不解锁，停在锁屏页。
     随后 4 条用例全废：2 条断言判否（裁判解释"当前截图为纯黑色"）、2 条卡在
     第 1 步滑动手势各 6 分钟（Agent 看不到 UI 反复重试到超时）。
     原 _reset_to_home 只按 home + 清弹窗，两者在灭屏/锁屏下都是空转。

独立成文件的理由同 test_adb_shortcut_arg_case.py：test_runner.py 里有一批
引用未合入实现的测试、整体是红的，本次验证不该被那些噪声埋掉。
"""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from autoglm_test.models import RunnerConfig        # noqa: E402
from autoglm_test.runner import TestRunner          # noqa: E402


@pytest.fixture()
def runner(monkeypatch):
    """构造 TestRunner 并拦掉 sleep，避免测试等真实时间。"""
    import autoglm_test.runner as runner_module

    monkeypatch.setattr(runner_module.time, "sleep", lambda s: None)
    return TestRunner(RunnerConfig(device_id="dev-1", max_retries=0))


@pytest.fixture()
def spy(runner):
    """替换 _adb_run，记录每次传给 adb 的参数列表；返回 (runner, calls)。"""
    calls: list[list[str]] = []

    def fake(args, timeout, action):
        calls.append(list(args))
        return ""

    runner._adb_run = fake
    return runner, calls


# ---------------------------------------------------------------------------
# 1. @adb:push / @adb:pull 的本地路径基准
# ---------------------------------------------------------------------------

class TestLocalPathBase:
    """本地侧相对路径必须以**套件目录**为基准，不是进程 CWD。"""

    def test_push_relative_resolved_against_suite_dir(self, spy, tmp_path):
        r, calls = spy
        r._suite_dir = str(tmp_path)

        r._run_adb_shortcut("@adb:push smoke/a.mp4 /sdcard/a.mp4", 15)

        assert len(calls) == 1
        args = calls[0]
        assert args[0] == "push"
        # 关键断言：传给 adb 的是绝对路径，且落在套件目录下
        assert os_path_equal(args[1], tmp_path / "smoke" / "a.mp4")
        assert args[2] == "/sdcard/a.mp4"

    def test_pull_local_side_also_resolved(self, spy, tmp_path):
        """pull 的本地侧是目标路径，同样要落在用例旁边而不是 Agent 工作区。"""
        r, calls = spy
        r._suite_dir = str(tmp_path)

        r._run_adb_shortcut("@adb:pull /sdcard/log.txt out/log.txt", 15)

        args = calls[0]
        assert args[0] == "pull"
        assert args[1] == "/sdcard/log.txt"          # remote 侧原样
        assert os_path_equal(args[2], tmp_path / "out" / "log.txt")

    def test_absolute_local_path_left_untouched(self, spy, tmp_path):
        """用例显式写绝对路径时不改写（少数场景要引用机器上的固定素材）。"""
        r, calls = spy
        r._suite_dir = str(tmp_path)
        abs_src = str(Path(tmp_path) / "fixed.mp4")

        r._run_adb_shortcut(f"@adb:push {abs_src} /sdcard/fixed.mp4", 15)

        assert calls[0][1] == abs_src

    def test_falls_back_to_cwd_when_suite_dir_unknown(self, spy):
        """未走 run_suite（_suite_dir 为空）时退回 CWD，与改动前行为一致。"""
        import os

        r, calls = spy
        r._suite_dir = ""

        r._run_adb_shortcut("@adb:push rel.mp4 /sdcard/rel.mp4", 15)

        assert calls[0][1] == os.path.abspath(os.path.join(os.getcwd(), "rel.mp4"))

    def test_missing_file_is_not_pre_checked(self, spy, tmp_path):
        """**刻意不做存在性校验**：交给 adb 报 cannot stat。

        提前 stat 会把"NAS 偶发不可达"误判成"文件缺失"，也会打断只关心参数
        传递的既有测试（用 a.txt 之类占位路径）。
        """
        r, calls = spy
        r._suite_dir = str(tmp_path)      # 目录下什么都没有

        r._run_adb_shortcut("@adb:push nope.mp4 /sdcard/nope.mp4", 15)

        assert len(calls) == 1            # 照样发给了 adb，没在框架层拦掉

    @pytest.mark.parametrize("action", [
        "@adb:push  /sdcard/x",           # 只有一个参数
        "@adb:pull /sdcard/x",            # 只有一个参数
    ])
    def test_arg_count_still_validated(self, spy, action):
        """参数个数校验不能因为加了路径解析而失效。"""
        r, _calls = spy
        with pytest.raises(ValueError):
            r._run_adb_shortcut(action, 15)


def os_path_equal(actual: str, expected) -> bool:
    """路径比较：规避 Windows 大小写与分隔符差异。"""
    import os

    return os.path.normcase(os.path.abspath(actual)) == os.path.normcase(
        os.path.abspath(str(expected))
    )


# ---------------------------------------------------------------------------
# 2. 用例前唤醒解锁
# ---------------------------------------------------------------------------

def _joined(calls: list[list[str]]) -> str:
    """把所有 adb 调用拼成一个字符串，便于做"包含"断言。"""
    return "\n".join(" ".join(c) for c in calls)


class TestWakeAndUnlock:
    """灭屏/锁屏下 home 是空转，归位必须先唤醒解锁。"""

    def test_wakeup_uses_keycode_wakeup_not_power(self, spy):
        """**必须用 KEYCODE_WAKEUP 而不是 KEYCODE_POWER**。

        POWER 是开关语义：屏幕本来亮着时按它会把屏幕关掉，正好制造出想避免的
        黑屏。WAKEUP 幂等，已亮屏时无副作用。
        """
        r, calls = spy
        r._wake_and_unlock(15)

        text = _joined(calls)
        assert "KEYCODE_WAKEUP" in text
        assert "KEYCODE_POWER" not in text, "用 POWER 会在已亮屏时把屏幕关掉"

    def test_dismiss_keyguard_issued(self, spy):
        r, calls = spy
        r._wake_and_unlock(15)
        assert "dismiss-keyguard" in _joined(calls)

    def test_shell_pipeline_passed_as_single_arg(self, spy):
        """管道/分号必须在**单个字符串**里。

        _adb_run 走 subprocess 不带 shell=True，拆成 ["...", ";", "true"] 会把
        ";" "true" 当字面参数传给 adb 而不是 shell 语法。
        """
        r, calls = spy
        r._wake_and_unlock(15)

        for args in calls:
            assert ";" not in args, f"分号被拆成独立参数: {args}"
            assert "|" not in args, f"管道被拆成独立参数: {args}"

    def test_reset_to_home_wakes_before_home(self, spy):
        """唤醒必须在按 home **之前** —— 灭屏下 home 无效。"""
        r, calls = spy
        r._dismiss_popups = lambda *a, **kw: None      # 弹窗清理与本用例无关

        r._reset_to_home(15)

        text = _joined(calls)
        assert "KEYCODE_WAKEUP" in text and "KEYCODE_HOME" in text
        assert text.index("KEYCODE_WAKEUP") < text.index("KEYCODE_HOME")

    def test_wake_still_done_when_skip_home(self, spy):
        """skip_home=True 时唤醒照做。

        用例 setup 里的 `@adb:home` 同样唤不醒灭屏设备，跳过唤醒等于把坑留给它。
        """
        r, calls = spy
        r._dismiss_popups = lambda *a, **kw: None

        r._reset_to_home(15, skip_home=True)

        text = _joined(calls)
        assert "KEYCODE_WAKEUP" in text
        assert "KEYCODE_HOME" not in text          # home 确实跳过了

    def test_wake_failure_does_not_break_reset(self, runner):
        """唤醒失败只告警：归位是尽力而为，不该因它让用例判错。"""
        def boom(args, timeout, action):
            raise RuntimeError("adb 掉线")

        runner._adb_run = boom
        runner._dismiss_popups = lambda *a, **kw: None

        runner._reset_to_home(15)      # 不抛异常即通过

    def test_supplementary_wakeup_when_screen_not_on(self, runner, monkeypatch):
        """首次唤醒后仍非 ON 时补一次 WAKEUP（少数机型从 doze 出来会吃掉首次）。"""
        import autoglm_test.runner as runner_module

        monkeypatch.setattr(runner_module.time, "sleep", lambda s: None)
        calls: list[list[str]] = []

        def fake(args, timeout, action):
            calls.append(list(args))
            if "mScreenState" in " ".join(args):
                return "mScreenState=DOZE"      # 仍未亮
            return ""

        runner._adb_run = fake
        runner._wake_and_unlock(15)

        wake_count = sum("KEYCODE_WAKEUP" in " ".join(c) for c in calls)
        assert wake_count == 2, f"应补一次唤醒，实际 {wake_count} 次"

    def test_no_supplementary_wakeup_when_screen_on(self, runner, monkeypatch):
        import autoglm_test.runner as runner_module

        monkeypatch.setattr(runner_module.time, "sleep", lambda s: None)
        calls: list[list[str]] = []

        def fake(args, timeout, action):
            calls.append(list(args))
            if "mScreenState" in " ".join(args):
                return "mScreenState=ON"
            return ""

        runner._adb_run = fake
        runner._wake_and_unlock(15)

        wake_count = sum("KEYCODE_WAKEUP" in " ".join(c) for c in calls)
        assert wake_count == 1, "屏幕已亮不该重复唤醒"

    def test_unreadable_screen_state_does_not_guess(self, runner, monkeypatch):
        """读不到 mScreenState（机型字段名有差异）时不猜、不补按。"""
        import autoglm_test.runner as runner_module

        monkeypatch.setattr(runner_module.time, "sleep", lambda s: None)
        calls: list[list[str]] = []

        def fake(args, timeout, action):
            calls.append(list(args))
            return ""          # 空输出

        runner._adb_run = fake
        runner._wake_and_unlock(15)

        wake_count = sum("KEYCODE_WAKEUP" in " ".join(c) for c in calls)
        assert wake_count == 1


class TestWakeupShortcut:
    """@adb:wakeup 也要能在用例里直接用。"""

    def test_wakeup_shortcut_supported(self, spy):
        r, calls = spy
        r._run_adb_shortcut("@adb:wakeup", 15)
        assert "KEYCODE_WAKEUP" in _joined(calls)

    def test_wakeup_keyword_case_insensitive(self, spy):
        r, calls = spy
        r._run_adb_shortcut("@adb:WAKEUP", 15)
        assert "KEYCODE_WAKEUP" in _joined(calls)
