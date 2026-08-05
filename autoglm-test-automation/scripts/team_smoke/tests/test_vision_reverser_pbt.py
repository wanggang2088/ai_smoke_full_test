r"""VisionAIReverser 属性测试（device-record-vision-ai-cases，任务 2.5 / 2.6）。

覆盖两条 Correctness Property（design.md「Correctness Properties」）：

- **Property 3：双图链不断**（任务 2.5）—— 任意 N≥2 的操作序列，AI 调用传入的
  prev 路径 == ``screenshots/op_{N-1:03d}.png``（未标注原图）、curr 路径 ==
  ``screenshots_marked/op_{N:03d}.png``（标注图），op_1 的 prev ==
  ``screenshots/op_000_initial.png``。
- **Property 4：AI 失败兜底不丢步**（任务 2.6）—— 任意失败下标集合 K，输出 steps
  长度恒等于 op 数；K 内 step ``label_source=="none"`` + 坐标级 action +
  ``failed_reason`` ∈ {timeout, json_parse_error, api_error, rate_limit}；K 外
  step ``label_source=="ai"``；``ai_calls.json`` 第 i 条 ``failed_reason`` 与之一致。

全程 mock OpenAI 客户端与真机，不触网、不依赖 adb。Hypothesis @settings(max_examples=100)。

运行：``py -m pytest scripts\team_smoke\tests\test_vision_reverser_pbt.py -v --hypothesis-show-statistics``
"""
from __future__ import annotations

import json
import shutil
import sys
import tempfile
import types
from pathlib import Path

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from PIL import Image

# 把 team_smoke 目录加入 sys.path，便于 `import vision_reverser`（与 CLI 解耦）。
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import vision_reverser as vr  # noqa: E402

_FAIL_REASONS = ("timeout", "rate_limit", "api_error", "json_parse_error")
_VALID_REASONS = {"timeout", "json_parse_error", "api_error", "rate_limit"}


# ============================================================================
# 替身异常：把 vision_reverser 模块里 OpenAI 异常类替换为可零参构造的轻量子类，
# 便于在 mock client 里按失败类型 raise，触发 call_ai_vision 的 reason 归类。
# 用 module-scoped autouse fixture 安装 / 还原（module scope 不触发 hypothesis
# function_scoped_fixture 健康检查）。
# ============================================================================


class _FakeTimeout(Exception):
    pass


class _FakeRateLimit(Exception):
    pass


class _FakeAPIError(Exception):
    pass


@pytest.fixture(scope="module", autouse=True)
def _patch_ai_exceptions():
    orig = (vr.APITimeoutError, vr.RateLimitError, vr.APIError)
    vr.APITimeoutError = _FakeTimeout
    vr.RateLimitError = _FakeRateLimit
    vr.APIError = _FakeAPIError
    try:
        yield
    finally:
        vr.APITimeoutError, vr.RateLimitError, vr.APIError = orig


# ============================================================================
# Mock OpenAI 客户端（chat.completions.create），按 op 顺序逐条决定成功 / 抛错。
# ============================================================================


def _completion(content: str):
    """构造一个 OpenAI 兼容的 chat.completions 响应替身。"""
    msg = types.SimpleNamespace(content=content)
    choice = types.SimpleNamespace(message=msg)
    return types.SimpleNamespace(choices=[choice])


_OK_JSON = '{"label": "玻璃模式开关", "action": "打开玻璃模式开关", "assertion": "开关状态变为打开"}'


class _FakeCompletions:
    """按调用顺序消费 behaviors，模拟 valid JSON / 坏 JSON / 各类 API 异常。"""

    def __init__(self, behaviors):
        self._behaviors = behaviors
        self._idx = 0

    def create(self, **kwargs):
        kind, reason = self._behaviors[self._idx]
        self._idx += 1
        if kind == "ok":
            return _completion(_OK_JSON)
        if reason == "timeout":
            raise vr.APITimeoutError("mock timeout")
        if reason == "rate_limit":
            raise vr.RateLimitError("mock rate limit")
        if reason == "api_error":
            raise vr.APIError("mock api error")
        # json_parse_error：返回不含花括号的非法 JSON，触发 json.loads 失败。
        return _completion("这不是合法的JSON响应，没有任何花括号结构")


class _FakeChat:
    def __init__(self, behaviors):
        self.completions = _FakeCompletions(behaviors)


class _FakeClient:
    def __init__(self, behaviors):
        self.chat = _FakeChat(behaviors)


# ============================================================================
# 合成 Run_Dir 构造工具
# ============================================================================


def _make_png(path: Path, size=(80, 160)) -> None:
    Image.new("RGB", size, (200, 200, 200)).save(path, "PNG")


def _build_run_dir(operations: list[dict]) -> Path:
    """构造合法 Run_Dir：operation_sequences.json + 合法 PNG（initial + 每 op 一张）。"""
    run_dir = Path(tempfile.mkdtemp(prefix="vr_pbt_"))
    shots = run_dir / "screenshots"
    shots.mkdir(parents=True)
    _make_png(shots / "op_000_initial.png")
    for i in range(len(operations)):
        _make_png(shots / f"op_{i + 1:03d}.png")
    payload = {"operation_sequences": [{"operations": operations}]}
    (run_dir / "operation_sequences.json").write_text(
        json.dumps(payload, ensure_ascii=False), encoding="utf-8"
    )
    return run_dir


# ============================================================================
# Hypothesis 生成器
# ============================================================================


@st.composite
def _op(draw):
    """单个操作记录：tap/longpress/swipe，坐标在 1080×2400 内。"""
    op_type = draw(st.sampled_from(["tap", "longpress", "swipe"]))
    x = draw(st.integers(min_value=1, max_value=1079))
    y = draw(st.integers(min_value=1, max_value=2399))
    op = {"op_type": op_type, "x": x, "y": y}
    if op_type == "swipe":
        x2 = draw(st.integers(min_value=1, max_value=1079))
        y2 = draw(st.integers(min_value=1, max_value=2399))
        op["start"] = [x, y]
        op["end"] = [x2, y2]
        op["direction"] = draw(st.sampled_from(["up", "down", "left", "right"]))
    return op


@st.composite
def _ops_and_behaviors(draw):
    """操作序列（1..20）+ 逐 op 成功/失败行为；失败覆盖空集 / 全集 / 中间子集。"""
    operations = draw(st.lists(_op(), min_size=1, max_size=20))
    behaviors = []
    fail_set = set()
    for i in range(len(operations)):
        if draw(st.booleans()):
            reason = draw(st.sampled_from(_FAIL_REASONS))
            behaviors.append(("fail", reason))
            fail_set.add(i)
        else:
            behaviors.append(("ok", None))
    return operations, behaviors, fail_set


# ============================================================================
# Property 3：双图链不断（任务 2.5）
# ============================================================================


# Feature: device-record-vision-ai-cases, Property 3: 双图链不断
# Validates: Requirements 2.2, 2.7
@given(operations=st.lists(_op(), min_size=2, max_size=20))
@settings(max_examples=100, deadline=None, suppress_health_check=[HealthCheck.too_slow])
def test_property3_dual_image_chain_unbroken(operations):
    """任意 N≥2 序列：op_N 的 prev==screenshots/op_{N-1:03d}.png（未标注原图）、
    curr==screenshots_marked/op_{N:03d}.png（标注图）；op_1 的 prev==op_000_initial.png。

    通过 spy 替换 ``reverse_op`` 捕获其接收到的 (prev_unmarked_png, marked_curr_png)
    路径参数进行断言（不真正调用 AI）。
    """
    run_dir = _build_run_dir(operations)
    try:
        reverser = vr.VisionAIReverser(client=object(), model="glm-4.5v", max_retries=1)

        captured: list[tuple[Path, Path]] = []

        def _spy(op, marked_curr_png, prev_unmarked_png, curr_unmarked_png=None,
                 marked_prev_png=None):
            captured.append((Path(prev_unmarked_png), Path(marked_curr_png)))
            return vr.AIStepResult(
                label="x",
                action="y",
                assertion="z",
                label_source="ai",
                ai_raw={},
                failed_reason=None,
                duration_ms=1.0,
            )

        reverser.reverse_op = _spy  # type: ignore[method-assign]

        steps, _ = reverser.reverse(run_dir)

        n = len(operations)
        shots = run_dir / "screenshots"
        marked = run_dir / "screenshots_marked"

        assert len(steps) == n
        assert len(captured) == n

        for idx in range(n):
            num = idx + 1
            prev_path, curr_path = captured[idx]
            # curr 恒为标注图
            assert curr_path == marked / f"op_{num:03d}.png"
            # prev：op_1 取 initial，op_N≥2 取上一步未标注原图
            if num == 1:
                assert prev_path == shots / "op_000_initial.png"
            else:
                assert prev_path == shots / f"op_{num - 1:03d}.png"
    finally:
        shutil.rmtree(run_dir, ignore_errors=True)


# ============================================================================
# Property 4：AI 失败兜底不丢步（任务 2.6）
# ============================================================================


# Feature: device-record-vision-ai-cases, Property 4: AI 失败兜底不丢步
# Validates: Requirements 3.1, 3.2
@given(data=_ops_and_behaviors())
@settings(max_examples=100, deadline=None, suppress_health_check=[HealthCheck.too_slow])
def test_property4_ai_failure_fallback_preserves_steps(data):
    """任意失败下标集合 K：
    - 输出 steps 长度 == op 数；
    - K 内 step label_source=="none"、action 为坐标级、failed_reason ∈ 合法集；
    - K 外 step label_source=="ai"、failed_reason is None；
    - ai_calls.json 第 i 条 failed_reason 与 step 一致（K 内非空且属合法集，K 外为 None）。
    """
    operations, behaviors, fail_set = data
    run_dir = _build_run_dir(operations)
    try:
        # max_retries=1：单次尝试即失败，避免指数退避 sleep 拖慢 PBT。
        reverser = vr.VisionAIReverser(
            client=_FakeClient(behaviors), model="glm-4.5v", max_retries=1
        )
        steps, ai_calls = reverser.reverse(run_dir)

        n = len(operations)
        assert len(steps) == n
        assert len(ai_calls) == n

        for i in range(n):
            step = steps[i]
            call = ai_calls[i]
            if i in fail_set:
                expected_reason = behaviors[i][1]
                assert step.label_source == "none"
                assert step.failed_reason == expected_reason
                assert step.failed_reason in _VALID_REASONS
                # action 为坐标级降级文案
                assert step.action == reverser._coord_fallback_action(operations[i])
                # ai_calls.json 第 i 条 failed_reason 非空且与 step 一致
                assert call["failed_reason"] == expected_reason
                assert call["failed_reason"] in _VALID_REASONS
            else:
                assert step.label_source == "ai"
                assert step.failed_reason is None
                assert call["failed_reason"] is None
    finally:
        shutil.rmtree(run_dir, ignore_errors=True)
