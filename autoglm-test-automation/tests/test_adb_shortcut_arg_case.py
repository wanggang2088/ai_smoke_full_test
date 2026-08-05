# -*- coding: utf-8 -*-
"""@adb 快捷指令的大小写处理与报错质量。

独立成文件而不是塞进 test_runner.py：后者当前有一批引用了尚未合入实现的测试
（`_dismiss_popups` 等），整体跑是红的，本次修复的验证不该被那些噪声埋掉。

覆盖三件事：
  1. 带参数指令**保留参数原始大小写** —— Android 包名/类名/路径大小写敏感；
  2. 指令关键字仍**大小写不敏感** —— 修 bug 不能牺牲书写自由度；
  3. 漏写参数报「缺少参数」而不是「未支持的指令」。
"""
import subprocess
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
def captured(runner):
    """替换 _adb_run，记录最终传给 adb 的参数列表。"""
    seen = {}

    def fake(args, timeout, action):
        seen["args"] = list(args)
        return ""

    runner._adb_run = fake
    return runner, seen


class TestArgumentCasePreserved:
    """参数大小写必须原样传给 adb。

    历史问题：实现曾把整个 raw 做 `.lower()` 再切参数，于是
        @adb:shell pm clear com.transsion.XOSLauncher
          → 实际执行 pm clear com.transsion.xoslauncher（包名不存在）
    这类破坏只在运行期暴露，且报错看不出真因。
    """

    def test_shell_keeps_package_name_case(self, captured):
        r, seen = captured
        r._run_adb_shortcut("@adb:shell pm clear com.transsion.XOSLauncher", 15)
        assert seen["args"] == ["shell", "pm clear com.transsion.XOSLauncher"]

    def test_shell_keeps_activity_class_case(self, captured):
        """类名错一个字母就 ClassNotFoundException。"""
        r, seen = captured
        r._run_adb_shortcut(
            "@adb:shell am start -n com.android.Settings/.MainActivity", 15
        )
        assert seen["args"] == [
            "shell", "am start -n com.android.Settings/.MainActivity"
        ]

    def test_push_keeps_path_case(self, captured):
        r, seen = captured
        r._run_adb_shortcut(r"@adb:push D:\Cases\TestApp.apk /sdcard/TestApp.apk", 15)
        assert seen["args"] == [
            "push", r"D:\Cases\TestApp.apk", "/sdcard/TestApp.apk"
        ]

    def test_pull_keeps_path_case(self, captured):
        r, seen = captured
        r._run_adb_shortcut(
            r"@adb:pull /sdcard/Download/Report.JSON D:\Out\Report.JSON", 15
        )
        assert seen["args"] == [
            "pull", "/sdcard/Download/Report.JSON", r"D:\Out\Report.JSON"
        ]


class TestKeywordCaseInsensitive:
    """关键字大小写不敏感 —— 用例书写不该被强制小写。"""

    @pytest.mark.parametrize("action", ["@adb:shell id", "@adb:SHELL id", "@adb:Shell id"])
    def test_shell_keyword(self, action, captured):
        r, seen = captured
        r._run_adb_shortcut(action, 15)
        assert seen["args"] == ["shell", "id"]

    @pytest.mark.parametrize("action", ["@adb:home", "@adb:HOME", "@adb:Home"])
    def test_keyevent_keyword(self, action, captured):
        r, seen = captured
        r._run_adb_shortcut(action, 15)
        assert seen["args"][:3] == ["shell", "input", "keyevent"]

    @pytest.mark.parametrize("action", ["@adb:back", "@adb:BACK"])
    def test_back_keyword(self, action, captured):
        r, seen = captured
        r._run_adb_shortcut(action, 15)
        assert seen["args"][:3] == ["shell", "input", "keyevent"]

    def test_edit_mode_keyword(self, runner):
        called = {"n": 0}
        runner._enter_edit_mode = lambda t, a: called.__setitem__("n", 1)
        assert runner._run_adb_shortcut("@adb:EDIT_MODE", 15) == 0
        assert called["n"] == 1

    @pytest.mark.parametrize(
        "action", ["@adb:PUSH a.txt /sdcard/a.txt", "@adb:Pull /sdcard/a.txt a.txt"]
    )
    def test_transfer_keyword(self, action, captured):
        r, seen = captured
        r._run_adb_shortcut(action, 15)
        assert seen["args"][0] in ("push", "pull")


class TestErrorMessages:
    @pytest.mark.parametrize(
        "action", ["@adb:shell", "@adb:shell   ", "@adb:push", "@adb:pull", "@adb:PUSH"]
    )
    def test_missing_argument_says_missing_argument(self, action, runner):
        """漏写参数要报「缺少参数」。

        raw 已 strip，裸关键字对 startswith("shell ") 一律为假，不单独拦就会掉到
        末尾报「未支持的 @adb 指令」—— 用户写的其实是支持的指令、只是忘了参数，
        照那个报错去查会完全跑偏。
        """
        with pytest.raises(ValueError, match="缺少参数"):
            runner._run_adb_shortcut(action, 15)

    def test_unknown_command_still_raises(self, runner):
        with pytest.raises(ValueError, match="未支持"):
            runner._run_adb_shortcut("@adb:not_a_real_command", 15)

    def test_empty_command_raises(self, runner):
        with pytest.raises(ValueError, match="无效"):
            runner._run_adb_shortcut("@adb:", 15)

    @pytest.mark.parametrize(
        "bad", ["@adb:push only_one_arg", "@adb:pull only_one_arg"]
    )
    def test_transfer_arg_count_validated(self, bad, runner):
        with pytest.raises(ValueError, match="格式错误"):
            runner._run_adb_shortcut(bad, 15)


class TestAdbRunErrorDetail:
    """adb 失败信息要带 returncode 与 stdout。

    adb 有一类失败**只写 stdout 不写 stderr**（`adb push` 的
    "no devices/emulators found"、pm 命令的 Failure 等），只报 stderr 会得到
    空消息，排查时完全没线索。
    """

    def test_includes_returncode_and_stdout(self, runner, monkeypatch):
        import autoglm_test.runner as runner_module

        def fake_run(*a, **kw):
            raise subprocess.CalledProcessError(
                returncode=1, cmd=["adb", "push"],
                output="adb: error: failed to copy: No such file",
                stderr="",
            )

        monkeypatch.setattr(runner_module.subprocess, "run", fake_run)
        with pytest.raises(RuntimeError) as ei:
            runner._adb_run(["push", "a", "b"], 15, "@adb:push a b")
        msg = str(ei.value)
        assert "returncode=1" in msg
        assert "failed to copy" in msg      # stdout 里的真因必须出现
