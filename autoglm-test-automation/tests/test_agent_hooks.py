"""需求 A：Tap Guard 点击前校验 + Early Stop 点完即停（design §3、§8 A1–A32）。

夹具 tests/fixtures/agent_hooks/ 为按 AOSP uiautomator / wm / dumpsys 格式**手写的合成夹具**
（实现时无在线设备）；真机采样后替换或补充。

本文件不受 test_runner.py 的 _no_real_device_io 影响：A18/A28 用真 sleep 小时间量。
"""

from __future__ import annotations

import copy
import logging
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from autoglm_test import agent_hooks
from autoglm_test import assertion as assertion_mod
from autoglm_test import runner as runner_mod
from autoglm_test.agent_hooks import (
    AgentHookHandle,
    AgentHookSession,
    HookConfig,
    evaluate_tap,
    extract_target_literal,
    is_single_action,
    is_system_bar,
    parse_hierarchy,
    parse_ime_state,
    parse_wm_size,
    session_to_metadata,
    trim_case_hook_metadata,
)
from autoglm_test.exceptions import AssertionCheckError, StepTimeoutError
from autoglm_test.models import AssertResult, RunnerConfig, StepResult, StepStatus, TestStep
from autoglm_test.runner import AgentResult, TestRunner

FIX = Path(__file__).parent / "fixtures" / "agent_hooks"
W, H = 1080, 2400


def _fx(name: str) -> str:
    return (FIX / name).read_text(encoding="utf-8")


def _ev(xml_name: str, x: int, y: int, action: str = "点击", **kw):
    cfg = kw.pop("cfg", None) or HookConfig()
    w = kw.pop("w", W)
    h = kw.pop("h", H)
    return evaluate_tap(_fx(xml_name), x, y, w, h, action, cfg, **kw)


@pytest.fixture(autouse=True)
def _reset_module_state(monkeypatch):
    """限流标记与"只告警一次"状态是进程级的，每个测试前清空。"""
    monkeypatch.setattr(assertion_mod, "_last_throttle_at", None)
    runner_mod._HOOK_SESSION_WARNED.clear()
    for name in list(__import__("os").environ):
        if name.startswith("AUTOGLM_AGENT_"):
            monkeypatch.delenv(name, raising=False)
    yield


# ---------------------------------------------------------------------------
# A1 目标文案抽取 / A14 单动作判定（纯函数）
# ---------------------------------------------------------------------------

class TestExtractTargetLiteral:
    @pytest.mark.parametrize("action", [
        '点击"Display"', "点击“Display”", "点击「Display」", "点击『Display』", "点击《Display》",
    ])
    def test_five_quote_styles(self, action):
        assert extract_target_literal(action) == "display"

    def test_normalization_dash_fullwidth_trailing_space(self):
        assert extract_target_literal('点击"Sort By A–Z"') == "sort by a-z"
        assert extract_target_literal("点击＂ＯＫ＂") == "ok"
        assert extract_target_literal('点击"Private DNS "') == "private dns"
        assert extract_target_literal('点击"Private   DNS"') == "private dns"

    def test_length_bounds(self):
        assert extract_target_literal('点击"A"') is None
        assert extract_target_literal('点击"' + "x" * 41 + '"') is None
        assert extract_target_literal('点击"' + "x" * 40 + '"') == "x" * 40

    @pytest.mark.parametrize("action", [
        '点击"Wi-Fi"后点击"Display"',      # 多文案
        '点击"OK"并单击确认',                # 两个点击动词
        '在搜索框输入"Display"',             # 输入类
        '点击"蓝牙"旁边的设置图标',           # 方位词
        '点击"蓝牙"右侧',                    # 方位词
        '点击"蓝牙"开关',                    # 控件类型词
        'Tap "Done" then select',            # then/select 整词命中 → 两个点击动词
        "点击设置",                           # 无引号
    ])
    def test_returns_none(self, action):
        assert extract_target_literal(action) is None

    def test_word_boundaries(self):
        assert extract_target_literal('点击"Center"') == "center"
        assert extract_target_literal('Click "OK" in the prototype dialog') == "ok"


class TestIsSingleAction:
    @pytest.mark.parametrize("action,expected", [
        ("进入 Wi-Fi 页，点击添加网络并保存", False),
        ("点击排序按钮，菜单出现即停止", True),
        ('点击"保存"', True),
        ("打开蓝牙然后返回", False),
        ("Tap the address bar", True),
        ("Enter the center page", True),
        ("点击A；点击B", False),
        ("点击设置再返回", False),
        ("Open settings and then close", False),
    ])
    def test_cases(self, action, expected):
        assert is_single_action(action) is expected

    def test_enter_counted_once(self):
        assert agent_hooks.OP_VERBS.count("Enter the center page") == 1
        assert agent_hooks.OP_VERBS.count("Tap the address bar") == 1


# ---------------------------------------------------------------------------
# A2 解析 / A3 拦截 / A4 放行
# ---------------------------------------------------------------------------

class TestParse:
    def test_prefix_noise_tolerated(self):
        nodes = parse_hierarchy(_fx("settings_list.xml"))
        assert len(nodes) > 10
        assert nodes[0].cls == "android.widget.FrameLayout" and nodes[0].parent is None

    def test_truncated_is_parse_error(self):
        xml = _fx("settings_list.xml")
        v = evaluate_tap(xml[: len(xml) // 2], 540, 700, W, H, "点击")
        assert (v.verdict, v.reason) == ("skipped", "parse_error")

    def test_too_large(self):
        big = "<hierarchy>" + " " * (agent_hooks.MAX_XML_BYTES + 1) + "</hierarchy>"
        assert evaluate_tap(big, 540, 700, W, H, "点击").reason == "too_large"

    def test_empty(self):
        assert evaluate_tap("", 540, 700, W, H, "点击").reason == "dump_empty"
        assert evaluate_tap(None, 540, 700, W, H, "点击").reason == "dump_empty"


class TestNearMissAndAllow:
    def test_a3_toolbar_near_miss_points_to_sort(self):
        v = _ev("settings_list.xml", int(741 / 1000 * W), int(75 / 1000 * H))
        assert (v.verdict, v.reason) == ("blocked", "near_miss")
        assert v.hint == (970, 180)
        assert agent_hooks.to_permille(v.hint, W, H) == [898, 75]
        assert v.label == "Sort by"
        note = agent_hooks.render_note(v, [741, 75], [898, 75])
        assert note.startswith("【框架提示】") and "(741,75)" in note and "「Sort by」" in note

    def test_a4_inside_row_ok(self):
        assert _ev("settings_list.xml", 540, 415).reason == "ok"

    def test_a4_overlay_other_branch_ok(self):
        assert _ev("settings_list.xml", 960, 2080).reason == "ok"

    def test_a4_far_from_controls(self):
        v = _ev("settings_list.xml", 540, 1600)
        assert (v.verdict, v.reason) == ("allowed", "far_from_controls")


# ---------------------------------------------------------------------------
# A5 fail-open 分支
# ---------------------------------------------------------------------------

class TestFailOpen:
    def test_no_node(self):
        assert _ev("dialog.xml", 540, 400).reason == "no_node"

    def test_opaque_webview_and_surfaceview(self):
        assert _ev("webview.xml", 540, 800).reason == "opaque"
        assert _ev("webview.xml", 540, 1800).reason == "opaque"

    def test_opaque_webview_with_overlay_sibling(self):
        assert _ev("webview_overlay.xml", 540, 1200).reason == "opaque"

    def test_compose_leaf_vs_tree(self):
        assert _ev("compose_leaf.xml", 540, 1200).reason == "opaque"
        assert _ev("compose_tree.xml", 540, 480).reason == "ok"
        assert _ev("compose_tree.xml", 540, 800).reason == "near_miss"

    def test_large_node_uses_smallest_containing(self):
        assert _ev("image_viewer.xml", 540, 1200).reason == "large_node"

    def test_low_trust(self):
        assert _ev("low_trust.xml", 540, 1000).reason == "low_trust"

    def test_size_mismatch_fallback_and_dialog_ok(self):
        # wm size 不可用：节点超出截图宽高 3% → size_mismatch
        v = evaluate_tap(_fx("settings_list.xml"), 300, 700, 720, 1600, "点击")
        assert v.reason == "size_mismatch"
        # 对话框窗口比屏幕小，不算 mismatch
        assert _ev("dialog.xml", 850, 1500).reason == "ok"

    def test_blank_intent(self):
        assert _ev("settings_list.xml", 800, 180, "点击空白处关闭菜单").reason == "blank_intent"
        assert _ev("settings_list.xml", 800, 180, "Tap outside to dismiss").reason == "blank_intent"

    def test_system_bar_portrait_and_landscape(self):
        cfg = HookConfig()
        assert is_system_bar(540, 2350, W, H, cfg.sysbar_top, cfg.sysbar_bottom)
        assert is_system_bar(540, 60, W, H, cfg.sysbar_top, cfg.sysbar_bottom)
        assert not is_system_bar(540, 150, W, H, cfg.sysbar_top, cfg.sysbar_bottom)
        assert is_system_bar(2380, 540, 2400, 1080, cfg.sysbar_top, cfg.sysbar_bottom)
        assert _ev("settings_list.xml", 540, 2350).reason == "system_bar"

    def test_sysbar_bottom_env_override(self, monkeypatch):
        monkeypatch.setenv("AUTOGLM_AGENT_TAP_GUARD_SYSBAR_BOTTOM", "0.02")
        cfg = TestRunner._agent_hook_config()
        assert cfg.sysbar_bottom == 0.02
        assert not is_system_bar(540, 2350, W, H, cfg.sysbar_top, cfg.sysbar_bottom)


# ---------------------------------------------------------------------------
# A6 规则 (b) 点错
# ---------------------------------------------------------------------------

_NESTED_XML = """<hierarchy rotation="0">
<node class="android.widget.FrameLayout" bounds="[0,0][1080,2400]">
  <node class="android.widget.ImageButton" content-desc="Back" clickable="true" bounds="[0,120][120,240]"/>
  <node class="android.widget.LinearLayout" clickable="true" bounds="[0,400][1080,800]">
    <node class="android.widget.FrameLayout" clickable="true" resource-id="pkg:id/big" bounds="[0,400][1080,700]">
      <node class="android.widget.TextView" text="Inner" bounds="[48,420][300,480]"/>
    </node>
    <node class="android.widget.FrameLayout" clickable="true" resource-id="pkg:id/small" bounds="[0,400][540,600]"/>
  </node>
  <node class="android.widget.LinearLayout" clickable="true" bounds="[0,900][1080,1050]">
    <node class="android.widget.TextView" text="Target" bounds="[48,940][400,1000]"/>
  </node>
  <node class="android.widget.TextView" text="Plain label" bounds="[48,1200][400,1260]"/>
</node>
</hierarchy>"""


class TestTargetMismatch:
    def test_mismatch_hit_label_is_deepest_interactive(self):
        v = _ev("settings_list.xml", 540, 865, '点击"Private DNS"')
        assert (v.verdict, v.reason) == ("blocked", "target_mismatch")
        assert v.hit_label == "Display"
        assert v.hint == (540, 715)
        note = agent_hooks.render_note(v, [500, 360], agent_hooks.to_permille(v.hint, W, H))
        assert "「Display」" in note and "「private dns」" in note

    def test_in_target_row_and_child_text(self):
        assert _ev("settings_list.xml", 540, 715, '点击"Private DNS"').reason == "in_target"
        assert _ev("settings_list.xml", 200, 715, '点击"Private DNS"').reason == "in_target"

    def test_label_in_chain_row_blank_area(self):
        v = _ev("row_with_child.xml", 800, 500, '点击"Private DNS"')
        assert (v.verdict, v.reason) == ("allowed", "in_target")

    def test_h_is_deepest_then_smallest(self):
        # (100,500) 同时落在 LinearLayout(深1)、big(深2)、small(深2) 内 → H=small（同深面积更小）
        v = evaluate_tap(_NESTED_XML, 100, 500, W, H, '点击"Target"')
        assert (v.verdict, v.reason) == ("blocked", "target_mismatch")
        assert v.hit_label == "small"
        # (800,650) 只落在 LinearLayout 与 big 内 → H=big，标签取子孙文本
        v2 = evaluate_tap(_NESTED_XML, 800, 650, W, H, '点击"Target"')
        assert v2.hit_label == "Inner"

    def test_literal_absent_falls_back_to_rule_a(self):
        v = _ev("settings_list.xml", 800, 180, '点击"Nonexistent"')
        assert v.reason == "near_miss"

    def test_label_on_non_interactive_skips_b(self):
        v = evaluate_tap(_NESTED_XML, 540, 1000, W, H, '点击"Plain label"')
        assert v.reason == "ok"

    def test_split_switch_control_word_disables_b(self):
        assert extract_target_literal('点击"蓝牙"开关') is None
        assert _ev("split_switch.xml", 960, 480, '点击"蓝牙"开关').reason == "ok"

    def test_mismatch_switch_off(self):
        cfg = HookConfig(mismatch=False)
        v = _ev("settings_list.xml", 540, 865, '点击"Private DNS"', cfg=cfg)
        assert v.reason == "ok"


# ---------------------------------------------------------------------------
# A22 输入法 / A23 坐标系（纯函数部分）
# ---------------------------------------------------------------------------

class TestImeAndSize:
    def test_ime_parse(self):
        assert parse_ime_state(_fx("ime_true.txt")) == "visible"
        assert parse_ime_state(_fx("ime_false.txt")) == "hidden"
        assert parse_ime_state(_fx("ime_empty.txt")) == "unknown"
        assert parse_ime_state(_fx("ime_multi_field.txt")) == "hidden"

    def test_ime_visible_unknown_skip_both_rules(self):
        near = (800, 180)
        assert _ev("settings_list.xml", *near, ime="visible").reason == "ime_visible"
        assert _ev("settings_list.xml", *near, ime="unknown").reason == "ime_unknown"
        assert _ev("settings_list.xml", *near, ime="hidden").reason == "near_miss"
        assert _ev("settings_list.xml", 540, 865, '点击"Private DNS"',
                   ime=parse_ime_state(_fx("ime_multi_field.txt"))).reason == "target_mismatch"

    def test_wm_size_parse(self):
        assert parse_wm_size(_fx("wm_size_physical.txt")) == (1080, 2400)
        assert parse_wm_size(_fx("wm_size_override.txt")) == (720, 1600)
        assert parse_wm_size("garbage") is None

    def test_size_mismatch_with_wm_size(self):
        v = _ev("settings_list.xml", 800, 180, wm_size=(720, 1600))
        assert v.reason == "size_mismatch"
        assert _ev("settings_list.xml", 800, 180, wm_size=(1080, 2400)).reason == "near_miss"

    def test_landscape_matches_physical(self):
        land = """<hierarchy><node class="F" bounds="[0,0][2400,1080]">
          <node class="B" clickable="true" bounds="[200,300][400,500]"/>
          <node class="B" clickable="true" bounds="[600,300][800,500]"/>
          <node class="B" clickable="true" bounds="[1000,300][1200,500]"/>
        </node></hierarchy>"""
        v = evaluate_tap(land, 300, 400, 2400, 1080, "点击", wm_size=(1080, 2400))
        assert v.reason == "ok"

    def test_wm_size_unparsable_falls_back(self):
        # wm size 解析失败 → 单向判据：节点未超出 → 正常判定
        assert _ev("settings_list.xml", 800, 180, wm_size=parse_wm_size("")).reason == "near_miss"


# ---------------------------------------------------------------------------
# 测试基础设施：FakePhoneAgent / FakeActionHandler / FakeModelClient / FakeAdb
# ---------------------------------------------------------------------------

def tap(x: int, y: int, name: str = "Tap", **extra) -> dict:
    return {"_metadata": "do", "action": name, "element": [x, y], **extra}


def do(name: str, **kw) -> dict:
    return {"_metadata": "do", "action": name, **kw}


def finish(msg: str = "done") -> dict:
    return {"_metadata": "finish", "message": msg}


NEAR_MISS = tap(741, 75)          # 工具栏空白处，离排序按钮 100px
ON_ROW = tap(500, 173)            # Wi-Fi 行内


@dataclass
class FakeActionResult:
    success: bool
    should_finish: bool
    message: str | None = None
    requires_confirmation: bool = False


class FakeActionHandler:
    """记录 execute 调用与最终下发的点击坐标；可配置自身抛异常 / 工作耗时。"""

    def __init__(self, raise_exc: Exception | None = None, work_sec: float = 0.0):
        self.calls: list[dict] = []
        self.taps: list[tuple[int, int]] = []
        self.raise_exc = raise_exc
        self.work_sec = work_sec

    def execute(self, action, w, h):
        self.calls.append(action)
        if action.get("_metadata") == "finish":
            return FakeActionResult(True, True, action.get("message"))
        if self.raise_exc is not None:
            raise self.raise_exc
        if self.work_sec:
            time.sleep(self.work_sec)
        if action.get("action") in ("Tap", "Double Tap", "Long Press"):
            e = action["element"]
            self.taps.append((int(e[0] / 1000 * w), int(e[1] / 1000 * h)))
        return FakeActionResult(True, False)


class FakeModelClient:
    """按脚本返回动作 dict（可为可调用对象），记录每次请求 messages 的深拷贝。"""

    def __init__(self, script, raise_exc: Exception | None = None):
        self.script = list(script)
        self.requests: list[list[dict]] = []
        self.raise_exc = raise_exc

    def request(self, messages):
        self.requests.append(copy.deepcopy(messages))
        if self.raise_exc is not None:
            raise self.raise_exc
        item = self.script.pop(0) if self.script else finish()
        return item() if callable(item) else item


class FakePhoneAgent:
    """复刻 PhoneAgent.run/_execute_step 语义：_step_count、max_steps、should_finish、
    "Max steps reached"，以及每轮现取 self.action_handler / self.model_client。"""

    def __init__(self, script=(), max_steps: int = 10, handler=None, client=None):
        self.action_handler = handler or FakeActionHandler()
        self.model_client = client or FakeModelClient(script)
        self.agent_config = SimpleNamespace(max_steps=max_steps)
        self._context: list[dict] = []
        self._step_count = 0
        self.seen_handlers: list = []

    def reset(self):
        self._context = []
        self._step_count = 0

    @property
    def step_count(self):
        return self._step_count

    def run(self, task):
        self._context = []
        self._step_count = 0
        r = self._execute_step(task, True)
        if r.finished:
            return r.message or "Task completed"
        while self._step_count < self.agent_config.max_steps:
            r = self._execute_step(None, False)
            if r.finished:
                return r.message or "Task completed"
        return "Max steps reached"

    def _execute_step(self, task, is_first):
        self._step_count += 1
        if is_first:
            self._context.append({"role": "system", "content": "sys"})
        text = f"{task}\n\n{{}}" if is_first else "** Screen Info **\n\n{}"
        self._context.append({"role": "user", "content": [
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,xx"}},
            {"type": "text", "text": text},
        ]})
        try:
            action = self.model_client.request(self._context)
        except Exception as e:  # noqa: BLE001
            return SimpleNamespace(finished=True, message=f"Model error: {e}")
        self._context[-1]["content"] = [
            i for i in self._context[-1]["content"] if i.get("type") == "text"
        ]
        self.seen_handlers.append(self.action_handler)
        try:
            result = self.action_handler.execute(action, W, H)
        except Exception as e:  # noqa: BLE001
            result = self.action_handler.execute(finish(str(e)), W, H)
        self._context.append({"role": "assistant", "content": str(action)})
        finished = action.get("_metadata") == "finish" or result.should_finish
        return SimpleNamespace(finished=finished, message=result.message or action.get("message"))


class FakeAdb:
    """按命令内容分派返回值，同时替换 runner._adb_run 与 runner._adb_capture。

    dump 输出按 runner._tap_guard_dump 的三段格式拼装；可配置异常 / 真 sleep 延迟。
    """

    def __init__(self, xml: str | None = None, wm: str = "Physical size: 1080x2400",
                 ime: str = "  mInputShown=false", timeout_avail: bool = True,
                 dump_exc: Exception | None = None, dump_delay: float = 0.0,
                 dump_out: str | None = None, cmd_stdout: str = "1"):
        self.xml = _fx("settings_list.xml") if xml is None else xml
        self.wm = wm
        self.ime = ime
        self.timeout_avail = timeout_avail
        self.dump_exc = dump_exc
        self.dump_delay = dump_delay
        self.dump_out = dump_out
        self.cmd_stdout = cmd_stdout
        self.calls: list[tuple[list[str], int, str]] = []
        self.captures: list[list[str]] = []

    def install(self, runner: TestRunner) -> "FakeAdb":
        runner._adb_run = self.run
        runner._adb_capture = self.capture
        return self

    @property
    def dump_cmds(self) -> list[str]:
        return [a[-1] for a, _, _ in self.calls if "uiautomator dump" in a[-1]]

    def run(self, args, timeout, action):
        self.calls.append((list(args), timeout, action))
        cmd = args[-1] if args else ""
        if "uiautomator dump" not in cmd:
            return ""
        if self.dump_delay:
            time.sleep(self.dump_delay)
        if self.dump_exc is not None:
            raise self.dump_exc
        if self.dump_out is not None:
            return self.dump_out
        parts = []
        if "wm size" in cmd:
            parts += [f"{self.wm}\n__TG_TO={'1' if self.timeout_avail else '0'}", "__TG_SEP__"]
        parts += [self.ime, "__TG_SEP__", self.xml]
        return "\n".join(parts).strip()

    def capture(self, args, timeout, action):
        from autoglm_test.cmd_assertion import CmdOutput
        self.captures.append(list(args))
        return CmdOutput(exit_code=0, stdout=self.cmd_stdout, stderr="")


class FakeShots:
    """截图管理器替身：capture 真写一个小文件，便于验证删除/保留。"""

    def __init__(self, root: Path, b64: str = "aGVsbG8=", fail: Exception | None = None):
        self.root = Path(root)
        self.b64 = b64
        self.fail = fail
        self.ctx = ("case", "step")
        self.calls: list[dict] = []
        self.latest = None

    def set_context(self, case_id, step_label, module=""):
        self.ctx = (case_id, step_label)

    def current_save_dir(self):
        return self.root / "screenshots" / self.ctx[0] / self.ctx[1]

    def capture(self, label, *, update_latest=True, remote_path=None, save_dir=None):
        self.calls.append({"label": label, "update_latest": update_latest,
                           "remote_path": remote_path, "save_dir": save_dir})
        if self.fail is not None:
            raise self.fail
        d = Path(save_dir) if save_dir is not None else self.current_save_dir()
        d.mkdir(parents=True, exist_ok=True)
        p = d / f"{len(self.calls)}_{label}.png"
        p.write_bytes(b"png")
        shot = SimpleNamespace(path=str(p), base64_content=self.b64, label=label)
        if update_latest:
            self.latest = shot
        return shot

    def get_latest(self):
        return self.latest


def _ar(passed=True, conf=0.9, expl="ok"):
    return AssertResult(passed=passed, assertion="a", explanation=expl, confidence=conf)


class FakeChecker:
    """裁判替身：非主线程调用视为早停探测（runner 在 daemon 线程里探测），主线程为正式断言。"""

    def __init__(self, probe=None, formal=None):
        self.probe = list(probe or [])
        self.formal = formal if formal is not None else _ar(True, 0.9)
        self.probe_calls = 0
        self.formal_calls = 0
        self._client = object()

    def check(self, b64, assertion):
        if threading.current_thread() is threading.main_thread():
            self.formal_calls += 1
            return self.formal
        self.probe_calls += 1
        item = self.probe.pop(0) if self.probe else _ar(False, 0.9)
        if callable(item):
            item = item()
        if isinstance(item, BaseException):
            raise item
        return item


def make_runner(tmp_path, agent, *, checker=None, shots=None, adb=None, **cfg) -> TestRunner:
    config = RunnerConfig(output_dir=str(tmp_path), step_timeout_retries=0, **cfg)
    r = TestRunner(
        config=config, agent=agent, assertion_checker=checker,
        screenshot_manager=shots if shots is not None else FakeShots(tmp_path),
        screen_record_manager=MagicMock(),
    )
    r._fake_adb = (adb or FakeAdb()).install(r)
    return r


def _no_tap_guard(handler) -> bool:
    """run 期间只有常驻的停止标志代理（F2），其下直接是原始 handler，没有 Tap Guard 代理。"""
    return (
        isinstance(handler, agent_hooks._StopGuardActionHandler)
        and isinstance(handler.__dict__["_inner"], FakeActionHandler)
    )


def _all_hook_meta(results) -> list[tuple[str, dict]]:
    out = []
    for res in results:
        md = res.metadata or {}
        for key in ("tap_guard", "early_stop"):
            if key in md:
                out.append((key, md[key]))
    return out


COLLECTED: list[StepResult] = []   # A29：收集 A3–A28 产生的步骤结果做键名口径检查


def run_step(runner: TestRunner, step: TestStep, **kw) -> StepResult:
    res = runner._execute_step(step, **kw)
    COLLECTED.append(res)
    return res


# ---------------------------------------------------------------------------
# A7–A10 代理拦截端到端
# ---------------------------------------------------------------------------

class TestTapGuardEndToEnd:
    def test_a7_block_injects_note(self, tmp_path, capsys):
        agent = FakePhoneAgent([NEAR_MISS, ON_ROW, finish()])
        r = make_runner(tmp_path, agent, agent_early_stop=False)
        res = run_step(r, TestStep(action="点击排序按钮", screenshot_after=False))
        assert res.status == StepStatus.PASSED
        assert agent.action_handler.taps == [(540, 415)]
        second = agent.model_client.requests[1]
        assert "【框架提示】" in second[-1]["content"][-1]["text"]
        third = agent.model_client.requests[2]
        assert any("【框架提示】" in str(m.get("content")) for m in third[:-1])
        assert res.tap_guard_blocked == 1
        ev = res.metadata["tap_guard"]["ev"][0]
        assert (ev["v"], ev["r"], ev["note"]) == ("blocked", "near_miss", True)
        assert ev["rel"] == [741, 75] and ev["hint"] == [898, 75] and ev["lbl"] == "Sort by"
        assert "🛡️ 点击拦截" in capsys.readouterr().out
        assert agent.action_handler is not None and isinstance(agent.action_handler, FakeActionHandler)

    @pytest.mark.parametrize("exc,out,reason", [
        (RuntimeError("adb boom"), None, "dump_failed"),
        (StepTimeoutError("slow"), None, "dump_timeout"),
        (None, "", "dump_empty"),
    ])
    def test_a8_dump_failure_fail_open(self, tmp_path, exc, out, reason):
        agent = FakePhoneAgent([NEAR_MISS, finish()])
        adb = FakeAdb(dump_exc=exc, dump_out=out)
        r = make_runner(tmp_path, agent, adb=adb, agent_early_stop=False)
        res = run_step(r, TestStep(action="点击排序按钮", screenshot_after=False))
        assert agent.action_handler.taps == [(800, 180)]
        assert res.tap_guard_blocked == 0
        assert res.metadata["tap_guard"]["skip_r"] == {reason: 1}


    def test_a9_budget_exhausted(self, tmp_path, capsys):
        agent = FakePhoneAgent([NEAR_MISS, NEAR_MISS, NEAR_MISS, finish()])
        r = make_runner(tmp_path, agent, agent_early_stop=False)
        res = run_step(r, TestStep(action="点击排序按钮", screenshot_after=False))
        assert agent.action_handler.taps == [(800, 180)]
        tg = res.metadata["tap_guard"]
        assert (tg["blk"], tg["exh"], tg["n"]) == (2, 1, 3)
        assert res.tap_guard_blocked == 2
        assert [e["v"] for e in tg["ev"]] == ["blocked", "blocked"]
        assert res.agent_steps == len(agent.model_client.requests) == 4
        assert "点击放行[预算耗尽]" in capsys.readouterr().out
        # ev 只留 2 条：blocked 优先；budget_exhausted 仍计入 exh
        session_events = [e["v"] for e in tg["ev"]]
        assert "budget_exhausted" not in session_events

    def test_a9_budget_event_listed_when_room(self, tmp_path, monkeypatch):
        monkeypatch.setenv("AUTOGLM_AGENT_TAP_GUARD_MAX_BLOCKS", "1")
        agent = FakePhoneAgent([NEAR_MISS, NEAR_MISS, finish()])
        r = make_runner(tmp_path, agent, agent_early_stop=False)
        res = run_step(r, TestStep(action="点击排序按钮", screenshot_after=False))
        assert [e["v"] for e in res.metadata["tap_guard"]["ev"]] == ["blocked", "budget_exhausted"]

    def test_a10_non_tap_actions_never_dump(self, tmp_path):
        script = [
            do("Swipe", start=[500, 800], end=[500, 200]), do("Type", text="abc"),
            do("Back"), do("Home"), do("Launch", app="设置"), do("Wait", duration="1 seconds"),
            tap(500, 500, "Long Press"), tap(741, 75, message="敏感"), finish(),
        ]
        agent = FakePhoneAgent(script)
        r = make_runner(tmp_path, agent, agent_early_stop=False)
        res = run_step(r, TestStep(action="随便操作", screenshot_after=False))
        assert r._fake_adb.dump_cmds == []
        assert res.tap_guard_blocked == 0
        assert not (res.metadata or {}).get("tap_guard")


# ---------------------------------------------------------------------------
# A11–A14 早停
# ---------------------------------------------------------------------------

VIS_STEP = dict(action="点击排序按钮", assertion="排序菜单可见")


class TestEarlyStop:
    def test_a11_trigger_and_formal_assertion_decides(self, tmp_path, capsys):
        agent = FakePhoneAgent([ON_ROW, ON_ROW, ON_ROW, finish()])
        checker = FakeChecker(probe=[_ar(True, 0.9, "菜单已展开")], formal=_ar(False, 0.95))
        r = make_runner(tmp_path, agent, checker=checker, agent_tap_guard=False)
        res = run_step(r, TestStep(**VIS_STEP))
        assert len(agent.model_client.requests) == 1
        assert res.early_stopped is True
        assert checker.formal_calls == 1
        assert res.status == StepStatus.FAILED
        es = res.metadata["early_stop"]
        assert (es["hit"], es["at"], es["conf"], es["probes"]) == (True, 1, 0.9, 1)
        assert es["expl"] == "菜单已展开"
        assert "⏹️ 点完即停" in capsys.readouterr().out

    @pytest.mark.parametrize("probe", [
        _ar(False, 0.9), _ar(True, 0.0), _ar(True, 0.7), _ar(True, float("nan")),
        AssertionCheckError("解析失败"),
    ])
    def test_a12_no_trigger(self, tmp_path, probe):
        agent = FakePhoneAgent([ON_ROW, ON_ROW, finish()])
        checker = FakeChecker(probe=[probe, probe])
        r = make_runner(tmp_path, agent, checker=checker, agent_tap_guard=False)
        res = run_step(r, TestStep(**VIS_STEP))
        assert len(agent.model_client.requests) == 3
        assert res.early_stopped is False

    @pytest.mark.parametrize("shots_kw", [{"fail": RuntimeError("screencap")}, {"b64": ""}])
    def test_a12_screenshot_problems(self, tmp_path, shots_kw):
        agent = FakePhoneAgent([ON_ROW, finish()])
        shots = FakeShots(tmp_path, **shots_kw)
        checker = FakeChecker(probe=[_ar(True, 0.99)])
        r = make_runner(tmp_path, agent, checker=checker, shots=shots, agent_tap_guard=False)
        res = run_step(r, TestStep(**VIS_STEP, screenshot_after=False))
        assert res.early_stopped is False
        assert checker.probe_calls == 0
        assert len(agent.model_client.requests) == 2

    def test_a13_cmd_probe_reads_once(self, tmp_path, monkeypatch):
        agent = FakePhoneAgent([ON_ROW, ON_ROW, finish()])
        r = make_runner(tmp_path, agent, agent_tap_guard=False)
        seen = []
        orig = r._run_cmd_assertion

        def spy(step, *, within_override=None):
            seen.append(within_override)
            return orig(step, within_override=within_override)

        r._run_cmd_assertion = spy
        sleeps = []
        monkeypatch.setattr(runner_mod.time, "sleep", lambda s: sleeps.append(s))
        res = run_step(r, TestStep(action="点击开关",
                                   assertion="@adb:shell settings get global x => eq 1",
                                   screenshot_after=False))
        assert res.early_stopped is True
        assert seen[0] == 0.0
        assert sleeps == []
        assert len(agent.model_client.requests) == 1


    @pytest.mark.parametrize("step_kw", [
        dict(action="点击排序按钮", assertion="@luma:region=0,0,1,1 brighter"),
        dict(action="点击排序按钮"),
    ])
    def test_a14_luma_and_no_assertion_never_probe(self, tmp_path, step_kw):
        agent = FakePhoneAgent([ON_ROW, finish()])
        checker = FakeChecker(probe=[_ar(True, 0.99)])
        r = make_runner(tmp_path, agent, checker=checker, agent_tap_guard=False)
        r._run_luma_assertion = lambda step: _ar(True, 1.0)
        res = run_step(r, TestStep(**step_kw, screenshot_after=False))
        assert checker.probe_calls == 0
        assert "early_stop" not in (res.metadata or {})

    def test_a14_only_swipe_no_probe(self, tmp_path):
        agent = FakePhoneAgent([do("Swipe", start=[500, 800], end=[500, 200]), finish()])
        checker = FakeChecker(probe=[_ar(True, 0.99)])
        r = make_runner(tmp_path, agent, checker=checker, agent_tap_guard=False)
        run_step(r, TestStep(action="向上滑动", assertion="列表滚动", screenshot_after=False))
        assert checker.probe_calls == 0

    def test_a14_max_probes_cap(self, tmp_path):
        agent = FakePhoneAgent([ON_ROW] * 4 + [finish()])
        checker = FakeChecker(probe=[_ar(False, 0.9)] * 5)
        r = make_runner(tmp_path, agent, checker=checker, agent_tap_guard=False)
        run_step(r, TestStep(**VIS_STEP, screenshot_after=False))
        assert checker.probe_calls == 2

    def test_a14_low_budget_skip(self, tmp_path):
        agent = FakePhoneAgent([ON_ROW, finish()])
        checker = FakeChecker(probe=[_ar(True, 0.99)])
        r = make_runner(tmp_path, agent, checker=checker, agent_tap_guard=False)
        res = run_step(r, TestStep(**VIS_STEP, timeout=10, screenshot_after=False))
        assert checker.probe_calls == 0
        assert res.metadata["early_stop"]["skip_r"] == {"low_budget": 1}

    def test_a14_min_confidence_floor(self, monkeypatch):
        monkeypatch.setenv("AUTOGLM_AGENT_EARLY_STOP_MIN_CONFIDENCE", "0.5")
        assert TestRunner._agent_hook_config().min_conf == 0.6

    def test_a14_judge_is_agent_model(self, tmp_path):
        agent = FakePhoneAgent([ON_ROW, finish()])
        checker = FakeChecker(probe=[_ar(True, 0.99)])
        checker._client = agent.model_client
        r = make_runner(tmp_path, agent, checker=checker, agent_tap_guard=False)
        res = run_step(r, TestStep(**VIS_STEP, screenshot_after=False))
        assert checker.probe_calls == 0
        assert res.metadata["early_stop"]["off_r"] == "judge_is_agent_model"

    def test_a14_multi_action(self, tmp_path):
        agent = FakePhoneAgent([ON_ROW, ON_ROW, finish()])
        checker = FakeChecker(probe=[_ar(True, 0.99)])
        r = make_runner(tmp_path, agent, checker=checker, agent_tap_guard=False)
        res = run_step(r, TestStep(action="进入 Wi-Fi 页，点击添加网络并保存",
                                   assertion="显示 Wi-Fi 页面", screenshot_after=False))
        assert checker.probe_calls == 0
        es = res.metadata["early_stop"]
        assert (es["on"], es["off_r"], es["hit"]) == (False, "multi_action", False)


# ---------------------------------------------------------------------------
# A15–A17 适用范围 / 开关 / 兼容
# ---------------------------------------------------------------------------

class SpyAgent(FakePhoneAgent):
    """记录 run() 期间 action_handler / model_client 是否为代理。"""

    def run(self, task):
        self.during = (self.action_handler, self.model_client)
        return super().run(task)


class TestScope:
    def test_a15_adb_and_replay_not_hooked(self, tmp_path):
        agent = SpyAgent([ON_ROW, finish()])
        r = make_runner(tmp_path, agent)
        r._run_adb_shortcut = lambda action, timeout: 0
        run_step(r, TestStep(action="@adb:home", screenshot_after=False))
        r._run_replay_tap = lambda *a, **k: None
        run_step(r, TestStep(action="点击排序", replay_ratio=[0.5, 0.5], screenshot_after=False))
        r._run_agent_single_step = lambda action, timeout: AgentResult(steps=1)
        run_step(r, TestStep(action="点击排序", screenshot_after=False), exec_mode="replay")
        assert not hasattr(agent, "during")
        assert r._fake_adb.dump_cmds == []

    def test_a15_vision_fallback_is_hooked(self, tmp_path):
        agent = SpyAgent([ON_ROW, finish()])
        checker = FakeChecker(formal=_ar(False, 0.9))
        r = make_runner(tmp_path, agent, checker=checker, agent_early_stop=False)
        r._run_replay_tap = lambda *a, **k: None
        r._recheck_before_vision_fallback = lambda step: (None, [], {})
        r._recheck_after_dismissing_modal = lambda step: (None, [])
        run_step(r, TestStep(action="点击排序", assertion="菜单可见", replay_ratio=[0.5, 0.5],
                             screenshot_after=False))
        assert isinstance(agent.during[0], agent_hooks._GuardedActionHandler)
        assert isinstance(agent.during[1], agent_hooks._NoteInjectingModelClient)
        assert isinstance(agent.action_handler, FakeActionHandler)

    def test_a16_config_switches_and_env_override(self, tmp_path, monkeypatch):
        agent = SpyAgent([ON_ROW, finish()])
        r = make_runner(tmp_path, agent, agent_tap_guard=False, agent_early_stop=False)
        run_step(r, TestStep(action="点击排序", screenshot_after=False))
        assert _no_tap_guard(agent.during[0])

        monkeypatch.setenv("AUTOGLM_AGENT_TAP_GUARD", "1")
        agent2 = SpyAgent([ON_ROW, finish()])
        r2 = make_runner(tmp_path, agent2, agent_tap_guard=False, agent_early_stop=False)
        run_step(r2, TestStep(action="点击排序", screenshot_after=False))
        assert isinstance(agent2.during[0], agent_hooks._GuardedActionHandler)

        monkeypatch.setenv("AUTOGLM_AGENT_TAP_GUARD", "0")
        monkeypatch.setenv("AUTOGLM_AGENT_EARLY_STOP", "0")
        agent3 = SpyAgent([ON_ROW, finish()])
        r3 = make_runner(tmp_path, agent3)
        run_step(r3, TestStep(action="点击排序", screenshot_after=False))
        assert _no_tap_guard(agent3.during[0])


class TestCompat:
    def test_a17_auto_mock_agent_not_hooked_info_once(self, tmp_path, monkeypatch, caplog):
        monkeypatch.setattr(agent_hooks, "_unhookable_logged", False)
        agent = MagicMock()
        agent.run.return_value = AgentResult(steps=2)
        r = make_runner(tmp_path, agent)
        caplog.set_level(logging.INFO, logger="autoglm_test.agent_hooks")
        res1 = run_step(r, TestStep(action="点击排序", screenshot_after=False))
        res2 = run_step(r, TestStep(action="点击排序", screenshot_after=False))
        assert res1.status == res2.status == StepStatus.PASSED
        assert res1.agent_steps == 2 and res1.metadata is None
        infos = [rec for rec in caplog.records if "不支持实例属性挂接" in rec.getMessage()]
        assert len(infos) == 1
        assert r._fake_adb.dump_cmds == []

    def test_a17_explicit_mock_attrs_hooked_but_inert(self, tmp_path):
        agent = MagicMock()
        handler, client = MagicMock(), MagicMock()
        agent.action_handler = handler
        agent.model_client = client
        during = {}

        def _run(task):
            during["h"] = agent.action_handler
            return AgentResult(steps=1)

        agent.run.side_effect = _run
        checker = FakeChecker(probe=[_ar(True, 0.99)])
        r = make_runner(tmp_path, agent, checker=checker)
        res = run_step(r, TestStep(**VIS_STEP, screenshot_after=False))
        assert isinstance(during["h"], agent_hooks._GuardedActionHandler)
        assert r._fake_adb.dump_cmds == [] and checker.probe_calls == 0
        assert res.metadata is None
        assert agent.action_handler is handler and agent.model_client is client

    def test_a17_shot_manager_without_current_save_dir(self, tmp_path):
        class _Shots:
            def __init__(self):
                self.latest = SimpleNamespace(path=str(tmp_path / "a.png"), base64_content="eA==")

            def set_context(self, *a, **k):
                pass

            def capture(self, label):
                return self.latest

            def get_latest(self):
                return self.latest

        agent = FakePhoneAgent([ON_ROW, finish()])
        checker = FakeChecker(probe=[_ar(True, 0.99)])
        r = make_runner(tmp_path, agent, checker=checker, shots=_Shots())
        res = run_step(r, TestStep(**VIS_STEP))
        assert res.status == StepStatus.PASSED and res.error_message is None
        assert checker.probe_calls == 0
        assert "early_stop" not in (res.metadata or {})

    def test_a17_session_creation_failure_fail_open(self, tmp_path, caplog):
        agent = SpyAgent([ON_ROW, finish()])
        r = make_runner(tmp_path, agent)
        seen = {}
        orig = r._run_agent_with_timeout

        def spy(action, timeout):
            seen["session"] = r._agent_hook_session
            return orig(action, timeout)

        r._run_agent_with_timeout = spy

        def boom(*a, **k):
            raise ValueError("bad session")

        r._create_agent_hook_session = boom
        caplog.set_level(logging.WARNING)
        res = run_step(r, TestStep(action="点击排序", screenshot_after=False))
        assert seen["session"] is None
        assert res.status == StepStatus.PASSED
        assert _no_tap_guard(agent.during[0])
        warns = [x for x in caplog.records if "会话创建失败" in x.getMessage()]
        assert len(warns) == 1


# ---------------------------------------------------------------------------
# A18 超时隔离 / A20 探测限时 / A21 dump 预算门
# ---------------------------------------------------------------------------

class TestTimeoutIsolation:
    def test_a18_zombie_thread_passthrough(self, tmp_path, monkeypatch):
        gate = threading.Event()
        after_release = threading.Event()

        def blocked_then_tap():
            gate.wait(5)
            return NEAR_MISS

        def done_marker():
            after_release.set()
            return finish()

        agent = FakePhoneAgent([ON_ROW, blocked_then_tap, done_marker])
        shots = FakeShots(tmp_path)
        checker = FakeChecker(probe=[_ar(False, 0.9)] * 5)
        r = make_runner(tmp_path, agent, checker=checker, shots=shots)
        monkeypatch.setattr(agent_hooks, "HOOK_SLACK_SEC", 0.0)
        monkeypatch.setenv("AUTOGLM_AGENT_EARLY_STOP_PROBE_TIMEOUT", "1")
        order = []
        handles = []
        orig_cls = agent_hooks.AgentHookHandle

        class _Spy(orig_cls):
            def __init__(self, *a, **k):
                super().__init__(*a, **k)
                handles.append(self)

        monkeypatch.setattr(agent_hooks, "AgentHookHandle", _Spy)
        orig_diag = r._record_timeout_diagnostics

        def diag(thread, timeout, **kw):
            order.append(("diag", handles[-1].closed))
            return orig_diag(thread, timeout, **kw)

        # 停止等待压到 1s：僵尸线程卡在 gate 上，等待窗口内不会退出
        monkeypatch.setenv("AUTOGLM_AGENT_STOP_WAIT", "1")
        r._record_timeout_diagnostics = diag
        res = run_step(r, TestStep(action="点击排序按钮", assertion="菜单可见", timeout=2))
        assert res.status == StepStatus.ERROR and res.error_message == "步骤执行超时"
        assert order == [("diag", True)]
        assert res.diagnostic["cancel_requested"] is True
        assert res.diagnostic["thread_alive_after_cleanup"] is True
        dumps_before = len(r._fake_adb.dump_cmds)
        probes_before = checker.probe_calls
        latest_before = shots.get_latest()
        gate.set()
        time.sleep(0.5)
        assert not after_release.is_set()                # 停止标志生效：僵尸线程不再进入下一轮
        assert len(r._fake_adb.dump_cmds) == dumps_before
        assert checker.probe_calls == probes_before
        assert shots.get_latest() is latest_before
        assert (800, 180) not in agent.action_handler.taps   # 模型已返回也不再下发动作
        nxt = run_step(r, TestStep(action="点击", screenshot_after=False))
        assert nxt.tap_guard_blocked == 0 and "tap_guard" not in (nxt.metadata or {})
        # 旧线程已退出 → 本次 run 结束后代理全部换回原对象
        assert isinstance(agent.action_handler, FakeActionHandler)


    def test_a20_probe_timeout(self, tmp_path, monkeypatch):
        monkeypatch.setenv("AUTOGLM_AGENT_EARLY_STOP_PROBE_TIMEOUT", "1")
        monkeypatch.setattr(agent_hooks, "HOOK_SLACK_SEC", 0.0)
        gate = threading.Event()

        def slow_probe():
            gate.wait(5)
            return _ar(True, 0.99)

        agent = FakePhoneAgent([ON_ROW, ON_ROW, finish()])
        checker = FakeChecker(probe=[slow_probe, _ar(True, 0.99)], formal=_ar(True, 0.9))
        r = make_runner(tmp_path, agent, checker=checker, agent_tap_guard=False)
        res = run_step(r, TestStep(**VIS_STEP, timeout=20))
        assert res.status == StepStatus.PASSED
        assert res.early_stopped is False
        es = res.metadata["early_stop"]
        assert es["off_r"] == "probe_timeout" and es["probes"] == 1
        assert checker.probe_calls == 1
        assert len(agent.model_client.requests) == 3
        gate.set()
        time.sleep(0.2)
        assert res.early_stopped is False

    def test_a21_low_budget_gate(self, tmp_path):
        agent = FakePhoneAgent([NEAR_MISS, finish()])
        r = make_runner(tmp_path, agent, agent_early_stop=False)
        res = run_step(r, TestStep(action="点击排序按钮", timeout=7, screenshot_after=False))
        assert r._fake_adb.dump_cmds == []
        assert agent.action_handler.taps == [(800, 180)]
        assert res.metadata["tap_guard"]["skip_r"] == {"low_budget": 1}

    def test_a21_order_system_bar_before_low_budget(self, tmp_path):
        agent = FakePhoneAgent([tap(500, 980), finish()])
        r = make_runner(tmp_path, agent, agent_early_stop=False)
        res = run_step(r, TestStep(action="点击底部", timeout=7, screenshot_after=False))
        assert res.metadata["tap_guard"]["skip_r"] == {"system_bar": 1}

    def test_a21_order_grace_before_low_budget(self, tmp_path, monkeypatch):
        monkeypatch.setenv("AUTOGLM_AGENT_HOOK_GRACE_CAP", "1")
        agent = FakePhoneAgent([NEAR_MISS, finish()])
        r = make_runner(tmp_path, agent, agent_early_stop=False)
        res = run_step(r, TestStep(action="点击排序按钮", timeout=7, screenshot_after=False))
        assert res.metadata["tap_guard"]["skip_r"] == {"grace_exhausted": 1}


# ---------------------------------------------------------------------------
# A28 宽限补偿（真 sleep，小时间量）
# ---------------------------------------------------------------------------

def _spy_handles(monkeypatch) -> list:
    handles: list = []
    orig_cls = agent_hooks.AgentHookHandle

    class _Spy(orig_cls):
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            handles.append(self)

    monkeypatch.setattr(agent_hooks, "AgentHookHandle", _Spy)
    return handles


class TestGraceCompensation:
    def test_a28_hook_time_is_compensated(self, tmp_path, monkeypatch):
        monkeypatch.setattr(agent_hooks, "HOOK_SLACK_SEC", 0.2)
        monkeypatch.setenv("AUTOGLM_AGENT_TAP_GUARD_DUMP_TIMEOUT", "1")
        handles = _spy_handles(monkeypatch)
        agent = FakePhoneAgent([ON_ROW, finish()], handler=FakeActionHandler(work_sec=1.6))
        r = make_runner(tmp_path, agent, adb=FakeAdb(dump_delay=0.8), agent_early_stop=False)
        res = run_step(r, TestStep(action="点击 Wi-Fi", timeout=2, screenshot_after=False))
        assert res.status == StepStatus.PASSED, res.error_message
        assert 0.8 <= handles[0].hook_spent <= 1.0

    def test_a28_agent_own_time_not_compensated(self, tmp_path):
        agent = FakePhoneAgent([ON_ROW, finish()], handler=FakeActionHandler(work_sec=2.4))
        r = make_runner(tmp_path, agent, agent_tap_guard=False, agent_early_stop=False)
        res = run_step(r, TestStep(action="点击 Wi-Fi", timeout=2, screenshot_after=False))
        assert res.status == StepStatus.ERROR and res.error_message == "步骤执行超时"

    def test_a28_remaining_just_below_gate(self, tmp_path, monkeypatch):
        monkeypatch.setattr(agent_hooks, "HOOK_SLACK_SEC", 0.2)
        monkeypatch.setenv("AUTOGLM_AGENT_TAP_GUARD_DUMP_TIMEOUT", "1")
        agent = FakePhoneAgent([ON_ROW, finish()])
        r = make_runner(tmp_path, agent, agent_early_stop=False)
        res = run_step(r, TestStep(action="点击 Wi-Fi", timeout=1, screenshot_after=False))
        assert r._fake_adb.dump_cmds == []
        assert res.metadata["tap_guard"]["skip_r"] == {"low_budget": 1}

    def test_a28_grace_cap_blocks_dump_and_probe(self, tmp_path, monkeypatch):
        monkeypatch.setenv("AUTOGLM_AGENT_HOOK_GRACE_CAP", "1")
        agent = FakePhoneAgent([ON_ROW, finish()])
        checker = FakeChecker(probe=[_ar(True, 0.99)])
        r = make_runner(tmp_path, agent, checker=checker)
        res = run_step(r, TestStep(**VIS_STEP, screenshot_after=False))
        assert r._fake_adb.dump_cmds == [] and checker.probe_calls == 0
        assert res.metadata["tap_guard"]["skip_r"] == {"grace_exhausted": 1}
        assert res.metadata["early_stop"]["off_r"] == "grace_exhausted"

    def test_a28_effective_deadline_uses_hook_spent(self):
        clock = [100.0]
        session = AgentHookSession(action="x", cfg=HookConfig())
        h = AgentHookHandle(SimpleNamespace(action_handler=None, model_client=None), session, 10,
                            clock=lambda: clock[0])
        assert h.effective_deadline() == 110.0
        h.add_spent(2.5)
        assert h.effective_deadline() == 112.5
        clock[0] = 105.0
        assert h.remaining() == 7.5
        assert h.admit(27.5) and not h.admit(27.6)


# ---------------------------------------------------------------------------
# A24 dump 命令形态 / A23 wm size 只下发一次 / A25 探测截图隔离
# ---------------------------------------------------------------------------

class TestDumpCommandAndShots:
    @pytest.mark.parametrize("avail", [True, False])
    def test_a24_command_shape(self, tmp_path, avail):
        agent = FakePhoneAgent([ON_ROW, ON_ROW, ON_ROW, finish()])
        r = make_runner(tmp_path, agent, adb=FakeAdb(timeout_avail=avail), agent_early_stop=False)
        run_step(r, TestStep(action="点击 Wi-Fi", screenshot_after=False))
        cmds = r._fake_adb.dump_cmds
        assert len(cmds) == 3
        import re as _re
        seqs = [_re.search(r"_tapguard_(\d+)\.xml", c).group(1) for c in cmds]
        assert len(set(seqs)) == 3 and all(s.isdigit() for s in seqs)
        first, second = cmds[0], cmds[1]
        assert "rm -f /sdcard/_tapguard_*.xml /sdcard/_es_*.png" in first
        assert "command -v timeout" in first and "wm size" in first
        assert f"rm -f /sdcard/_tapguard_{seqs[0]}.xml; $T uiautomator dump" in first
        assert f"&& cat /sdcard/_tapguard_{seqs[0]}.xml; rm -f /sdcard/_tapguard_{seqs[0]}.xml" in first
        assert "wm size" not in second and "_tapguard_*" not in second
        if avail:
            assert f"timeout 5 uiautomator dump /sdcard/_tapguard_{seqs[1]}.xml" in second
        else:
            assert "timeout 5" not in second and f"; uiautomator dump /sdcard/_tapguard_{seqs[1]}.xml" in second
        assert all(timeout == 5 and action == "tap_guard" for _, timeout, action in r._fake_adb.calls)

    def test_default_dump_timeout_covers_real_device(self, monkeypatch):
        """真机实测 X6878/volcano 整段快照 3.3–4.0s：默认封顶须 ≥5s，环境变量仍可覆盖。"""
        from autoglm_test import agent_hooks as ah
        monkeypatch.delenv("AUTOGLM_AGENT_TAP_GUARD_DUMP_TIMEOUT", raising=False)
        assert ah.DEFAULT_DUMP_TIMEOUT == 5 and ah.HookConfig().dump_timeout == 5
        assert TestRunner._agent_hook_config().dump_timeout == 5
        monkeypatch.setenv("AUTOGLM_AGENT_TAP_GUARD_DUMP_TIMEOUT", "8")
        assert TestRunner._agent_hook_config().dump_timeout == 8

    def test_real_device_snapshot_format(self, tmp_path):
        """真机采样（X6878/volcano）：input_method 首个命中行与 wm size 的真实形态能被解析。"""
        from autoglm_test import agent_hooks as ah
        assert ah.parse_ime_state("      mInputShown=false") == "hidden"
        assert ah.parse_ime_state("      mInputShown=true") == "visible"
        assert ah.parse_ime_state("  mIsInputViewShown=true mStatusIcon=0") == "visible"
        assert ah.parse_wm_size("Physical size: 1208x2644") == (1208, 2644)

    def test_a23_wm_size_mismatch_runtime(self, tmp_path):
        agent = FakePhoneAgent([NEAR_MISS, NEAR_MISS, finish()])
        adb = FakeAdb(wm="Physical size: 720x1600")
        r = make_runner(tmp_path, agent, adb=adb, agent_early_stop=False)
        res = run_step(r, TestStep(action="点击排序按钮", screenshot_after=False))
        assert res.metadata["tap_guard"]["skip_r"] == {"size_mismatch": 2}
        assert sum("wm size" in c for c in adb.dump_cmds) == 1

    def test_a25_probe_shot_isolation(self, tmp_path):
        agent = FakePhoneAgent([ON_ROW, ON_ROW, finish()])
        shots = FakeShots(tmp_path)
        checker = FakeChecker(probe=[_ar(False, 0.9), _ar(True, 0.95)])
        r = make_runner(tmp_path, agent, checker=checker, shots=shots, agent_tap_guard=False)
        shots.set_context("case_a", "step_1")
        snap = shots.current_save_dir()
        orig_check = checker.check

        def check_and_switch(b64, assertion):
            shots.set_context("case_b", "step_9")   # 中途切换上下文，快照不应跟着变
            return orig_check(b64, assertion)

        checker.check = check_and_switch
        res = run_step(r, TestStep(**VIS_STEP))
        probe_calls = [c for c in shots.calls if c["label"].startswith("early_stop_")]
        assert len(probe_calls) == 2
        for c in probe_calls:
            assert c["update_latest"] is False
            assert __import__("re").fullmatch(r"/sdcard/_es_\d+\.png", c["remote_path"])
            assert Path(c["save_dir"]) == snap
        kept = sorted(p.name for p in snap.glob("*early_stop*"))
        assert kept == ["2_early_stop_2.png"]
        shot_rel = res.metadata["early_stop"]["shot"]
        assert shot_rel.endswith("early_stop_2.png") and "\\" not in shot_rel
        assert not any("early_stop" in s for s in res.screenshots)
        assert not shots.get_latest().label.startswith("early_stop")


# ---------------------------------------------------------------------------
# A26 限流熔断
# ---------------------------------------------------------------------------

class _FakeCompletions:
    def __init__(self, errors):
        self.errors = list(errors)
        self.calls = 0

    def create(self, **kw):
        self.calls += 1
        if self.errors:
            raise self.errors.pop(0)
        msg = SimpleNamespace(content='{"passed": true, "confidence": 0.9, "explanation": "x"}')
        return SimpleNamespace(choices=[SimpleNamespace(message=msg, finish_reason="stop")])


def _judge_client(errors, max_retries):
    client = assertion_mod.VisionJudgeClient.__new__(assertion_mod.VisionJudgeClient)
    client.model = "glm-4.6v-flashx"
    client.max_tokens = 100
    client.temperature = 0.0
    client.max_retries = max_retries
    client.backoff = 0.01
    client._client = SimpleNamespace(chat=SimpleNamespace(completions=_FakeCompletions(errors)))
    return client


class TestThrottle:
    def test_a26_rate_limit_text(self):
        assert assertion_mod.is_rate_limit_text("Error code: 429 - too busy")
        assert assertion_mod.is_rate_limit_text("该模型当前访问量过大")
        assert not assertion_mod.is_rate_limit_text("Error code: 503 Service Unavailable")
        assert not assertion_mod.is_rate_limit_text("Request timed out")

    def test_a26_request_records_429_not_503(self, monkeypatch):
        monkeypatch.setattr(assertion_mod.time, "sleep", lambda s: None)
        calls = []
        monkeypatch.setattr(assertion_mod, "note_judge_throttled", lambda: calls.append(1))
        _judge_client([RuntimeError("Error code: 429 rate limit")], 3).request([])
        assert calls == [1]
        calls.clear()
        _judge_client([RuntimeError("Error code: 503")], 3).request([])
        assert calls == []

    def test_a26_zero_retries_single_429(self, monkeypatch):
        calls = []
        monkeypatch.setattr(assertion_mod, "note_judge_throttled", lambda: calls.append(1))
        with pytest.raises(RuntimeError):
            _judge_client([RuntimeError("429")], 0).request([])
        assert calls == [1]

    def test_a26_last_attempt_429_recorded(self, monkeypatch):
        monkeypatch.setattr(assertion_mod.time, "sleep", lambda s: None)
        calls = []
        monkeypatch.setattr(assertion_mod, "note_judge_throttled", lambda: calls.append(1))
        with pytest.raises(RuntimeError):
            _judge_client([RuntimeError("429")] * 4, 3).request([])
        assert len(calls) == 4

    def test_a26_runtime_circuit_breaker(self, tmp_path):
        checker = FakeChecker(probe=[AssertionCheckError("模型 API 调用失败: Error code: 429 …")])
        agent = FakePhoneAgent([ON_ROW, finish()])
        r = make_runner(tmp_path, agent, checker=checker, agent_tap_guard=False)
        run_step(r, TestStep(**VIS_STEP, screenshot_after=False))
        assert checker.probe_calls == 1
        assert assertion_mod.judge_throttled_within(60)
        agent2 = FakePhoneAgent([ON_ROW, finish()])
        r2 = make_runner(tmp_path, agent2, checker=checker, agent_tap_guard=False)
        res = run_step(r2, TestStep(**VIS_STEP, screenshot_after=False))
        assert checker.probe_calls == 1
        assert res.metadata["early_stop"]["off_r"] == "judge_rate_limited"
        # 命令断言探测不受影响
        agent3 = FakePhoneAgent([ON_ROW, finish()])
        r3 = make_runner(tmp_path, agent3, agent_tap_guard=False)
        res3 = run_step(r3, TestStep(action="点击开关",
                                     assertion="@adb:shell settings get global x => eq 1",
                                     screenshot_after=False))
        assert res3.early_stopped is True
        # 61s 后恢复（直接把标记拨回 61s 前，等价于假时钟）
        assertion_mod._last_throttle_at = time.monotonic() - 61
        agent4 = FakePhoneAgent([ON_ROW, finish()])
        checker4 = FakeChecker(probe=[_ar(True, 0.95)])
        r4 = make_runner(tmp_path, agent4, checker=checker4, agent_tap_guard=False)
        assert run_step(r4, TestStep(**VIS_STEP, screenshot_after=False)).early_stopped is True


# ---------------------------------------------------------------------------
# A19 报告
# ---------------------------------------------------------------------------

class TestReport:
    def test_a19_defaults_and_merge_and_html(self, tmp_path):
        from autoglm_test.reporter import TestReporter as ReportGenerator
        plain = StepResult(step=TestStep(action="x"), status=StepStatus.PASSED, duration=0.1, agent_steps=0)
        d = ReportGenerator._step_result_to_dict(plain)
        assert d["tap_guard_blocked"] == 0 and d["early_stopped"] is False

        agent = FakePhoneAgent([ON_ROW, finish()])
        checker = FakeChecker(formal=_ar(False, 0.9))
        r = make_runner(tmp_path, agent, checker=checker, agent_early_stop=False,
                        adb=FakeAdb(dump_exc=RuntimeError("x")))
        r._run_replay_tap = lambda *a, **k: None
        r._recheck_before_vision_fallback = lambda step: (None, [], {"tried": True})
        r._recheck_after_dismissing_modal = lambda step: (None, [])
        res = run_step(r, TestStep(action="点击排序", assertion="菜单可见", replay_ratio=[0.5, 0.5],
                                   screenshot_after=False))
        assert res.metadata["pre_fallback_recheck"] == {"tried": True}
        assert res.metadata["tap_guard"]["skip_r"] == {"dump_failed": 1}

        normal = run_step(make_runner(tmp_path, FakePhoneAgent([ON_ROW, finish()]),
                                      agent_early_stop=False),
                          TestStep(action="点击 Wi-Fi", screenshot_after=False))
        assert normal.metadata is None

        blocked = run_step(make_runner(tmp_path, FakePhoneAgent([NEAR_MISS, ON_ROW, finish()]),
                                       agent_early_stop=False),
                           TestStep(action="点击排序按钮", screenshot_after=False))
        stopped = run_step(make_runner(tmp_path, FakePhoneAgent([ON_ROW, finish()]),
                                       checker=FakeChecker(probe=[_ar(True, 0.9)]),
                                       agent_tap_guard=False),
                           TestStep(**VIS_STEP, screenshot_after=False))
        assert ReportGenerator._step_result_to_dict(blocked)["tap_guard_blocked"] == 1
        assert ReportGenerator._step_result_to_dict(stopped)["early_stopped"] is True
        html = _render_html(tmp_path, [blocked, stopped])
        assert "点击拦截×1" in html and "点完即停" in html


def _render_html(tmp_path, step_results) -> str:
    from autoglm_test.models import CaseResult, CaseStatus, SuiteResult, TestCase, TestSuite
    from autoglm_test.reporter import TestReporter
    case = TestCase(id="SF-202610-000001-01", name="c", steps=[sr.step for sr in step_results])
    cr = CaseResult(case=case, status=CaseStatus.PASSED, step_results=step_results, duration=1.0)
    suite = SuiteResult(suite=TestSuite(name="s", cases=[case]), case_results=[cr], duration=1.0,
                        total=1, passed=1, failed=0, error=0, skipped=0)
    out_dir = tmp_path / "report_out"
    TestReporter(str(out_dir)).generate(suite)
    return (out_dir / "report.html").read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# A30 日志级别 / A31 关闭后记账 / A32 三段式
# ---------------------------------------------------------------------------

class TestLoggingAndLocking:
    def test_a30_log_levels(self, tmp_path, caplog):
        caplog.set_level(logging.DEBUG, logger="autoglm_test.agent_hooks")
        agent = FakePhoneAgent([tap(500, 990)] * 5 + [finish()])
        r = make_runner(tmp_path, agent, agent_early_stop=False)
        run_step(r, TestStep(action="点击底部导航", screenshot_after=False))
        recs = [x for x in caplog.records if x.name == "autoglm_test.agent_hooks"]
        assert len([x for x in recs if x.levelno == logging.DEBUG and "tap_guard skip" in x.getMessage()]) == 5
        infos = [x for x in recs if x.levelno == logging.INFO]
        assert len(infos) == 1 and infos[0].getMessage().startswith("tap_guard: n=5")
        caplog.clear()
        run_step(make_runner(tmp_path, FakePhoneAgent([ON_ROW, finish()]), agent_early_stop=False),
                 TestStep(action="点击 Wi-Fi", screenshot_after=False))
        assert not [x for x in caplog.records
                    if x.name == "autoglm_test.agent_hooks" and x.levelno >= logging.INFO]

    def test_a31_no_bookkeeping_after_close_same_lock(self):
        events = []

        class SpyLock:
            def __init__(self):
                self._l = threading.Lock()

            def __enter__(self):
                events.append("acquire")
                self._l.acquire()
                return self

            def __exit__(self, *exc):
                self._l.release()
                return False

        session = AgentHookSession(action="点击", cfg=HookConfig(), tap_guard=True, early_stop=True,
                                   judge="cmd")
        session.lock = SpyLock()
        agent = SimpleNamespace(action_handler=FakeActionHandler(), model_client=FakeModelClient([]))
        h = AgentHookHandle(agent, session, 30)
        assert h.install()
        h.bind_current_thread()
        events.clear()
        h.close()
        assert events and events[0] == "acquire"
        events.clear()
        assert h.record_tap("blocked", "near_miss", [1, 2], [3, 4], "x", "note") is None
        h.add_spent(5.0)
        h.es_skip("low_budget")
        h.es_disable("probe_timeout")
        assert events.count("acquire") == 4
        assert (session.tg_n, session.tg_blk, session.tg_events) == (0, 0, [])
        assert h.hook_spent == 0.0 and h.pending_note is None
        assert session.es_skip_r == {} and session.es_off_r is None
        assert agent.action_handler is h.orig_action_handler


class TestThreeStage:
    def _boom(self, *a, **k):
        raise RuntimeError("hook bug")

    def test_a32_after_execute_raises(self, tmp_path, monkeypatch, caplog):
        monkeypatch.setattr(AgentHookHandle, "after_execute", self._boom)
        caplog.set_level(logging.WARNING)
        agent = FakePhoneAgent([ON_ROW, finish()])
        r = make_runner(tmp_path, agent)
        res = run_step(r, TestStep(action="点击 Wi-Fi", screenshot_after=False))
        assert agent.action_handler.taps == [(540, 415)]
        assert len(agent.model_client.requests) == 2 and res.status == StepStatus.PASSED
        assert any("后处理异常" in x.getMessage() for x in caplog.records)

    def test_a32_before_execute_raises(self, tmp_path, monkeypatch):
        monkeypatch.setattr(AgentHookHandle, "before_execute", self._boom)
        agent = FakePhoneAgent([NEAR_MISS, finish()])
        run_step(make_runner(tmp_path, agent), TestStep(action="点击排序", screenshot_after=False))
        assert agent.action_handler.taps == [(800, 180)]

    def test_a32_inject_raises(self, tmp_path, monkeypatch):
        monkeypatch.setattr(AgentHookHandle, "inject_pending_note", self._boom)
        agent = FakePhoneAgent([finish()])
        run_step(make_runner(tmp_path, agent), TestStep(action="点击排序", screenshot_after=False))
        assert len(agent.model_client.requests) == 1

    def test_a32_inner_request_raises(self, tmp_path):
        client = FakeModelClient([], raise_exc=RuntimeError("model down"))
        agent = FakePhoneAgent(client=client)
        run_step(make_runner(tmp_path, agent), TestStep(action="点击排序", screenshot_after=False))
        assert len(client.requests) == 1

    def test_a32_inner_execute_raises(self, tmp_path):
        handler = FakeActionHandler(raise_exc=RuntimeError("tap failed"))
        agent = FakePhoneAgent([ON_ROW], handler=handler)
        run_step(make_runner(tmp_path, agent), TestStep(action="点击排序", screenshot_after=False))
        assert [c.get("action") for c in handler.calls].count("Tap") == 1
        assert handler.calls[-1]["_metadata"] == "finish"
        # 直接验证：inner 异常原样上抛，不被代理吞掉或重试
        session = AgentHookSession(action="x", cfg=HookConfig(), tap_guard=False)
        h = AgentHookHandle(SimpleNamespace(action_handler=handler, model_client=None), session, 30)
        proxy = agent_hooks._GuardedActionHandler(handler, h)
        h.bind_current_thread()
        n = len(handler.calls)
        with pytest.raises(RuntimeError, match="tap failed"):
            proxy.execute(ON_ROW, W, H)
        assert len(handler.calls) == n + 1
        assert proxy.raise_exc is handler.raise_exc   # __getattr__ 委托


# ---------------------------------------------------------------------------
# trim_case_hook_metadata 裁剪顺序（A27 端到端体积断言留给 FEAT-002）
# ---------------------------------------------------------------------------

def _sr(md):
    return StepResult(step=TestStep(action="x"), status=StepStatus.PASSED, duration=0.0,
                      agent_steps=0, metadata=md, tap_guard_blocked=1, early_stopped=True)


def _tg(blk=0, exh=0, nev=2):
    ev = [{"v": "blocked" if blk else "skipped", "r": "near_miss" if blk else "dump_timeout",
           "rel": [500, 62], "hint": [201, 153] if blk else None, "lbl": "Sort by" if blk else "",
           "note": bool(blk)} for _ in range(nev)]
    return {"n": 3, "blk": blk, "skip": 0 if blk else 1, "exh": exh,
            "skip_r": {} if blk else {"dump_timeout": 1}, "ev": ev}


def _es(hit):
    d = {"on": True, "off_r": None if hit else "probe_timeout", "judge": "visual", "probes": 1,
         "hit": hit, "skip_r": {}}
    if hit:
        d.update(at=2, conf=0.9, expl="目标态" * 20, shot="screenshots/a/b/early_stop_1.png")
    return d


class TestTrim:
    def _steps(self):
        return [
            _sr({"tap_guard": _tg(blk=1), "early_stop": _es(True), "pre_fallback_recheck": {"a": 1}}),
            _sr({"tap_guard": _tg(blk=0), "early_stop": _es(False)}),
            _sr({"tap_guard": _tg(blk=1)}),
        ]

    def test_within_budget_untouched(self):
        steps = self._steps()
        before = copy.deepcopy([s.metadata for s in steps])
        total = trim_case_hook_metadata(steps, 100000)
        assert [s.metadata for s in steps] == before
        assert total == agent_hooks.hook_metadata_bytes(steps)

    def test_stage1_drops_skipped_only_tap_guard_first(self):
        steps = self._steps()
        full = agent_hooks.hook_metadata_bytes(steps)
        skipped_size = agent_hooks.compact_json_bytes({"tap_guard": steps[1].metadata["tap_guard"]})
        trim_case_hook_metadata(steps, full - skipped_size + 5)
        assert "tap_guard" not in steps[1].metadata
        assert "early_stop" in steps[1].metadata
        assert steps[0].metadata["tap_guard"]["blk"] == 1 and steps[2].metadata["tap_guard"]["blk"] == 1

    def test_stage2_drops_untriggered_early_stop(self):
        steps = self._steps()
        trim_case_hook_metadata(steps, agent_hooks.hook_metadata_bytes(steps) - 300)
        assert steps[1].metadata is None
        assert steps[0].metadata["early_stop"]["hit"] is True

    def test_stage3_truncates_ev_and_expl(self):
        steps2 = self._steps()
        steps2.pop(1)
        after_stage2 = agent_hooks.hook_metadata_bytes(steps2)
        trim_case_hook_metadata(steps2, after_stage2 - 60)
        assert all(len(s.metadata["tap_guard"]["ev"]) <= 2 for s in steps2)
        assert len(steps2[-1].metadata["tap_guard"]["ev"]) == 1
        assert len(steps2[0].metadata["early_stop"]["expl"]) <= 60

    def test_stage4_and_zero_budget_drop_all_keep_flat_fields(self):
        steps = self._steps()
        assert trim_case_hook_metadata(steps, 0) == 0
        assert steps[0].metadata == {"pre_fallback_recheck": {"a": 1}}
        assert steps[1].metadata is None and steps[2].metadata is None
        assert all(s.tap_guard_blocked == 1 and s.early_stopped for s in steps)

    def test_blocked_kept_over_skipped(self):
        steps = [_sr({"tap_guard": _tg(blk=1)}), _sr({"tap_guard": _tg(blk=0)})]
        one = agent_hooks.compact_json_bytes({"tap_guard": steps[0].metadata["tap_guard"]})
        trim_case_hook_metadata(steps, one)
        assert "tap_guard" in steps[0].metadata and steps[1].metadata is None


# ---------------------------------------------------------------------------
# A29 键名口径（放在文件末尾：遍历前面各用例产生的步骤结果）
# ---------------------------------------------------------------------------

class TestZKeyContract:
    def test_a29_keys_subset_of_table(self):
        metas = _all_hook_meta(COLLECTED)
        assert any(k == "tap_guard" for k, _ in metas) and any(k == "early_stop" for k, _ in metas)
        for key, d in metas:
            if key == "tap_guard":
                assert set(d) <= agent_hooks.TAP_GUARD_KEYS
                assert set(d["skip_r"]) <= set(agent_hooks.TAP_GUARD_SKIP_REASONS)
                assert len(d["ev"]) <= 2
                for ev in d["ev"]:
                    assert set(ev) <= agent_hooks.TAP_GUARD_EV_KEYS
                    assert ev["v"] in agent_hooks.TAP_GUARD_EV_VERDICTS
                    if ev["v"] == "skipped":
                        assert ev["r"] in agent_hooks.TAP_GUARD_SKIP_REASONS and ev["note"] is False
                    else:
                        assert ev["r"] in agent_hooks.TAP_GUARD_BLOCK_REASONS
            else:
                assert set(d) <= agent_hooks.EARLY_STOP_KEYS
                assert d["off_r"] is None or d["off_r"] in agent_hooks.EARLY_STOP_OFF_REASONS
                assert set(d["skip_r"]) <= set(agent_hooks.EARLY_STOP_SKIP_REASONS)
                assert d["judge"] in ("visual", "cmd")
                assert not (d["off_r"] in ("no_assertion", "luma", "no_judge") and not d["skip_r"]
                            and not d["hit"])

    def test_a29_metadata_only_from_session_to_metadata(self):
        s = AgentHookSession(action="x", cfg=HookConfig(), early_stop=False,
                             early_stop_off_r="no_judge", judge="visual")
        assert session_to_metadata(s) == {}
        s2 = AgentHookSession(action="x", cfg=HookConfig(), early_stop=False,
                              early_stop_off_r="multi_action", judge="visual")
        assert session_to_metadata(s2) == {"early_stop": {
            "on": False, "off_r": "multi_action", "judge": "visual", "probes": 0, "hit": False,
            "skip_r": {}}}


# ---------------------------------------------------------------------------
# F2 超时停止标志 / F4 模型请求遥测
# ---------------------------------------------------------------------------

class TestStopFlag:
    def test_timeout_stops_old_thread_at_next_round(self, tmp_path):
        """超时置位 → 旧线程在下一轮模型请求前退出：不再调模型、不再点手机。"""
        handler = FakeActionHandler(work_sec=1.5)
        agent = FakePhoneAgent([ON_ROW, ON_ROW, ON_ROW, finish()], handler=handler)
        r = make_runner(tmp_path, agent, agent_tap_guard=False, agent_early_stop=False)
        res = run_step(r, TestStep(action="点击 Wi-Fi", timeout=1, screenshot_after=False))
        assert res.status == StepStatus.ERROR and res.error_message == "步骤执行超时"
        d = res.diagnostic
        assert d["cancel_requested"] is True
        assert d["thread_alive_after_cleanup"] is False          # 宽限内已退出
        assert d["classification"] == "STEP_TIMEOUT_THREAD_STOPPED"
        assert res.agent_steps == 1                               # F3：回填已走轮数
        time.sleep(0.3)
        assert len(agent.model_client.requests) == 1              # 没有第 2 次模型请求
        assert len(handler.taps) == 1
        # 无存活旧线程 → 代理已换回原对象
        assert agent.action_handler is handler

    def test_new_run_gets_fresh_flag(self, tmp_path, monkeypatch):
        """上一步超时置位后，下一步（含重试）拿到新标志，不会被误停。"""
        monkeypatch.setenv("AUTOGLM_AGENT_STOP_WAIT", "1")
        gate = threading.Event()

        def blocked():
            gate.wait(5)
            return ON_ROW

        agent = FakePhoneAgent([blocked, ON_ROW, finish()])
        r = make_runner(tmp_path, agent, agent_tap_guard=False, agent_early_stop=False)
        first = run_step(r, TestStep(action="点击 Wi-Fi", timeout=1, screenshot_after=False))
        assert first.status == StepStatus.ERROR
        assert first.diagnostic["thread_alive_after_cleanup"] is True
        assert first.diagnostic["model_request_in_flight"] is True   # 卡在模型请求里
        gate.set()
        time.sleep(0.3)
        # 旧线程拿到响应后被拦住，没有下发 ON_ROW
        assert agent.action_handler.taps == []
        nxt = run_step(r, TestStep(action="点击 Wi-Fi", screenshot_after=False))
        assert nxt.status == StepStatus.PASSED, nxt.error_message
        assert agent.action_handler.taps == [(540, 415)]

    def test_stop_guard_unit(self):
        inner = FakeModelClient([ON_ROW])
        agent = FakePhoneAgent(client=inner)
        assert agent_hooks.install_stop_guard(agent, lambda: None)
        ev = threading.Event()
        agent_hooks.bind_stop_event(ev)
        try:
            agent.model_client.request([])
            ev.set()
            with pytest.raises(agent_hooks.AgentStopRequested):
                agent.model_client.request([])
            with pytest.raises(agent_hooks.AgentStopRequested):
                agent.action_handler.execute(ON_ROW, W, H)
        finally:
            agent_hooks.bind_stop_event(None)
        assert len(inner.requests) == 1
        agent_hooks.uninstall_stop_guard(agent)
        assert agent.model_client is inner


class TestModelRequestTelemetry:
    def test_requests_recorded_without_sensitive_content(self, tmp_path):
        agent = FakePhoneAgent([ON_ROW, finish()])
        agent.model_client.config = SimpleNamespace(
            base_url="https://user:pw@open.bigmodel.cn/api/paas/v4", api_key="sk-SECRET")
        r = make_runner(tmp_path, agent, agent_tap_guard=False, agent_early_stop=False)
        res = run_step(r, TestStep(action="输入密码 hunter2", screenshot_after=False))
        assert res.status == StepStatus.PASSED
        tel = r.telemetry.to_dict()
        reqs = tel["model_requests"]
        assert len(reqs) == 2
        for rec in reqs:
            assert rec["in_flight"] is False and rec["error_type"] is None
            assert rec["duration"] is not None and rec["duration"] >= 0
            assert rec["host"] == "open.bigmodel.cn"
        assert [p["phase"] for p in tel["phases"]].count("model_request") == 2
        assert "adb_action" in [p["phase"] for p in tel["phases"]]
        blob = repr(tel)
        for secret in ("sk-SECRET", "pw@", "hunter2", "base64", "Wi-Fi"):
            assert secret not in blob

    def test_request_error_recorded_and_reraised(self, tmp_path):
        agent = FakePhoneAgent(client=FakeModelClient([], raise_exc=ConnectionError("boom")))
        r = make_runner(tmp_path, agent, agent_tap_guard=False, agent_early_stop=False)
        run_step(r, TestStep(action="点击", screenshot_after=False))
        reqs = r.telemetry.to_dict()["model_requests"]
        assert reqs and reqs[0]["error_type"] == "ConnectionError"
        assert r.telemetry.last_model_error() == "ConnectionError"

    def test_telemetry_failure_never_breaks_execution(self, tmp_path):
        class _Broken:
            def begin_model_request(self, **kw):
                raise RuntimeError("x")

            def __getattr__(self, name):
                def _f(*a, **k):
                    raise RuntimeError("x")
                return _f

        agent = FakePhoneAgent([ON_ROW, finish()])
        r = make_runner(tmp_path, agent, agent_tap_guard=False, agent_early_stop=False)
        r.telemetry = _Broken()
        res = run_step(r, TestStep(action="点击 Wi-Fi", screenshot_after=False))
        assert res.status == StepStatus.PASSED
        assert agent.action_handler.taps == [(540, 415)]
