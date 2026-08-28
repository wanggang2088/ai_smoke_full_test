# -*- coding: utf-8 -*-
"""`@adb:text <内容>` 文本输入直通指令。

独立成文件而不是塞进 test_runner.py：后者体量已 150KB+，且历史上有一批引用未合入
实现的测试，新指令的验证不该被那些噪声埋掉（与 test_adb_shortcut_arg_case.py 同理）。

这条指令的价值是把"往已聚焦的输入框打一串固定文字"从 AI 视觉推理里摘出来 ——
该动作没有任何需要视觉判断的地方，交给模型要白烧一轮推理（实测 4~8s）。

覆盖的重点全部围绕**静默失败**（打不进去但不报错，最难排查）：
  1. 空格必须转 `%s`，否则 adb 拼命令时内容被截断，只有第一段进了输入框；
  2. 非 ASCII 必须显式报错 —— 原生 input text 打不了中文且**不报错**；
  3. 内容大小写必须原样保留 —— 搜索关键词大小写敏感；
  4. 裸写 `@adb:text` 报「缺少参数」而非「未支持的指令」，别把排查带偏。
"""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from autoglm_test.models import RunnerConfig        # noqa: E402
from autoglm_test.runner import TestRunner          # noqa: E402


@pytest.fixture()
def slept(monkeypatch):
    """拦掉 time.sleep 并记录睡了多久，避免测试等真实时间。"""
    import autoglm_test.runner as runner_module

    record = []
    monkeypatch.setattr(runner_module.time, "sleep", lambda s: record.append(s))
    return record


@pytest.fixture()
def captured(slept):
    """构造 TestRunner，替换 _adb_run 记录最终传给 adb 的参数列表。"""
    runner = TestRunner(RunnerConfig(device_id="dev-1", max_retries=0))
    seen = {}

    def fake(args, timeout, action):
        seen["args"] = list(args)
        seen["timeout"] = timeout
        return ""

    runner._adb_run = fake
    return runner, seen


@pytest.fixture()
def runner(slept):
    return TestRunner(RunnerConfig(device_id="dev-1", max_retries=0))


class TestBasicInput:
    def test_single_word(self, captured):
        r, seen = captured
        assert r._run_adb_shortcut("@adb:text Videos", 15) == 0
        assert seen["args"] == ["shell", "input", "text", "'Videos'"]

    def test_returns_zero_agent_steps(self, captured):
        """返回 0 表示没走大模型 —— 这是这条指令存在的全部意义。"""
        r, _ = captured
        assert r._run_adb_shortcut("@adb:text Videos", 15) == 0

    def test_content_case_preserved(self, captured):
        """搜索关键词大小写敏感，不能被关键字匹配的 lower() 顺手破坏。"""
        r, seen = captured
        r._run_adb_shortcut("@adb:text PhoneMaster", 15)
        assert seen["args"] == ["shell", "input", "text", "'PhoneMaster'"]

    def test_timeout_has_floor(self, captured):
        """沿用其它指令的下限逻辑：过小的 timeout 抬到 5s。"""
        r, seen = captured
        r._run_adb_shortcut("@adb:text Videos", 1)
        assert seen["timeout"] == 5


class TestSpaceEscaping:
    """空格转 %s 是 `input text` 的既定约定（AOSP Input.java 把 %s 还原成空格）。

    不转会发生什么：adb 把参数拼成设备端 shell 命令，`input text Add to Home`
    变成三个参数，`input` 只取第一个 —— 输入框里只出现 "Add"，不报任何错。
    """

    def test_space_becomes_percent_s(self, captured):
        r, seen = captured
        r._run_adb_shortcut("@adb:text Add to Home", 15)
        assert seen["args"] == ["shell", "input", "text", "'Add%sto%sHome'"]

    def test_multiple_spaces_all_converted(self, captured):
        r, seen = captured
        r._run_adb_shortcut("@adb:text a b c d", 15)
        assert seen["args"][3] == "'a%sb%sc%sd'"

    def test_leading_trailing_spaces_stripped(self, captured):
        """首尾空格是书写噪声，不该被当成要输入的内容。"""
        r, seen = captured
        r._run_adb_shortcut("@adb:text    Videos   ", 15)
        assert seen["args"][3] == "'Videos'"


class TestKeywordAliases:
    @pytest.mark.parametrize(
        "action",
        [
            "@adb:text Videos",
            "@adb:TEXT Videos",
            "@adb:Text Videos",
            "@adb:input_text Videos",
            "@adb:type Videos",
        ],
    )
    def test_aliases_and_case_insensitive(self, action, captured):
        r, seen = captured
        r._run_adb_shortcut(action, 15)
        assert seen["args"] == ["shell", "input", "text", "'Videos'"]


class TestRejectSilentFailure:
    """三类必须**显式报错**的输入，否则就是静默失败。"""

    @pytest.mark.parametrize("action", ["@adb:text", "@adb:text   ", "@adb:TYPE"])
    def test_missing_content_says_missing_argument(self, action, runner):
        with pytest.raises(ValueError, match="缺少参数"):
            runner._run_adb_shortcut(action, 15)

    @pytest.mark.parametrize("content", ["视频", "Videos视频", "café"])
    def test_non_ascii_rejected(self, content, runner):
        """原生 input text 走 KeyCharacterMap，打不了多字节字符且不报错。"""
        with pytest.raises(ValueError, match="ASCII"):
            runner._run_adb_shortcut(f"@adb:text {content}", 15)

    def test_single_quote_rejected(self, runner):
        """内容用单引号包给设备端 shell，内含单引号会破坏引号配对。"""
        with pytest.raises(ValueError, match="单引号"):
            runner._run_adb_shortcut("@adb:text it's", 15)

    def test_non_ascii_error_names_the_workaround(self, runner):
        """报错要告诉用户下一步怎么做，否则他只知道"不行"、不知道"怎么办"。"""
        with pytest.raises(ValueError) as ei:
            runner._run_adb_shortcut("@adb:text 视频", 15)
        assert "ADBKeyboard" in str(ei.value)


class TestSettleWait:
    """输入后要等结果列表刷新，否则下一步断言会拍到没刷新的旧列表。"""

    def test_default_settle_applied(self, captured, slept):
        r, _ = captured
        r._run_adb_shortcut("@adb:text Videos", 15)
        assert pytest.approx(1.5) == slept[-1]

    def test_env_override_respected(self, captured, slept, monkeypatch):
        """用毫秒 + _env_int：_env_float 只收 (0,1) 开区间，
        拿它兜 1.5s 这类值会让环境变量覆盖被静默拒掉。"""
        monkeypatch.setenv("AUTOGLM_INPUT_TEXT_SETTLE_MS", "3000")
        r, _ = captured
        r._run_adb_shortcut("@adb:text Videos", 15)
        assert pytest.approx(3.0) == slept[-1]

    def test_env_override_invalid_falls_back(self, captured, slept, monkeypatch):
        monkeypatch.setenv("AUTOGLM_INPUT_TEXT_SETTLE_MS", "abc")
        r, _ = captured
        r._run_adb_shortcut("@adb:text Videos", 15)
        assert pytest.approx(1.5) == slept[-1]
