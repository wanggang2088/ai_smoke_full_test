r"""ScreencapCollector 属性测试（PBT，任务 1.4 / 1.5）。

用 Hypothesis 对 ``record_case.ScreencapCollector`` 的录制行为做属性级验证，全程
mock adb / 真机 / 截图（不触真机、不调 AI）：

- **Property 1（任务 1.4）录制不丢已采操作**：任意 OperationSequence + 任意
  screencap 失败子集 K → 落盘 ``operation_sequences.json`` 的 op 数恒等于序列长度，
  失败位置 ``screenshot`` 字段置 None 占位、不丢 op。
  **Validates: Requirements 1.5, 1.8, 2.1**

- **Property 2（任务 1.5）首步 prev_frame 不缺**：ScreencapCollector 录制完成后，
  op_1 的 prev_frame 路径恒为 ``<run_dir>/screenshots/op_000_initial.png`` 且为合法
  PNG。**Validates: Requirements 1.2, 2.2**

mock 策略：
  - 注入 ``FakeEventCapture`` 替代真机事件采集——首次 ``poll()`` 一次性产出全部合成
    操作，二次 ``poll()`` 抛 ``KeyboardInterrupt`` 触发 collect 的「保险 (3)」结束录制。
  - 注入 ``FakeFingerprintCollector`` 替代 adb 指纹采集。
  - 用受控的 ``screencap`` 替身按失败子集 K 决定成功/失败：成功时写入由 PIL 生成的
    合法 PNG 字节，失败时返回 False（复刻 R1.8 兜底语义）。

环境：Windows + PowerShell，Python 调用命令为 ``py``。
"""

from __future__ import annotations

import io
import json
import sys
import tempfile
from pathlib import Path

from hypothesis import given, settings
from hypothesis import strategies as st
from PIL import Image

# 确保能 import 既有 scripts.team_smoke 包（包根在工程根目录，tests/ 在第 3 层之下）。
sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from scripts.team_smoke.record_case import (  # noqa: E402
    INITIAL_SCREENSHOT_NAME,
    EnvironmentFingerprint,
    Operation,
    OperationSequence,
    OpType,
    ScreencapCollector,
    swipe_direction,
)


# ============================================================================
# 测试替身（全 mock，不触真机 / adb / AI）
# ============================================================================


def _valid_png_bytes(width: int = 4, height: int = 4, color=(10, 20, 30)) -> bytes:
    """用 PIL 生成一张合法 PNG 的字节串（供 screencap 替身成功时写盘）。"""
    buf = io.BytesIO()
    Image.new("RGB", (width, height), color).save(buf, format="PNG")
    return buf.getvalue()


_VALID_PNG = _valid_png_bytes()


class FakeFingerprintCollector:
    """指纹采集替身：直接返回固定指纹，不触 adb。"""

    def collect(self, serial: str) -> EnvironmentFingerprint:  # noqa: D401
        return EnvironmentFingerprint(
            brand_os="HIOS",
            brand="Tecno",
            chip="MTK",
            resolution="1080x2400",
            serial=serial,
        )


class FakeEventCapture:
    """EventCapture 替身：注入合成 OperationSequence，驱动 collect 的 poll 循环。

    - ``start`` / ``stop`` 为最小实现；``stop`` 返回注入的序列对象（与真实
      EventCapture 一致，由 collect 回填截图路径与指纹）。
    - ``poll`` 首次产出全部操作，二次抛 ``KeyboardInterrupt``，触发 collect 的
      「保险 (3)」结束录制（真机里由 Ctrl+C 触发）。
    """

    def __init__(self, sequence: OperationSequence) -> None:
        self._sequence = sequence
        self._poll_count = 0

    def start(self, profile) -> None:  # noqa: ANN001, D401
        return None

    def poll(self):
        self._poll_count += 1
        if self._poll_count == 1:
            return iter(list(self._sequence.operations))
        raise KeyboardInterrupt

    def stop(self) -> OperationSequence:
        return self._sequence


def _make_screencap(fail_op_indices: set[int], *, initial_ok: bool = True):
    """构造受控 screencap 替身（绑定到实例后覆盖 ``ScreencapCollector.screencap``）。

    :param fail_op_indices: 0-based 操作下标集合，命中则该次截图失败（返回 False）。
    :param initial_ok: Initial_Screenshot 是否成功（默认成功，写合法 PNG）。
    """

    def _screencap(serial: str, dst_path: Path, timeout: int = 15) -> bool:
        dst_path = Path(dst_path)
        name = dst_path.name
        if name == INITIAL_SCREENSHOT_NAME:
            if not initial_ok:
                return False
        else:
            # 文件名形如 op_NNN.png（1-based），映射回 0-based 操作下标。
            num = int(name[len("op_") : -len(".png")])
            if (num - 1) in fail_op_indices:
                return False
        dst_path.parent.mkdir(parents=True, exist_ok=True)
        dst_path.write_bytes(_VALID_PNG)
        return True

    return _screencap


def _build_collector(fail_op_indices: set[int], *, initial_ok: bool = True) -> ScreencapCollector:
    """组装一个全 mock 的 ScreencapCollector（指纹替身 + 受控 screencap）。"""
    collector = ScreencapCollector(fingerprint=FakeFingerprintCollector())
    # 覆盖实例方法为受控替身（dataclass 非 frozen，实例属性遮蔽同名方法）。
    collector.screencap = _make_screencap(fail_op_indices, initial_ok=initial_ok)  # type: ignore[assignment]
    return collector


# ============================================================================
# 生成器策略
# ============================================================================

# 坐标在 1080×2400 屏幕内。
_X = st.integers(min_value=0, max_value=1079)
_Y = st.integers(min_value=0, max_value=2399)
_OP_TYPES = [OpType.TAP, OpType.LONGPRESS, OpType.SWIPE]


@st.composite
def _operations(draw, min_ops: int = 1, max_ops: int = 20) -> list[Operation]:
    """生成 1..N 条任意操作（tap / longpress / swipe，坐标在 1080×2400 内）。"""
    n = draw(st.integers(min_value=min_ops, max_value=max_ops))
    ops: list[Operation] = []
    for i in range(n):
        op_type = draw(st.sampled_from(_OP_TYPES))
        ts = float(i + 1)
        if op_type is OpType.SWIPE:
            x1 = draw(_X)
            y1 = draw(_Y)
            x2 = draw(_X)
            y2 = draw(_Y)
            ops.append(
                Operation(
                    op_type=op_type,
                    start=(x1, y1),
                    end=(x2, y2),
                    direction=swipe_direction((x1, y1), (x2, y2)),
                    timestamp=ts,
                )
            )
        else:
            ops.append(
                Operation(op_type=op_type, x=draw(_X), y=draw(_Y), timestamp=ts)
            )
    return ops


@st.composite
def _ops_with_failures(draw):
    """生成 (操作列表, 失败下标子集 K)；K 覆盖空集 / 全集 / 中间任意子集。"""
    ops = draw(_operations())
    n = len(ops)
    fail = draw(st.sets(st.integers(min_value=0, max_value=n - 1)))
    return ops, fail


# ============================================================================
# Property 1（任务 1.4）：录制不丢已采操作
# ============================================================================


# Feature: device-record-vision-ai-cases, Property 1: 录制不丢已采操作
@given(data=_ops_with_failures())
@settings(max_examples=100, deadline=None)
def test_recording_preserves_all_operations(data):
    """任意 OperationSequence + 任意 screencap 失败子集 K →

    落盘 operation_sequences.json 的 op 数恒等于序列长度；失败位置 screenshot=None
    占位、不丢 op；成功位置 screenshot 指向实际落盘 PNG。

    Validates: Requirements 1.5, 1.8, 2.1
    """
    ops, fail = data
    n = len(ops)

    with tempfile.TemporaryDirectory() as tmp:
        run_dir = Path(tmp)
        sequence = OperationSequence(operations=ops)
        capture = FakeEventCapture(sequence)
        collector = _build_collector(fail)

        result = collector.collect(
            serial="FAKE-SERIAL",
            profile=None,  # ScreencapCollector.collect 不使用 profile 细节（交由 capture）
            run_dir=run_dir,
            capture=capture,
        )

        # 返回序列操作数不变（不丢已采操作）。
        assert len(result.operations) == n

        # 落盘 JSON 的 op 数 == 序列长度。
        seq_json = run_dir / "operation_sequences.json"
        assert seq_json.exists()
        payload = json.loads(seq_json.read_text(encoding="utf-8"))
        recorded_ops = payload["operation_sequences"][0]["operations"]
        assert len(recorded_ops) == n
        assert payload["meta"]["operation_count"] == n

        # 失败位置 screenshot 置 None（占位、不丢 op）；成功位置指向实际 PNG 文件。
        for idx, rec in enumerate(recorded_ops):
            if idx in fail:
                assert rec["screenshot"] is None
            else:
                shot = rec["screenshot"]
                assert shot is not None
                shot_path = Path(shot)
                assert shot_path.name == f"op_{idx + 1:03d}.png"
                assert shot_path.exists()


# ============================================================================
# Property 2（任务 1.5）：首步 prev_frame 不缺
# ============================================================================


# Feature: device-record-vision-ai-cases, Property 2: 首步 prev_frame 不缺
@given(ops=_operations())
@settings(max_examples=100)
def test_initial_screenshot_is_valid_png_for_op1_prev_frame(ops):
    """ScreencapCollector 录制完成后，op_1 的 prev_frame 路径恒为

    ``<run_dir>/screenshots/op_000_initial.png`` 且为合法 PNG。

    Validates: Requirements 1.2, 2.2
    """
    with tempfile.TemporaryDirectory() as tmp:
        run_dir = Path(tmp)
        sequence = OperationSequence(operations=ops)
        capture = FakeEventCapture(sequence)
        collector = _build_collector(set(), initial_ok=True)

        collector.collect(
            serial="FAKE-SERIAL",
            profile=None,
            run_dir=run_dir,
            capture=capture,
        )

        # 路径恒为 <run_dir>/screenshots/op_000_initial.png（与 VisionAIReverser
        # 反推 op_1 prev_frame 的取值一致：screenshots_dir / "op_000_initial.png"）。
        assert INITIAL_SCREENSHOT_NAME == "op_000_initial.png"
        expected = run_dir / "screenshots" / INITIAL_SCREENSHOT_NAME
        assert expected.exists()

        # 必须是合法 PNG。
        with Image.open(expected) as img:
            img.verify()
        with Image.open(expected) as img2:
            assert img2.format == "PNG"
