"""真实 PhoneAgent 契约测试：防止 FakePhoneAgent 按设计假设写成、与 Open-AutoGLM 实际行为不一致。

只替换设备工厂（截图 / 点击）与 model_client（脚本化），PhoneAgent / ActionHandler /
MessageBuilder / parse_action 全部用真实实现。不访问真机、真实模型。
"""

from __future__ import annotations

import copy
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

pytest.importorskip("phone_agent.agent")

import phone_agent.actions.handler as pa_handler  # noqa: E402
import phone_agent.agent as pa_agent  # noqa: E402
from phone_agent.agent import AgentConfig, PhoneAgent  # noqa: E402
from phone_agent.model import ModelConfig  # noqa: E402
from phone_agent.model.client import ModelResponse  # noqa: E402

from autoglm_test import agent_hooks  # noqa: E402
from autoglm_test.models import AssertResult, RunnerConfig, StepStatus, TestStep  # noqa: E402
from autoglm_test.runner import TestRunner  # noqa: E402

FIX = Path(__file__).parent / "fixtures" / "agent_hooks"
NEAR_MISS = 'do(action="Tap", element=[741, 75])'
ON_ROW = 'do(action="Tap", element=[500, 173])'
FINISH = 'finish(message="done")'


class _FakeFactory:
    def __init__(self):
        self.taps: list[tuple[int, int]] = []

    def get_screenshot(self, device_id=None, *a, **k):
        return SimpleNamespace(base64_data="aGVsbG8=", width=1080, height=2400)

    def get_current_app(self, device_id=None, *a, **k):
        return "Settings"

    def tap(self, x, y, device_id=None, *a, **k):
        self.taps.append((x, y))


class _ScriptedClient:
    def __init__(self, script):
        self.script = list(script)
        self.requests: list[list[dict]] = []

    def request(self, messages):
        self.requests.append(copy.deepcopy(messages))
        action = self.script.pop(0) if self.script else FINISH
        return ModelResponse(thinking="t", action=action, raw_content=action)


class _Checker:
    """非主线程调用 = 早停探测；主线程 = 正式断言。"""

    def __init__(self, probe_passed: bool):
        self.probe_passed = probe_passed
        self.probe_calls = 0
        self._client = object()

    def check(self, b64, assertion):
        if threading.current_thread() is not threading.main_thread():
            self.probe_calls += 1
            return AssertResult(passed=self.probe_passed, assertion=assertion,
                                explanation="probe", confidence=0.95)
        return AssertResult(passed=True, assertion=assertion, explanation="formal", confidence=0.9)


class _Shots:
    def __init__(self, root: Path):
        self.root = root
        self.latest = None

    def set_context(self, *a, **k):
        pass

    def current_save_dir(self):
        return self.root / "shots"

    def capture(self, label, *, update_latest=True, remote_path=None, save_dir=None):
        d = Path(save_dir) if save_dir is not None else self.current_save_dir()
        d.mkdir(parents=True, exist_ok=True)
        p = d / f"{label}.png"
        p.write_bytes(b"png")
        shot = SimpleNamespace(path=str(p), base64_content="aGVsbG8=")
        if update_latest:
            self.latest = shot
        return shot

    def get_latest(self):
        return self.latest


@pytest.fixture
def factory(monkeypatch):
    fake = _FakeFactory()
    monkeypatch.setattr(pa_agent, "get_device_factory", lambda: fake)
    monkeypatch.setattr(pa_handler, "get_device_factory", lambda: fake)
    for name in ("AUTOGLM_AGENT_TAP_GUARD", "AUTOGLM_AGENT_EARLY_STOP"):
        monkeypatch.delenv(name, raising=False)
    return fake


def _make(tmp_path, script, *, checker=None, **cfg):
    agent = PhoneAgent(
        model_config=ModelConfig(base_url="http://127.0.0.1:9/v1", api_key="test"),
        agent_config=AgentConfig(max_steps=10, verbose=False),
    )
    client = _ScriptedClient(script)
    agent.model_client = client
    original_handler = agent.action_handler
    runner = TestRunner(
        config=RunnerConfig(output_dir=str(tmp_path), step_timeout_retries=0, **cfg),
        agent=agent, assertion_checker=checker, screenshot_manager=_Shots(tmp_path),
        screen_record_manager=MagicMock(),
    )
    xml = (FIX / "settings_list.xml").read_text(encoding="utf-8")

    def adb_run(args, timeout, action):
        cmd = args[-1]
        if "uiautomator dump" not in cmd:
            return ""
        head = "Physical size: 1080x2400\n__TG_TO=1\n__TG_SEP__\n" if "wm size" in cmd else ""
        return f"{head}  mInputShown=false\n__TG_SEP__\n{xml}"

    runner._adb_run = adb_run
    return runner, agent, client, original_handler


def _assert_restored(agent, client, handler):
    assert agent.action_handler is handler
    assert agent.model_client is client


def test_blocked_tap_not_sent_and_note_stays_in_history(tmp_path, factory):
    runner, agent, client, handler = _make(tmp_path, [NEAR_MISS, ON_ROW, FINISH],
                                           agent_early_stop=False)
    res = runner._execute_step(TestStep(action="点击排序按钮", screenshot_after=False))
    assert res.status == StepStatus.PASSED
    assert factory.taps == [(540, 415)]
    second_last_text = client.requests[1][-1]["content"][-1]["text"]
    assert "【框架提示】" in second_last_text
    history = client.requests[2][:-1]
    assert any(
        isinstance(m.get("content"), list)
        and any("【框架提示】" in (i.get("text") or "") for i in m["content"])
        for m in history
    )
    assert res.tap_guard_blocked == 1
    _assert_restored(agent, client, handler)


def test_early_stop_ends_run_after_one_round(tmp_path, factory):
    checker = _Checker(probe_passed=True)
    runner, agent, client, handler = _make(tmp_path, [ON_ROW, ON_ROW, FINISH], checker=checker,
                                           agent_tap_guard=False)
    res = runner._execute_step(TestStep(action="点击 Wi-Fi", assertion="进入 Wi-Fi 页面",
                                        screenshot_after=False))
    assert res.early_stopped is True
    assert len(client.requests) == 1
    assert agent.step_count == 1
    assert factory.taps == [(540, 415)]
    _assert_restored(agent, client, handler)


def test_inner_execute_exception_propagates_without_replay(tmp_path, factory):
    runner, agent, client, handler = _make(tmp_path, [ON_ROW], agent_early_stop=False)
    orig = handler.execute
    seen = []

    def exploding(action, w, h):
        seen.append(action.get("_metadata"))
        res = orig(action, w, h)
        if action.get("_metadata") == "do":
            raise RuntimeError("post-tap failure")
        return res

    handler.execute = exploding
    res = runner._execute_step(TestStep(action="点击 Wi-Fi", screenshot_after=False))
    assert res.status == StepStatus.PASSED
    assert factory.taps == [(540, 415)]
    # PhoneAgent 收到原样异常后自己调用 execute(finish(...))，代理透传、不重复拦截
    assert seen == ["do", "finish"]
    assert len(client.requests) == 1
    _assert_restored(agent, client, handler)


def test_after_execute_exception_returns_inner_result(tmp_path, factory, monkeypatch):
    def boom(self, action, res):
        raise RuntimeError("hook bug")

    monkeypatch.setattr(agent_hooks.AgentHookHandle, "after_execute", boom)
    runner, agent, client, handler = _make(tmp_path, [ON_ROW, FINISH])
    runner._execute_step(TestStep(action="点击 Wi-Fi", screenshot_after=False))
    assert factory.taps == [(540, 415)]
    assert len(client.requests) == 2
    _assert_restored(agent, client, handler)
