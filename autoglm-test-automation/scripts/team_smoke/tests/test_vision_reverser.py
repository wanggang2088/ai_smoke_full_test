r"""VisionAIReverser 单元测试（device-record-vision-ai-cases 任务 2.4）。

被测对象：``scripts/team_smoke/vision_reverser.py`` 的 ``VisionAIReverser``
（``mark_image`` / ``call_ai_vision`` / ``reverse_op`` / ``reverse`` 已实现）。

测试策略（design.md「Testing Strategy」）：
  - mock OpenAI 兼容 client 的 ``chat.completions.create`` 返回：valid JSON /
    invalid JSON（触发 json_parse_error）/ APIError / APITimeoutError /
    RateLimitError；
  - 构造合成 Run_Dir（真实合法 PNG + operation_sequences.json + fingerprints.json）。

覆盖需求：
  - R2.1：逐 op 顺序调用 AI。
  - R2.3：AI 成功 → ``label_source="ai"``。
  - R2.4：@adb 直通映射发生在 build_case_yaml 阶段（record_to_yaml）；本处
    ``reverse_op`` 仅返回 AI 文案，不做 @adb 替换。
  - R2.6 / R2.7：``ai_calls.json`` 字段齐全；``screenshots_marked/`` 生成且为合法 PNG。
  - R3.1 / R3.2 / R3.3：失败兜底（``label_source=none`` + 坐标级 action）、
    ``failed_reason`` 归类 ∈ {timeout, json_parse_error, api_error, rate_limit}、
    重跑同 run_dir 覆盖产物。

_Requirements: 2.1, 2.3, 2.6, 2.7, 3.1, 3.2, 3.3_
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image

# 工程根（含 scripts 包 + autoglm_test 包 + generate_cases.py）入 sys.path。
# tests/ → team_smoke → scripts → autoglm-test-automation = parents[3]。
sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

import scripts.team_smoke.vision_reverser as vr  # noqa: E402
from scripts.team_smoke.vision_reverser import (  # noqa: E402
    FALLBACK_ASSERTION,
    AIStepResult,
    AIVisionError,
    VisionAIReverser,
)

# 失败原因允许集合（R3.2）。
ALLOWED_FAILED_REASONS = {"timeout", "json_parse_error", "api_error", "rate_limit"}


# ============================================================================
# Mock OpenAI 兼容 client
# ============================================================================


class _FakeMessage:
    def __init__(self, content: str):
        self.content = content


class _FakeChoice:
    def __init__(self, content: str):
        self.message = _FakeMessage(content)


class _FakeResponse:
    def __init__(self, content: str):
        self.choices = [_FakeChoice(content)]


class FakeClient:
    """最小 OpenAI 兼容 client：``client.chat.completions.create(**kwargs)``。

    :param responder: ``(call_index, kwargs) -> content_str``；可抛异常模拟失败。
    """

    def __init__(self, responder):
        self.calls: list[dict] = []
        self._responder = responder
        self.chat = SimpleNamespace(
            completions=SimpleNamespace(create=self._create)
        )

    def _create(self, **kwargs):
        idx = len(self.calls)
        self.calls.append(kwargs)
        return self._responder(idx, kwargs)


def _make_openai_exc(exc_cls):
    """构造 openai 异常实例而不触发其需要 request/response 的 __init__。"""
    return exc_cls.__new__(exc_cls)


def responder_json(payload: dict):
    """恒返回固定 JSON 内容的 responder。"""

    def _r(idx, kwargs):
        return _FakeResponse(json.dumps(payload, ensure_ascii=False))

    return _r


def responder_text(text: str):
    """恒返回固定纯文本内容的 responder（用于 invalid JSON）。"""

    def _r(idx, kwargs):
        return _FakeResponse(text)

    return _r


def responder_raise(exc_cls):
    """恒抛指定 openai 异常的 responder。"""

    def _r(idx, kwargs):
        raise _make_openai_exc(exc_cls)

    return _r


# ============================================================================
# 合成 Run_Dir
# ============================================================================


def _write_png(path: Path, size=(1080, 2400), color=(200, 200, 200)) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", size, color).save(path, "PNG")


def make_run_dir(
    tmp_path: Path,
    ops: list[dict],
    *,
    with_initial: bool = True,
    missing_curr: set[int] | None = None,
) -> Path:
    """构造合成 Run_Dir：真实 PNG + operation_sequences.json + fingerprints.json。

    :param ops: 操作 dict 列表（op_type / x / y / start / end / direction）。
    :param with_initial: 是否写 ``screenshots/op_000_initial.png``。
    :param missing_curr: 不落 curr 截图的 op 序号（1-based），模拟 screencap 失败。
    """
    missing_curr = missing_curr or set()
    run_dir = tmp_path / "run_dir"
    shots = run_dir / "screenshots"
    shots.mkdir(parents=True, exist_ok=True)

    if with_initial:
        _write_png(shots / "op_000_initial.png")
    for n in range(1, len(ops) + 1):
        if n not in missing_curr:
            _write_png(shots / f"op_{n:03d}.png")

    seq_payload = {
        "meta": {"tool": "record_case", "collector": "screencap"},
        "operation_sequences": [
            {
                "fingerprint": {
                    "brand_os": "HIOS",
                    "brand": "Tecno",
                    "chip": "MTK",
                    "resolution": "1080x2400",
                    "serial": "TEST123",
                },
                "error": None,
                "operations": ops,
            }
        ],
    }
    (run_dir / "operation_sequences.json").write_text(
        json.dumps(seq_payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    (run_dir / "fingerprints.json").write_text(
        json.dumps(
            {
                "fingerprints": [
                    {
                        "brand_os": "HIOS",
                        "brand": "Tecno",
                        "chip": "MTK",
                        "resolution": "1080x2400",
                        "serial": "TEST123",
                    }
                ]
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    return run_dir


def tap_op(x=300, y=500) -> dict:
    return {"op_type": "tap", "x": x, "y": y, "start": None, "end": None, "direction": None}


def longpress_op(x=400, y=600) -> dict:
    return {"op_type": "longpress", "x": x, "y": y, "start": None, "end": None, "direction": None}


def swipe_op(start=(200, 1500), end=(200, 400), direction="up") -> dict:
    return {
        "op_type": "swipe",
        "x": start[0],
        "y": start[1],
        "start": list(start),
        "end": list(end),
        "direction": direction,
    }


# ============================================================================
# R2.3 — AI 成功 → label_source="ai"
# ============================================================================


class TestAISuccess:
    def test_ai_success_sets_label_source_ai(self, tmp_path):
        payload = {
            "label": "Glow Effect 开关",
            "action": "打开 Glow Effect 开关",
            "assertion": "开关变为开启状态，预览出现发光效果",
        }
        client = FakeClient(responder_json(payload))
        reverser = VisionAIReverser(client=client, model="glm-4.5v", max_retries=1)
        run_dir = make_run_dir(tmp_path, [tap_op()])

        steps, ai_calls = reverser.reverse(run_dir)

        assert len(steps) == 1
        step = steps[0]
        assert step.label_source == "ai"
        assert step.label == "Glow Effect 开关"
        assert step.action == "打开 Glow Effect 开关"
        assert step.assertion == "开关变为开启状态，预览出现发光效果"
        assert step.failed_reason is None
        assert step.ai_raw is not None

    def test_ai_called_once_per_op_in_order(self, tmp_path):
        # R2.1：逐 op 顺序调用，调用次数 == 有截图的 op 数。
        payload = {"label": "X", "action": "操作 X", "assertion": "界面变化 X"}
        client = FakeClient(responder_json(payload))
        reverser = VisionAIReverser(client=client, model="glm-4.5v", max_retries=1)
        ops = [tap_op(), longpress_op(), swipe_op()]
        run_dir = make_run_dir(tmp_path, ops)

        steps, ai_calls = reverser.reverse(run_dir)

        assert len(steps) == len(ops)
        assert len(client.calls) == len(ops)
        assert [c["op_index"] for c in ai_calls] == [1, 2, 3]


# ============================================================================
# R2.4 — @adb 映射在 build_case_yaml 阶段；reverse_op 仅返回 AI 文案
# ============================================================================


class TestReverseOpNoAdbReplacement:
    def test_reverse_op_returns_ai_text_verbatim(self, tmp_path):
        # AI 文案命中「返回桌面」，但 reverse_op 不做 @adb 替换，原样返回。
        payload = {
            "label": "Home 键",
            "action": "返回桌面",
            "assertion": "回到桌面，显示桌面图标",
        }
        client = FakeClient(responder_json(payload))
        reverser = VisionAIReverser(client=client, model="glm-4.5v", max_retries=1)
        run_dir = make_run_dir(tmp_path, [tap_op()])

        marked = run_dir / "screenshots_marked" / "op_001.png"
        reverser.mark_image(run_dir / "screenshots" / "op_001.png", marked, tap_op())
        result = reverser.reverse_op(
            tap_op(), marked, run_dir / "screenshots" / "op_000_initial.png"
        )

        assert result.label_source == "ai"
        assert result.action == "返回桌面"
        # reverse_op 不做替换：action 不是 @adb 指令
        assert not result.action.startswith("@adb:")

    def test_adb_mapping_happens_in_build_stage(self):
        # 证明 @adb 直通映射归属 build_case_yaml 阶段（record_to_yaml.to_adb_passthrough）。
        from scripts.team_smoke.record_to_yaml import to_adb_passthrough

        assert to_adb_passthrough("返回桌面") == "@adb:home"
        # 普通语义化文案不被替换。
        assert to_adb_passthrough("打开 Glow Effect 开关") is None


# ============================================================================
# R2.6 — ai_calls.json 字段齐全
# ============================================================================


class TestAICallsJson:
    EXPECTED_KEYS = {
        "op_index",
        "op_type",
        "model",
        "prev_frame",
        "prev_frame_exists",
        "curr_frame",
        "request",
        "response",
        "ai_raw",
        "label_source",
        "duration_ms",
        "failed_reason",
    }

    def test_ai_calls_json_persisted_with_full_fields(self, tmp_path):
        payload = {"label": "设置", "action": "点击设置项", "assertion": "进入设置页"}
        client = FakeClient(responder_json(payload))
        reverser = VisionAIReverser(client=client, model="glm-4.5v", max_retries=1)
        run_dir = make_run_dir(tmp_path, [tap_op(360, 720)])

        steps, ai_calls = reverser.reverse(run_dir)

        ai_calls_path = run_dir / "ai_calls.json"
        assert ai_calls_path.is_file()
        on_disk = json.loads(ai_calls_path.read_text(encoding="utf-8"))
        assert on_disk == ai_calls  # 落盘内容与返回一致

        entry = on_disk[0]
        assert self.EXPECTED_KEYS.issubset(entry.keys())
        assert entry["op_index"] == 1
        assert entry["op_type"] == "tap"
        assert entry["model"] == "glm-4.5v"
        # request 摘要含坐标
        assert entry["request"]["x"] == 360
        assert entry["request"]["y"] == 720
        # response 含 label/action/assertion
        assert entry["response"]["label"] == "设置"
        assert entry["response"]["action"] == "点击设置项"
        assert entry["response"]["assertion"] == "进入设置页"
        assert entry["label_source"] == "ai"
        assert entry["failed_reason"] is None
        assert isinstance(entry["duration_ms"], (int, float))


# ============================================================================
# R2.7 — screenshots_marked/ 生成且为合法 PNG
# ============================================================================


class TestMarkedScreenshots:
    def test_marked_dir_generated_with_valid_png(self, tmp_path):
        payload = {"label": "X", "action": "操作 X", "assertion": "界面变化 X"}
        client = FakeClient(responder_json(payload))
        reverser = VisionAIReverser(client=client, model="glm-4.5v", max_retries=1)
        ops = [tap_op(), longpress_op(), swipe_op()]
        run_dir = make_run_dir(tmp_path, ops)

        reverser.reverse(run_dir)

        marked_dir = run_dir / "screenshots_marked"
        assert marked_dir.is_dir()
        for n in range(1, len(ops) + 1):
            marked = marked_dir / f"op_{n:03d}.png"
            assert marked.is_file()
            # 合法 PNG：可被 PIL 打开 + verify 通过 + 格式为 PNG。
            with Image.open(marked) as img:
                assert img.format == "PNG"
                img.verify()


# ============================================================================
# R3.1 / R3.2 — AI 失败兜底 + failed_reason 归类
# ============================================================================


class TestFailureFallback:
    def test_invalid_json_triggers_json_parse_error(self, tmp_path):
        client = FakeClient(responder_text("这不是 JSON，只是一段普通文本"))
        reverser = VisionAIReverser(client=client, model="glm-4.5v", max_retries=1)
        run_dir = make_run_dir(tmp_path, [tap_op(360, 720)])

        steps, ai_calls = reverser.reverse(run_dir)

        step = steps[0]
        assert step.label_source == "none"
        assert step.failed_reason == "json_parse_error"
        assert step.label == ""
        assert step.ai_raw is None
        # 坐标级降级 action（R3.1）。
        assert step.action == "点击屏幕坐标(360, 720)"
        assert step.assertion == FALLBACK_ASSERTION
        assert ai_calls[0]["failed_reason"] == "json_parse_error"

    @pytest.mark.parametrize(
        "exc_name, expected_reason",
        [
            ("APIError", "api_error"),
            ("APITimeoutError", "timeout"),
            ("RateLimitError", "rate_limit"),
        ],
    )
    def test_api_exceptions_map_to_failed_reason(
        self, tmp_path, exc_name, expected_reason
    ):
        exc_cls = getattr(vr, exc_name)
        client = FakeClient(responder_raise(exc_cls))
        reverser = VisionAIReverser(client=client, model="glm-4.5v", max_retries=1)
        run_dir = make_run_dir(tmp_path, [tap_op(100, 200)])

        steps, ai_calls = reverser.reverse(run_dir)

        step = steps[0]
        assert step.label_source == "none"
        assert step.failed_reason == expected_reason
        assert step.failed_reason in ALLOWED_FAILED_REASONS
        assert step.action == "点击屏幕坐标(100, 200)"
        assert ai_calls[0]["failed_reason"] == expected_reason

    def test_all_failure_reasons_in_allowed_set(self, tmp_path):
        # 汇总：所有失败原因均 ∈ {timeout, json_parse_error, api_error, rate_limit}。
        scenarios = [
            responder_text("not json"),
            responder_raise(vr.APIError),
            responder_raise(vr.APITimeoutError),
            responder_raise(vr.RateLimitError),
        ]
        for responder in scenarios:
            client = FakeClient(responder)
            reverser = VisionAIReverser(client=client, model="glm-4.5v", max_retries=1)
            run_dir = make_run_dir(tmp_path, [tap_op()])
            steps, _ = reverser.reverse(run_dir)
            assert steps[0].failed_reason in ALLOWED_FAILED_REASONS

    def test_fallback_preserves_step_count_with_mixed_results(self, tmp_path):
        # R3.1：部分 op 失败时整次反推不中断，steps 长度 == op 数。
        def responder(idx, kwargs):
            # 第 2 个 op（idx==1）抛异常，其余成功。
            if idx == 1:
                raise _make_openai_exc(vr.APITimeoutError)
            return _FakeResponse(
                json.dumps(
                    {"label": "OK", "action": "正常操作", "assertion": "界面变化"},
                    ensure_ascii=False,
                )
            )

        client = FakeClient(responder)
        reverser = VisionAIReverser(client=client, model="glm-4.5v", max_retries=1)
        ops = [tap_op(), tap_op(), swipe_op()]
        run_dir = make_run_dir(tmp_path, ops)

        steps, ai_calls = reverser.reverse(run_dir)

        assert len(steps) == len(ops)
        assert steps[0].label_source == "ai"
        assert steps[1].label_source == "none"
        assert steps[1].failed_reason == "timeout"
        assert steps[2].label_source == "ai"

    def test_missing_curr_screenshot_falls_back_without_ai(self, tmp_path):
        # curr 截图缺失（screencap 失败，R1.8）→ 不调 AI，直接坐标级兜底。
        payload = {"label": "X", "action": "操作 X", "assertion": "界面变化"}
        client = FakeClient(responder_json(payload))
        reverser = VisionAIReverser(client=client, model="glm-4.5v", max_retries=1)
        ops = [tap_op(), tap_op(50, 60)]
        run_dir = make_run_dir(tmp_path, ops, missing_curr={2})

        steps, ai_calls = reverser.reverse(run_dir)

        assert len(steps) == 2
        assert steps[0].label_source == "ai"
        # 第 2 个 op 缺图：未调 AI（client 只被调用 1 次），坐标级兜底。
        assert len(client.calls) == 1
        assert steps[1].label_source == "none"
        assert steps[1].action == "点击屏幕坐标(50, 60)"
        assert ai_calls[1]["curr_frame"] is None


# ============================================================================
# R3.3 — 重跑同 run_dir 覆盖产物
# ============================================================================


class TestRerunOverwrites:
    def test_rerun_same_run_dir_overwrites_ai_calls(self, tmp_path):
        run_dir = make_run_dir(tmp_path, [tap_op()])

        # 第一次：AI 返回文案 A。
        client_a = FakeClient(
            responder_json({"label": "A", "action": "操作 A", "assertion": "断言 A"})
        )
        reverser_a = VisionAIReverser(client=client_a, model="glm-4.5v", max_retries=1)
        steps_a, _ = reverser_a.reverse(run_dir)
        assert steps_a[0].action == "操作 A"
        first = json.loads((run_dir / "ai_calls.json").read_text(encoding="utf-8"))
        assert first[0]["response"]["action"] == "操作 A"

        # 第二次：同一 run_dir，AI 返回文案 B → 覆盖前次产物，无需重录。
        client_b = FakeClient(
            responder_json({"label": "B", "action": "操作 B", "assertion": "断言 B"})
        )
        reverser_b = VisionAIReverser(client=client_b, model="glm-4.5v", max_retries=1)
        steps_b, _ = reverser_b.reverse(run_dir)

        assert steps_b[0].action == "操作 B"
        second = json.loads((run_dir / "ai_calls.json").read_text(encoding="utf-8"))
        assert len(second) == 1
        assert second[0]["response"]["action"] == "操作 B"
        assert second[0]["response"]["label"] == "B"

    def test_rerun_overwrites_marked_screenshots(self, tmp_path):
        payload = {"label": "X", "action": "操作 X", "assertion": "界面变化"}
        run_dir = make_run_dir(tmp_path, [tap_op()])
        marked = run_dir / "screenshots_marked" / "op_001.png"

        reverser1 = VisionAIReverser(
            client=FakeClient(responder_json(payload)), model="glm-4.5v", max_retries=1
        )
        reverser1.reverse(run_dir)
        assert marked.is_file()

        reverser2 = VisionAIReverser(
            client=FakeClient(responder_json(payload)), model="glm-4.5v", max_retries=1
        )
        reverser2.reverse(run_dir)
        # 重跑后标注图仍存在且为合法 PNG（被覆盖重写）。
        assert marked.is_file()
        with Image.open(marked) as img:
            assert img.format == "PNG"


# ============================================================================
# R2.1 — reverse 缺 operation_sequences.json 抛 FileNotFoundError
# ============================================================================


class TestReverseGuards:
    def test_missing_operation_sequences_raises(self, tmp_path):
        empty = tmp_path / "empty_run"
        empty.mkdir()
        reverser = VisionAIReverser(
            client=FakeClient(responder_json({})), model="glm-4.5v", max_retries=1
        )
        with pytest.raises(FileNotFoundError):
            reverser.reverse(empty)


# ============================================================================
# action↔assertion 一致性兜底：动作说"关闭某容器"、断言却说该容器正显示 → 判矛盾，
# 改写为"打开/展开"语义并标注待研发确认（修复 systemUI 音量"点Done关闭"却显示完整面板）。
# ============================================================================


class TestActionAssertionConflict:
    def test_detect_close_panel_but_assertion_shows_it(self):
        # 真实复现：op3 点击展开箭头被反推成"点Done关闭设置界面"，但断言描述面板正显示。
        action = "点击音量设置界面右下角的Done按钮，确认音量调整并关闭设置界面"
        assertion = "音量设置界面显示Media、Call、Ring、Notification、Alarm等音量滑块，底部有Settings和Done按钮"
        assert VisionAIReverser._detect_action_assertion_conflict(action, assertion) is True

    def test_reconcile_rewrites_to_open_semantics(self):
        action = "点击Done按钮关闭设置界面"
        assertion = "设置界面显示多个音量滑块"
        new_action = VisionAIReverser._reconcile_action_assertion("展开箭头", action, assertion)
        assert new_action != action
        assert "打开/展开" in new_action
        assert "待研发确认" in new_action
        assert "展开箭头" in new_action  # 保留 label 作为目标

    def test_no_label_uses_placeholder(self):
        action = "点击关闭面板"
        assertion = "面板弹出显示选项"
        new_action = VisionAIReverser._reconcile_action_assertion("", action, assertion)
        assert "该元素" in new_action

    def test_normal_navigation_back_not_flagged(self):
        # 反例：点返回回到设置主页（显示WLAN等选项）——正常跳转，无共现容器名词，不应误判。
        action = "点击返回回到设置主页"
        assertion = "显示设置主页，包含WLAN、蓝牙等选项"
        assert VisionAIReverser._detect_action_assertion_conflict(action, assertion) is False

    def test_real_done_exit_to_home_not_flagged(self):
        # 反例：op9 真正点 Done 退出回桌面，断言是主屏幕图标——无 UI 容器名词共现，不误判。
        action = "点击音量设置界面右下角的 Done 按钮，确认并退出音量设置"
        assertion = "手机主屏幕显示，页面顶部有时间，下方有应用图标"
        # action 含容器名词"界面/设置"，但断言无这些容器名词 → 不共现 → 不判矛盾。
        assert VisionAIReverser._detect_action_assertion_conflict(action, assertion) is False

    def test_close_panel_but_assertion_is_home_not_flagged(self):
        # 反例（真实复现 systemUI op6）：action 关闭"设置界面"、assertion 是"主屏幕界面+应用
        # 图标"——"界面"二字共现但指主屏幕，不是被关容器仍显示 → 经"已导航离开"排除不判矛盾。
        action = "点击Done关闭音量设置界面"
        assertion = "手机主屏幕界面，显示应用图标（如Active Matrix Display、AI Suggestions等）及顶部状态栏"
        assert VisionAIReverser._detect_action_assertion_conflict(action, assertion) is False

    def test_consistent_open_action_unchanged(self):
        # 动作本就是"打开/展开"语义，断言一致，原样保留不改写。
        action = "点击展开箭头，展开完整音量设置面板"
        assertion = "弹出完整音量设置面板，显示多个音量滑块"
        assert (
            VisionAIReverser._reconcile_action_assertion("展开箭头", action, assertion)
            == action
        )

    def test_reverse_op_applies_reconcile_for_tap(self, tmp_path):
        # 集成：tap 反推命中矛盾 → reverse_op 返回已修正的 action（label_source 仍为 ai）。
        payload = {
            "label": "展开箭头",
            "action": "点击Done关闭音量设置界面",
            "assertion": "音量设置界面显示Media、Ring等滑块，底部有Done按钮",
        }
        client = FakeClient(responder_json(payload))
        reverser = VisionAIReverser(client=client, model="glm-4.5v", max_retries=1)
        run_dir = make_run_dir(tmp_path, [tap_op()])
        marked = run_dir / "screenshots_marked" / "op_001.png"
        reverser.mark_image(run_dir / "screenshots" / "op_001.png", marked, tap_op())
        result = reverser.reverse_op(
            tap_op(), marked, run_dir / "screenshots" / "op_000_initial.png"
        )
        assert result.label_source == "ai"
        assert "打开/展开" in result.action
        assert "待研发确认" in result.action
        # ai_raw 保留原始反推，便于追溯。
        assert result.ai_raw["action"] == "点击Done关闭音量设置界面"

    def test_reverse_op_keeps_consistent_tap_action(self, tmp_path):
        # 集成：tap 反推无矛盾 → action 原样返回。
        payload = {
            "label": "WLAN",
            "action": "点击WLAN进入无线网络设置",
            "assertion": "页面顶部标题显示WLAN，列出可用网络",
        }
        client = FakeClient(responder_json(payload))
        reverser = VisionAIReverser(client=client, model="glm-4.5v", max_retries=1)
        run_dir = make_run_dir(tmp_path, [tap_op()])
        marked = run_dir / "screenshots_marked" / "op_001.png"
        reverser.mark_image(run_dir / "screenshots" / "op_001.png", marked, tap_op())
        result = reverser.reverse_op(
            tap_op(), marked, run_dir / "screenshots" / "op_000_initial.png"
        )
        assert result.action == "点击WLAN进入无线网络设置"


# ============================================================================
# op_type↔动作动词一致性：tap 操作不应被反推成"滑动/拖动"（录制 op_type 已确定是点击）。
# 复现 systemUI 音量 op3 tap(1107,1856) 被反推成"向右滑动Alarm音量滑块"的问题。
# ============================================================================


class TestTapNotSwipe:
    def test_tap_described_as_swipe_is_rewritten(self):
        action = "向右滑动Alarm音量滑块，将闹铃音量调高"
        new_action = VisionAIReverser._enforce_tap_not_swipe("Alarm音量滑块", action)
        assert new_action != action
        assert new_action.startswith("点击")
        assert "待研发确认" in new_action
        assert "Alarm音量滑块" in new_action

    def test_tap_with_drag_verb_rewritten(self):
        new_action = VisionAIReverser._enforce_tap_not_swipe("进度条", "拖动进度条到中间")
        assert new_action.startswith("点击")
        assert "待研发确认" in new_action

    def test_tap_no_label_uses_placeholder(self):
        new_action = VisionAIReverser._enforce_tap_not_swipe("", "向左滑动")
        assert "该元素" in new_action

    def test_click_slider_noun_not_flagged(self):
        # 反例：名词"滑块"不应触发（动作本身是点击）。
        action = "点击音量滑块右侧的展开箭头"
        assert VisionAIReverser._enforce_tap_not_swipe("展开箭头", action) == action

    def test_normal_tap_action_unchanged(self):
        action = "点击WLAN进入无线网络设置"
        assert VisionAIReverser._enforce_tap_not_swipe("WLAN", action) == action

    def test_reverse_op_rewrites_tap_described_as_swipe(self, tmp_path):
        # 集成：tap 反推成滑动 → reverse_op 返回点击语义（label_source 仍为 ai，ai_raw 保留原文）。
        payload = {
            "label": "Alarm音量滑块",
            "action": "向右滑动Alarm音量滑块，将闹铃音量调高",
            "assertion": "Alarm音量滑块位置向右移动",
        }
        client = FakeClient(responder_json(payload))
        reverser = VisionAIReverser(client=client, model="glm-4.5v", max_retries=1)
        run_dir = make_run_dir(tmp_path, [tap_op()])
        marked = run_dir / "screenshots_marked" / "op_001.png"
        reverser.mark_image(run_dir / "screenshots" / "op_001.png", marked, tap_op())
        result = reverser.reverse_op(
            tap_op(), marked, run_dir / "screenshots" / "op_000_initial.png"
        )
        assert result.label_source == "ai"
        assert result.action.startswith("点击")
        assert "待研发确认" in result.action
        assert result.ai_raw["action"] == "向右滑动Alarm音量滑块，将闹铃音量调高"

    def test_reverse_op_swipe_action_for_swipe_op_unchanged(self, tmp_path):
        # 反例：swipe 操作的滑动文案不受影响（守卫只作用于 tap）。
        payload = {
            "label": "通知音量滑块",
            "action": "在通知音量滑块上向右滑动",
            "assertion": "通知音量滑块位置向右移动",
        }
        client = FakeClient(responder_json(payload))
        reverser = VisionAIReverser(client=client, model="glm-4.5v", max_retries=1)
        run_dir = make_run_dir(tmp_path, [swipe_op()])
        marked = run_dir / "screenshots_marked" / "op_001.png"
        reverser.mark_image(run_dir / "screenshots" / "op_001.png", marked, swipe_op())
        result = reverser.reverse_op(
            swipe_op(), marked, run_dir / "screenshots" / "op_000_initial.png"
        )
        assert result.action == "在通知音量滑块上向右滑动"


# ============================================================================
# 「点击前识别帧」策略（方案①）：tap/longpress 把点击标记打在前一帧（点击前、目标
# 元素仍在）上作为识别主图，解决抬手截图丢失"点击瞬间画面"导致 tap 反推不准的问题。
# ============================================================================


def _images_b64_from_call(kwargs) -> list[str]:
    """从 FakeClient 记录的一次 create kwargs 里抽出按序的图片 base64 列表。"""
    out: list[str] = []
    for part in kwargs["messages"][0]["content"]:
        if part.get("type") == "image_url":
            url = part["image_url"]["url"]
            out.append(url.split(",", 1)[1])  # 去掉 data:image/png;base64, 前缀
    return out


class TestClickPreFrameStrategy:
    def test_tap_marks_prev_frame_and_records_path(self, tmp_path):
        # reverse() 对 tap 生成「点击前+标记」识别图 op_NNN_prev.png，并写入 ai_calls。
        payload = {"label": "展开箭头", "action": "点击展开箭头展开面板", "assertion": "弹出完整面板"}
        client = FakeClient(responder_json(payload))
        reverser = VisionAIReverser(client=client, model="glm-4.5v", max_retries=1)
        run_dir = make_run_dir(tmp_path, [tap_op(1107, 1856)])

        steps, ai_calls = reverser.reverse(run_dir)

        marked_prev = run_dir / "screenshots_marked" / "op_001_prev.png"
        assert marked_prev.is_file()
        assert marked_prev.read_bytes().startswith(b"\x89PNG")  # 合法 PNG
        assert ai_calls[0]["marked_prev_frame"] is not None
        assert Path(ai_calls[0]["marked_prev_frame"]).name == "op_001_prev.png"

    def test_swipe_has_no_marked_prev_frame(self, tmp_path):
        # swipe 不走点击前识别帧（方向箭头 + 滚动后内容均在当前帧）。
        payload = {"label": "列表", "action": "向上滑动浏览", "assertion": "下方露出更多项"}
        client = FakeClient(responder_json(payload))
        reverser = VisionAIReverser(client=client, model="glm-4.5v", max_retries=1)
        run_dir = make_run_dir(tmp_path, [swipe_op()])

        steps, ai_calls = reverser.reverse(run_dir)

        assert not (run_dir / "screenshots_marked" / "op_001_prev.png").exists()
        assert ai_calls[0]["marked_prev_frame"] is None

    def test_reverse_op_tap_feeds_marked_prev_as_first_image(self, tmp_path):
        # 单元级：tap 提供 marked_prev 时，喂给 AI 的第 1 张图就是 marked_prev 的字节。
        from PIL import Image as _Image

        shots = tmp_path / "screenshots"
        marked = tmp_path / "screenshots_marked"
        shots.mkdir(parents=True, exist_ok=True)
        marked.mkdir(parents=True, exist_ok=True)
        # 用不同颜色/尺寸构造可区分字节的图片。
        _Image.new("RGB", (100, 200), (10, 20, 30)).save(shots / "op_000_initial.png", "PNG")
        _Image.new("RGB", (100, 200), (200, 100, 50)).save(shots / "op_001.png", "PNG")
        prev = shots / "op_000_initial.png"
        curr = shots / "op_001.png"
        marked_curr = marked / "op_001.png"
        marked_prev = marked / "op_001_prev.png"

        payload = {"label": "X", "action": "点击 X", "assertion": "界面变化"}
        client = FakeClient(responder_json(payload))
        reverser = VisionAIReverser(client=client, model="glm-4.5v", max_retries=1)
        op = tap_op(50, 100)
        reverser.mark_image(curr, marked_curr, op)
        reverser.mark_image(prev, marked_prev, op)

        reverser.reverse_op(op, marked_curr, prev, curr, marked_prev_png=marked_prev)

        imgs = _images_b64_from_call(client.calls[0])
        assert len(imgs) == 3  # [marked_prev, marked_curr, curr_unmarked]
        import base64 as _b64
        assert imgs[0] == _b64.b64encode(marked_prev.read_bytes()).decode("utf-8")
        # 第1张不是干净前帧（已带标记，字节不同于 prev 原图）。
        assert imgs[0] != _b64.b64encode(prev.read_bytes()).decode("utf-8")

    def test_reverse_op_tap_falls_back_to_prev_when_no_marked_prev(self, tmp_path):
        # marked_prev 缺失时回退用干净前帧作第 1 张图（兼容旧行为）。
        from PIL import Image as _Image
        import base64 as _b64

        shots = tmp_path / "screenshots"
        marked = tmp_path / "screenshots_marked"
        shots.mkdir(parents=True, exist_ok=True)
        marked.mkdir(parents=True, exist_ok=True)
        _Image.new("RGB", (100, 200), (10, 20, 30)).save(shots / "op_000_initial.png", "PNG")
        _Image.new("RGB", (100, 200), (200, 100, 50)).save(shots / "op_001.png", "PNG")
        prev = shots / "op_000_initial.png"
        curr = shots / "op_001.png"
        marked_curr = marked / "op_001.png"

        payload = {"label": "X", "action": "点击 X", "assertion": "界面变化"}
        client = FakeClient(responder_json(payload))
        reverser = VisionAIReverser(client=client, model="glm-4.5v", max_retries=1)
        op = tap_op(50, 100)
        reverser.mark_image(curr, marked_curr, op)

        reverser.reverse_op(op, marked_curr, prev, curr, marked_prev_png=None)

        imgs = _images_b64_from_call(client.calls[0])
        assert imgs[0] == _b64.b64encode(prev.read_bytes()).decode("utf-8")


# ============================================================================
# 429 限流退避：账号级 429/智谱1305 限流时，单步反推用更长退避骑过限流窗口，避免一次
# 打回就降级成坐标兜底（复现 systemui op6 failed_reason=rate_limit）。
# ============================================================================


class TestRateLimitBackoff:
    def test_rate_limit_uses_longer_backoff_than_generic(self):
        # rate_limit 退避（5/10/20…）显著长于普通错误（1/2/4…）。
        rl = vr.VisionAIReverser._retry_backoff_seconds(0, "rate_limit")
        api = vr.VisionAIReverser._retry_backoff_seconds(0, "api_error")
        assert rl > api
        # 含抖动，attempt0 的 rate_limit 退避约在 5s±15%。
        assert 4.0 <= rl <= 6.0
        assert 0.8 <= api <= 1.2

    def test_rate_limit_backoff_capped(self):
        # 大 attempt 退避被 RATE_LIMIT_BACKOFF_CAP 封顶（默认 30，+抖动上限 ~34.5）。
        d = vr.VisionAIReverser._retry_backoff_seconds(10, "rate_limit")
        assert d <= vr.RATE_LIMIT_BACKOFF_CAP * 1.15 + 0.001

    def test_rate_limit_message_detection(self):
        assert vr.VisionAIReverser._is_rate_limit_message("APIError: 429 Too Many Requests")
        assert vr.VisionAIReverser._is_rate_limit_message("error code 1305 配额")
        assert vr.VisionAIReverser._is_rate_limit_message("请求过于频繁")
        assert not vr.VisionAIReverser._is_rate_limit_message("APIError: 500 internal")
        assert not vr.VisionAIReverser._is_rate_limit_message("")

    def test_default_max_retries_at_least_3(self):
        # 默认重试次数提高，给 429 更多骑过窗口的机会（可经环境变量覆盖）。
        assert vr.DEFAULT_MAX_RETRIES >= 3

    def test_api_error_with_429_message_classified_rate_limit(self, tmp_path):
        # 异常文案含 429 时按消息归类为 rate_limit（走通用 Exception 分支；max_retries=1 不 sleep）。
        def _responder(idx, kwargs):
            raise ValueError("429 too many requests")

        client = FakeClient(_responder)
        reverser = VisionAIReverser(client=client, model="glm-4.5v", max_retries=1)
        run_dir = make_run_dir(tmp_path, [tap_op()])
        steps, ai_calls = reverser.reverse(run_dir)
        assert steps[0].label_source == "none"
        assert steps[0].failed_reason == "rate_limit"

    def test_generic_error_without_429_classified_api_error(self, tmp_path):
        # 普通异常（无限流特征）仍归类 api_error，不误判为 rate_limit。
        def _responder(idx, kwargs):
            raise ValueError("connection reset by peer")

        client = FakeClient(_responder)
        reverser = VisionAIReverser(client=client, model="glm-4.5v", max_retries=1)
        run_dir = make_run_dir(tmp_path, [tap_op()])
        steps, _ = reverser.reverse(run_dir)
        assert steps[0].failed_reason == "api_error"


# ============================================================================
# JSON 抢救：模型偶发返回畸形/截断 JSON 时，正则抠出 label/action/assertion，避免一次
# 解析失败就把整步降级为坐标兜底（复现 systemui 重跑时 op2 的 json_parse_error）。
# ============================================================================


class TestJsonSalvage:
    def test_salvage_extracts_fields_from_malformed_json(self):
        # 缺右花括号 + 尾随逗号的畸形 JSON，仍能抠出三字段。
        raw = '{"label": "音乐图标", "action": "点击音乐图标，进入声音设置界面", "assertion": "显示声音设置界面",'
        out = vr._salvage_json_fields(raw)
        assert out["label"] == "音乐图标"
        assert out["action"] == "点击音乐图标，进入声音设置界面"
        assert out["assertion"] == "显示声音设置界面"

    def test_salvage_handles_escaped_quotes(self):
        raw = '{"action": "点击\\"完成\\"按钮", "label": "x"}'
        out = vr._salvage_json_fields(raw)
        assert out["action"] == '点击"完成"按钮'

    def test_salvage_empty_when_no_fields(self):
        assert vr._salvage_json_fields("这是一段完全不含字段的文本") == {}
        assert vr._salvage_json_fields("") == {}

    def test_reverse_op_salvages_malformed_json_instead_of_fallback(self, tmp_path):
        # 集成：AI 返回畸形 JSON（无法整体解析）→ 抢救出字段，label_source 仍为 ai，不降级。
        malformed = '{"label": "完成按钮", "action": "点击完成按钮，返回主屏幕", "assertion": "主屏幕显示"'
        client = FakeClient(responder_text(malformed))
        reverser = VisionAIReverser(client=client, model="glm-4.5v", max_retries=1)
        run_dir = make_run_dir(tmp_path, [tap_op()])
        marked = run_dir / "screenshots_marked" / "op_001.png"
        reverser.mark_image(run_dir / "screenshots" / "op_001.png", marked, tap_op())
        result = reverser.reverse_op(
            tap_op(), marked, run_dir / "screenshots" / "op_000_initial.png"
        )
        assert result.label_source == "ai"
        assert result.failed_reason is None
        assert result.action == "点击完成按钮，返回主屏幕"
        assert result.ai_raw.get("_salvaged") is True

    def test_reverse_op_still_fallbacks_when_no_salvageable_fields(self, tmp_path):
        # 完全无字段的非 JSON 文本仍走 json_parse_error 兜底（不误判）。
        client = FakeClient(responder_text("抱歉，我无法识别这张图片的内容。"))
        reverser = VisionAIReverser(client=client, model="glm-4.5v", max_retries=1)
        run_dir = make_run_dir(tmp_path, [tap_op()])
        steps, _ = reverser.reverse(run_dir)
        assert steps[0].label_source == "none"
        assert steps[0].failed_reason == "json_parse_error"
