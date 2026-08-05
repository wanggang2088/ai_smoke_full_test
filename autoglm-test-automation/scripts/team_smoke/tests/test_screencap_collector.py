"""ScreencapCollector 单元测试（device-record-vision-ai-cases 任务 1.3）。

被测对象：``scripts/team_smoke/record_case.py`` 的 ``ScreencapCollector``（已实现）。
全程 mock adb（``subprocess.run``）与 ``EventCapture`` / ``FingerprintCollector``，
不触真机、不调任何 AI。

覆盖验收项：
  - R1.1：collect / 构造过程不实例化任何 AI 客户端（ScreencapCollector 不依赖 openai）。
  - R1.2 / R1.5：Run_Dir 产物清单含 ``op_000_initial.png`` 与两份 json，**不含** cases.yaml。
  - R1.6 / R1.7：设备未连接 / 采集中断连，错误信息含设备序列号。
  - R1.8：单次 screencap 失败（非零 / 非 PNG / 超时）→ 对应 op ``screenshot=None``
    且不中断后续录制。

_Requirements: 1.1, 1.2, 1.5, 1.6, 1.7, 1.8_
"""

import dataclasses
import json
import subprocess
import sys
from pathlib import Path

# 测试位于 scripts/team_smoke/tests/ —— 把工程根（parents[3]）加入 sys.path，
# 与既有 scripts/team_smoke/test_record_case.py（parents[2]）的导入风格一致，
# 保证 `from scripts.team_smoke.record_case import ...` 与 `autoglm_test` 可被解析。
sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

import pytest

from scripts.team_smoke.record_case import (
    INITIAL_SCREENSHOT_NAME,
    DeviceConnectionError,
    DeviceNotFoundError,
    EnvironmentFingerprint,
    Operation,
    OperationSequence,
    OpType,
    ScreencapCollector,
    TouchDeviceProfile,
)

# 合法 PNG：以魔术字节开头（screencap 仅校验 `\x89PNG` 前缀）。
_PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
_SERIAL = "EMU-SERIAL-001"


# ---------------------------------------------------------------------------
# 测试替身（不触真机 / 不调 AI）
# ---------------------------------------------------------------------------


def _profile() -> TouchDeviceProfile:
    """合成触摸设备 profile（仅占位，collect 不真正用其换算）。"""
    return TouchDeviceProfile(
        node="/dev/input/event3",
        abs_x_min=0,
        abs_x_max=1080,
        abs_y_min=0,
        abs_y_max=2400,
        screen_w=1080,
        screen_h=2400,
    )


def _ops(n: int) -> list[Operation]:
    """合成 n 个抬手操作。"""
    return [Operation(op_type=OpType.TAP, x=100 + i, y=200 + i, timestamp=float(i)) for i in range(n)]


class _FakeFingerprintCollector:
    """替身指纹采集器：返回固定指纹（含传入 serial），不触 adb。"""

    def __init__(self, fp: EnvironmentFingerprint | None = None) -> None:
        self._fp = fp or EnvironmentFingerprint(
            brand_os="HIOS", brand="Tecno", chip="MTK", resolution="1080x2400"
        )
        self.calls: list[str] = []

    def collect(self, serial: str) -> EnvironmentFingerprint:
        self.calls.append(serial)
        return dataclasses.replace(self._fp, serial=serial)


class _FakeEventCapture:
    """替身事件采集器：start/poll/stop 三段式，注入合成 OperationSequence。

    - ``start`` 可注入异常（模拟 R1.6 设备未连接）。
    - ``poll`` 首次调用把全部合成 op 产出后抛 KeyboardInterrupt，确定性结束
      collect 的 poll 循环（真实录制由 Ctrl+C 结束）。
    - ``stop`` 返回携带同一批 op 的 OperationSequence，可注入 ``error``（R1.7）。
    """

    def __init__(
        self,
        operations: list[Operation],
        *,
        start_exc: Exception | None = None,
        stop_error: Exception | None = None,
    ) -> None:
        self._ops = list(operations)
        self._start_exc = start_exc
        self._stop_error = stop_error
        self.started = False
        self.stopped = False
        self.start_profile: TouchDeviceProfile | None = None
        self._polled = 0

    def start(self, prof: TouchDeviceProfile | None = None) -> None:
        self.started = True
        self.start_profile = prof
        if self._start_exc is not None:
            raise self._start_exc

    def poll(self):
        self._polled += 1
        if self._polled == 1:
            for op in self._ops:
                yield op
            raise KeyboardInterrupt  # 确定性结束 collect 的 while 循环
        return iter(())

    def stop(self) -> OperationSequence:
        self.stopped = True
        return OperationSequence(operations=list(self._ops), error=self._stop_error)


def _install_run(monkeypatch, results: list[str]) -> dict:
    """把 ``record_case.subprocess.run`` 替换为受控替身。

    ``results`` 每个元素决定第 k 次 screencap 的结果：
      - "ok"      → rc=0 + 合法 PNG 字节；
      - "fail"    → rc=1（adb 失败）；
      - "notpng"  → rc=0 但内容非 PNG；
      - "timeout" → 抛 subprocess.TimeoutExpired。
    越界调用复用最后一个结果。返回含调用计数 / 命令记录的状态字典。
    """
    import scripts.team_smoke.record_case as rc

    state = {"n": 0, "commands": []}

    def _fake_run(cmd, *args, capture_output=False, timeout=None, **kwargs):
        idx = state["n"]
        state["n"] += 1
        state["commands"].append(cmd)
        item = results[idx] if idx < len(results) else (results[-1] if results else "ok")
        if item == "timeout":
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=timeout)
        if item == "fail":
            return subprocess.CompletedProcess(cmd, returncode=1, stdout=b"adb: error")
        if item == "notpng":
            return subprocess.CompletedProcess(cmd, returncode=0, stdout=b"NOTAPNG\x00")
        return subprocess.CompletedProcess(cmd, returncode=0, stdout=_PNG_BYTES)

    monkeypatch.setattr(rc.subprocess, "run", _fake_run)
    return state


def _collector(fp: _FakeFingerprintCollector | None = None) -> ScreencapCollector:
    return ScreencapCollector(fingerprint=fp or _FakeFingerprintCollector())


# ===========================================================================
# screencap() —— adb 成功 / 失败 / 超时（R1.8 失败语义底座）
# ===========================================================================


class TestScreencap:
    def test_success_writes_png_and_returns_true(self, monkeypatch, tmp_path):
        _install_run(monkeypatch, ["ok"])
        dst = tmp_path / "screenshots" / "op_001.png"
        assert _collector().screencap(_SERIAL, dst) is True
        assert dst.exists()
        assert dst.read_bytes() == _PNG_BYTES

    def test_nonzero_returncode_returns_false_no_file(self, monkeypatch, tmp_path):
        _install_run(monkeypatch, ["fail"])
        dst = tmp_path / "screenshots" / "op_001.png"
        assert _collector().screencap(_SERIAL, dst) is False
        assert not dst.exists()

    def test_non_png_payload_returns_false_no_file(self, monkeypatch, tmp_path):
        _install_run(monkeypatch, ["notpng"])
        dst = tmp_path / "screenshots" / "op_001.png"
        assert _collector().screencap(_SERIAL, dst) is False
        assert not dst.exists()

    def test_timeout_returns_false_without_raising(self, monkeypatch, tmp_path):
        _install_run(monkeypatch, ["timeout"])
        dst = tmp_path / "screenshots" / "op_001.png"
        # 不抛异常、返回 False（R1.8 兜底）。
        assert _collector().screencap(_SERIAL, dst) is False
        assert not dst.exists()

    def test_command_targets_serial(self, monkeypatch, tmp_path):
        state = _install_run(monkeypatch, ["ok"])
        _collector().screencap(_SERIAL, tmp_path / "s.png")
        cmd = state["commands"][0]
        assert cmd[:4] == ["adb", "-s", _SERIAL, "exec-out"]


class TestRecordInitialScreenshot:
    def test_success_returns_fixed_path_and_writes_file(self, monkeypatch, tmp_path):
        _install_run(monkeypatch, ["ok"])
        path = _collector().record_initial_screenshot(_SERIAL, tmp_path)
        assert path == tmp_path / "screenshots" / INITIAL_SCREENSHOT_NAME
        assert path.exists()

    def test_failure_returns_path_but_no_file_no_raise(self, monkeypatch, tmp_path):
        _install_run(monkeypatch, ["fail"])
        path = _collector().record_initial_screenshot(_SERIAL, tmp_path)
        # 失败仍返回目标路径，文件不存在，不抛（R1.8）。
        assert path.name == INITIAL_SCREENSHOT_NAME
        assert not path.exists()


# ===========================================================================
# R1.1：不依赖 / 不实例化任何 AI 客户端
# ===========================================================================


class TestNoAIClient:
    def test_dataclass_has_no_ai_client_field(self):
        names = {f.name for f in dataclasses.fields(ScreencapCollector)}
        # 仅事件/设备相关可注入依赖，绝无 AI 客户端字段。
        assert names == {"spawn", "list_devices", "fingerprint"}
        forbidden = ("client", "openai", "ai", "model", "llm")
        assert not any(tok in n.lower() for n in names for tok in forbidden)

    def test_collect_runs_without_any_ai_client(self, monkeypatch, tmp_path):
        # 构造与整条 collect 流程均无需传入 AI 客户端即可完成。
        _install_run(monkeypatch, ["ok"])
        capture = _FakeEventCapture(_ops(1))
        seq = _collector().collect(_SERIAL, _profile(), tmp_path, capture)
        assert len(seq.operations) == 1


# ===========================================================================
# R1.2 / R1.5：Run_Dir 产物清单（含 Initial + 两份 json，不含 cases.yaml）
# ===========================================================================


class TestCollectArtifacts:
    def test_artifacts_present_and_no_cases_yaml(self, monkeypatch, tmp_path):
        _install_run(monkeypatch, ["ok"])
        fp = _FakeFingerprintCollector()
        capture = _FakeEventCapture(_ops(2))

        seq = ScreencapCollector(fingerprint=fp).collect(_SERIAL, _profile(), tmp_path, capture)

        # R1.2：Initial_Screenshot 落盘且文件名固定。
        initial = tmp_path / "screenshots" / INITIAL_SCREENSHOT_NAME
        assert initial.exists()

        # R1.3/R1.5：每个 op 一张截图。
        assert (tmp_path / "screenshots" / "op_001.png").exists()
        assert (tmp_path / "screenshots" / "op_002.png").exists()

        # R1.5：两份 json 落盘。
        assert (tmp_path / "operation_sequences.json").exists()
        assert (tmp_path / "fingerprints.json").exists()

        # R1.5：录制阶段不写 cases.yaml（YAML 生成由 record_to_yaml.py 离线完成）。
        assert not (tmp_path / "cases.yaml").exists()

        # 指纹采集被调用且关联到序列。
        assert fp.calls == [_SERIAL]
        assert seq.fingerprint is not None
        assert seq.fingerprint.serial == _SERIAL

    def test_operation_sequences_json_content(self, monkeypatch, tmp_path):
        _install_run(monkeypatch, ["ok"])
        capture = _FakeEventCapture(_ops(2))
        ScreencapCollector(fingerprint=_FakeFingerprintCollector()).collect(
            _SERIAL, _profile(), tmp_path, capture
        )

        payload = json.loads((tmp_path / "operation_sequences.json").read_text(encoding="utf-8"))
        assert payload["meta"]["operation_count"] == 2
        assert payload["meta"]["error"] is None
        seq_dump = payload["operation_sequences"][0]
        shots = [op["screenshot"] for op in seq_dump["operations"]]
        assert [Path(s).name for s in shots] == ["op_001.png", "op_002.png"]

    def test_screenshot_paths_backfilled_on_operations(self, monkeypatch, tmp_path):
        _install_run(monkeypatch, ["ok"])
        capture = _FakeEventCapture(_ops(2))
        seq = ScreencapCollector(fingerprint=_FakeFingerprintCollector()).collect(
            _SERIAL, _profile(), tmp_path, capture
        )
        assert Path(seq.operations[0].screenshot).name == "op_001.png"
        assert Path(seq.operations[1].screenshot).name == "op_002.png"
        assert capture.started and capture.stopped


# ===========================================================================
# R1.6 / R1.7：设备未连接 / 采集中断连，错误信息含 serial
# ===========================================================================


class TestDeviceErrors:
    def test_device_not_found_propagates_with_serial(self, monkeypatch, tmp_path):
        # R1.6：序列号不在线 → EventCapture.start 抛 DeviceNotFoundError（含 serial）。
        _install_run(monkeypatch, ["ok"])  # initial screenshot 用
        capture = _FakeEventCapture(_ops(1), start_exc=DeviceNotFoundError(_SERIAL))
        with pytest.raises(DeviceNotFoundError) as ei:
            _collector().collect(_SERIAL, _profile(), tmp_path, capture)
        assert _SERIAL in str(ei.value)

    def test_connection_lost_preserves_data_with_serial(self, monkeypatch, tmp_path):
        # R1.7：采集中断连 → stop 返回的序列 error 携带含 serial 的连接中断错误，
        # 已录数据与产物保留。
        _install_run(monkeypatch, ["ok"])
        err = DeviceConnectionError(f"采集过程中目标设备 adb 连接中断（设备序列号: {_SERIAL}）")
        capture = _FakeEventCapture(_ops(2), stop_error=err)

        seq = _collector().collect(_SERIAL, _profile(), tmp_path, capture)

        assert seq.error is err
        assert _SERIAL in str(seq.error)
        # 不丢数据：已录 op 与产物仍落盘。
        assert len(seq.operations) == 2
        assert (tmp_path / "operation_sequences.json").exists()
        payload = json.loads((tmp_path / "operation_sequences.json").read_text(encoding="utf-8"))
        assert _SERIAL in payload["meta"]["error"]


# ===========================================================================
# R1.8：单次 screencap 失败 → 该 op screenshot=None 且不中断后续录制
# ===========================================================================


class TestScreencapFailureFallback:
    def test_failed_and_timeout_caps_dont_interrupt(self, monkeypatch, tmp_path):
        # 调用序：0=initial(ok) 1=op1(ok) 2=op2(fail) 3=op3(timeout)。
        _install_run(monkeypatch, ["ok", "ok", "fail", "timeout"])
        capture = _FakeEventCapture(_ops(3))

        seq = _collector().collect(_SERIAL, _profile(), tmp_path, capture)

        # 录制未中断：3 个 op 全部保留。
        assert len(seq.operations) == 3
        # op1 成功留路径；op2（失败）/op3（超时）占位 None。
        assert Path(seq.operations[0].screenshot).name == "op_001.png"
        assert seq.operations[1].screenshot is None
        assert seq.operations[2].screenshot is None
        # 失败截图不写文件，但成功截图与 Initial 仍在。
        assert (tmp_path / "screenshots" / INITIAL_SCREENSHOT_NAME).exists()
        assert (tmp_path / "screenshots" / "op_001.png").exists()
        assert not (tmp_path / "screenshots" / "op_002.png").exists()
        assert not (tmp_path / "screenshots" / "op_003.png").exists()

    def test_all_caps_fail_still_records_all_ops(self, monkeypatch, tmp_path):
        # initial 与每个 op 截图全失败，操作记录数量不变（Property 1 雏形）。
        _install_run(monkeypatch, ["fail"])
        capture = _FakeEventCapture(_ops(3))
        seq = _collector().collect(_SERIAL, _profile(), tmp_path, capture)
        assert len(seq.operations) == 3
        assert all(op.screenshot is None for op in seq.operations)
        # 录制产物 json 仍落盘（不含 cases.yaml）。
        assert (tmp_path / "operation_sequences.json").exists()
        assert (tmp_path / "fingerprints.json").exists()
        assert not (tmp_path / "cases.yaml").exists()
