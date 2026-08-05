r"""真机行为录制生成冒烟用例工具（record_case.py）。

「方式三：真机行为录制」——研发工程师在真机上手动走一遍操作，本工具通过 adb
抓取触摸事件流、按抬手反推真实命中控件、采集设备环境指纹，最终反推出对齐
YAML用例Schema规范、可通过 ``validate_suite`` 的合规冒烟用例 YAML（方案 B：单一
用例内含 ``platform_branches`` 平台分支），替代复杂用例的 AI 盲生成。

复用既有工具链，不另起炉灶：
  - 控件解析复用 ``scripts/team_smoke/dump_ui.py`` 的 ``parse_nodes`` / ``dump_xml``；
  - 物理操作复用 ``autoglm_test/runner.py`` 的 ``@adb:`` 直通指令族；
  - 产物校验复用 ``autoglm_test/loader.py`` 的 ``validate_suite``。

环境：Windows + PowerShell，Python 调用命令为 ``py``。

本模块当前为骨架（数据模型 + 组件空壳签名），各组件逻辑由后续任务实现。

设计依据：.kiro/specs/device-record-case-generation/design.md
"""

from __future__ import annotations

import dataclasses
import json
import logging
import queue
import random
import re
import subprocess
import sys
import threading
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import Callable, Iterable, Iterator, List, Optional, Protocol

import yaml

# 直接运行 / 作为脚本导入时，确保能 import 既有 autoglm_test 包（包根在工程根目录）。
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

# 复用既有异常类型，不重复定义。
from autoglm_test.exceptions import DeviceConnectionError  # noqa: E402,F401

# 复用既有 @adb: 双引号 YAML representer（generate_cases.py 方式二已实现），
# 禁止另起炉灶重写 representer（project-rules §6 / 禁止另起炉灶）。
# generate_cases.py 位于工程根（parents[2]，已在 sys.path），其顶层仅定义函数 /
# 类，无重副作用（openai/dotenv 导入均 try/except 兜底），故直接 import 复用其
# `_AdbQuotingDumper`（SafeDumper 子类，对以 "@adb:" 开头的字符串用双引号输出）。
try:  # pragma: no cover - 导入路径择优，二者等价
    from generate_cases import _AdbQuotingDumper  # noqa: E402
except Exception:  # noqa: BLE001  pragma: no cover - 极端环境兜底
    _AdbQuotingDumper = None  # type: ignore[assignment,misc]

# 复用既有控件树解析（dump_ui.py 与本模块同目录），不重复实现（R4.4）。
# 兼容两种导入路径：作为包导入（scripts.team_smoke.dump_ui）/ 作为脚本直接运行（dump_ui）。
try:  # pragma: no cover - 导入路径择优，二者等价
    from scripts.team_smoke import dump_ui  # noqa: E402
except Exception:  # noqa: BLE001  pragma: no cover
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import dump_ui  # type: ignore  # noqa: E402


# 模块级 logger：合并冲突（同平台重复录制）等告警走标准 logging（R5.4），
# 不直接 print，便于调用方按需配置 handler / 在测试中用 caplog 捕获。
_LOGGER = logging.getLogger(__name__)


# ============================================================================
# adb 调用封装（可注入 / 可 mock，避免 subprocess 调用散落各处）
# ============================================================================

# adb 调用签名：(serial, args) -> stdout 文本。
AdbRunner = Callable[[str, "list[str]"], str]


def _default_adb(serial: str, args: list[str], timeout: int = 30) -> str:
    """默认 adb 调用实现：``adb -s <serial> <args...>``，返回 stdout 文本。

    封装为模块级函数 + 可注入的 ``AdbRunner``，便于单测 mock，不在各组件内
    直接散落 ``subprocess`` 调用。
    """
    cmd = ["adb", "-s", serial, *args]
    # Windows 默认按系统 codepage（中文环境为 GBK）解码 stdout，但 adb 真机
    # 输出（属性名/控件文案/uiautomator XML）一律 UTF-8，遇到非 GBK 字节会让
    # subprocess 的 _readerthread 抛 UnicodeDecodeError 直接断流。这里强制
    # encoding="utf-8" 与 errors="replace"：errors 选 replace 而非 ignore，
    # 极端坏字节会显式落成 \ufffd，便于排查且保持长度稳定，下游解析不丢位。
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )
    return proc.stdout or ""


# adb 设备列表探测签名：() -> 在线设备序列号列表。可注入便于单测 mock。
DeviceLister = Callable[[], "List[str]"]


def _parse_adb_devices(raw: str) -> list[str]:
    """解析 ``adb devices`` 输出，返回状态为 ``device`` 的在线序列号列表。

    形如::

        List of devices attached
        ABC123        device
        XYZ789        offline      # 非 device 状态不计入在线

    仅 state == "device" 的行计入（offline / unauthorized 视为不可用）。
    """
    serials: list[str] = []
    for line in raw.splitlines():
        line = line.strip()
        if not line or line.lower().startswith("list of devices"):
            continue
        parts = line.split()
        if len(parts) >= 2 and parts[1] == "device":
            serials.append(parts[0])
    return serials


def _default_list_devices(timeout: int = 30) -> list[str]:
    """默认在线设备探测：执行 ``adb devices`` 并解析在线序列号列表。"""
    # 与 _default_adb 同样的理由：Windows 中文 locale 下默认 GBK 解码会让 adb
    # 输出（含中文型号/标签时）触发 _readerthread UnicodeDecodeError；强制
    # encoding="utf-8" + errors="replace" 保证流不断、坏字节落 \ufffd 可排查。
    proc = subprocess.run(
        ["adb", "devices"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )
    return _parse_adb_devices(proc.stdout or "")


class CaptureProcess(Protocol):
    """``getevent`` 采集子进程的最小协议（便于注入 fake 进程做单测）。

    真实实现为 ``subprocess.Popen``；测试可注入仅实现这三个成员的伪进程。
    """

    stdout: Iterable[str]  # 逐行产出的事件文本流（真实进程阻塞直到有行/进程结束）

    def terminate(self) -> None:  # 结束采集时调用
        ...

    def poll(self) -> Optional[int]:  # 进程已退出返回退出码，否则 None
        ...


# 采集子进程工厂签名：(serial) -> CaptureProcess。可注入便于单测 mock。
CaptureSpawner = Callable[[str], CaptureProcess]


def _default_spawn(serial: str) -> CaptureProcess:
    """默认采集子进程：``adb -s <serial> shell getevent -lt``（行缓冲文本流）。"""
    # getevent -lt 输出含设备节点路径与按键标签，国行真机里偶有非 ASCII 字节
    # （驱动/输入法标签等）；与 _default_adb 同样强制 UTF-8 + 替换坏字节，避免
    # _readerthread 抛 UnicodeDecodeError 直接断采集流。
    return subprocess.Popen(  # type: ignore[return-value]
        ["adb", "-s", serial, "shell", "getevent", "-lt"],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
    )


# ============================================================================
# 异常类型
# ============================================================================


class ProbeError(Exception):
    """触摸设备节点探测失败时抛出（消息含设备序列号）。"""

    def __init__(self, serial: str, message: Optional[str] = None) -> None:
        self.serial = serial
        detail = message or "无法探测到可用的触摸设备节点"
        super().__init__(f"{detail}（设备序列号: {serial}）")


class DeviceNotFoundError(Exception):
    """指定序列号不在 adb 设备列表中时抛出（消息含设备序列号）。"""

    def __init__(self, serial: str, message: Optional[str] = None) -> None:
        self.serial = serial
        detail = message or "设备序列号不在 adb 设备列表中"
        super().__init__(f"{detail}（设备序列号: {serial}）")


# ============================================================================
# 枚举
# ============================================================================


class OpType(Enum):
    """操作类型。"""

    TAP = "tap"
    SWIPE = "swipe"
    LONGPRESS = "longpress"
    ADB = "adb"  # 物理操作映射为 @adb 指令


class Direction(Enum):
    """滑动方向（取值用中文，与设计/生成的 step 文案对齐）。"""

    UP = "上"
    DOWN = "下"
    LEFT = "左"
    RIGHT = "右"


# ============================================================================
# 数据模型（对齐 design.md 的 Data Models 章节）
# ============================================================================


@dataclass
class Operation:
    """单条录制操作记录。"""

    op_type: OpType
    x: int = -1
    y: int = -1
    start: Optional[tuple[int, int]] = None
    end: Optional[tuple[int, int]] = None
    direction: Optional[Direction] = None
    timestamp: float = 0.0  # R1.4 按序追加并带时间戳
    # UI_Resolver 回填（R2.6）
    label: Optional[str] = None
    label_source: str = "none"  # text / content-desc / none
    bounds: Optional[tuple[int, int, int, int]] = None
    adb_cmd: Optional[str] = None  # 如 "@adb:edit_mode"
    # ScreencapCollector 抬手截图落盘路径（screencap 路径回填，R1.3/R1.8）；
    # 单次 screencap 失败时置 None（占位、不中断），dump 路径保持 None 不受影响。
    screenshot: Optional[str] = None


@dataclass
class EnvironmentFingerprint:
    """单次录制采集的设备环境指纹（任一字段探测失败置 "unknown"）。"""

    brand_os: str = "unknown"  # XOS / HIOS / unknown
    brand: str = "unknown"
    chip: str = "unknown"  # MTK / 高通 / 展锐 / unknown
    resolution: str = "unknown"  # "1080x2400"
    serial: str = "unknown"


@dataclass
class OperationSequence:
    """一次录制产出的有序操作记录列表。"""

    operations: list[Operation] = field(default_factory=list)
    fingerprint: Optional[EnvironmentFingerprint] = None  # R5.2 关联指纹
    # R1.7 采集中 adb 断连时，附带的连接中断错误（不丢已录数据）；正常结束为 None。
    error: Optional[Exception] = None


@dataclass
class PlatformBranch:
    """方案 B 的平台分支：同一逻辑用例在某品牌/平台的差异步骤序列。"""

    label: str  # HIOS / XOS
    match: dict  # {"brand_os": "HIOS", "chip": "any"}
    steps: list  # list[TestStep] / list[dict]


@dataclass
class TouchDeviceProfile:
    """探测到的触摸设备节点与坐标值域（Device_Adapter 产出）。"""

    node: str  # 如 /dev/input/event3
    abs_x_min: int
    abs_x_max: int
    abs_y_min: int
    abs_y_max: int
    screen_w: int  # wm size 读取
    screen_h: int


# ============================================================================
# 组件空壳（方法签名对齐 design.md 的 Components & Interfaces，逻辑由后续任务实现）
# ============================================================================


class DeviceAdapter:
    """真机适配（R6）：探测 getevent 触摸节点 + 坐标值域换算，不硬编码。

    adb 调用通过可注入的 ``AdbRunner`` 封装（默认 ``_default_adb``），便于单测
    mock，不在内部散落 subprocess 调用。
    """

    # getevent -lp 中一行 "add device N: /dev/input/eventX" 的设备块起始。
    _ADD_DEVICE_RE = re.compile(r"add device\s+\d+:\s*(\S+)")
    # 一行形如 "ABS_MT_POSITION_X    : value 0, min 0, max 4095, fuzz ..." 的值域。
    _ABS_LINE_RE = re.compile(
        r"(ABS_MT_POSITION_[XY])\b.*?min\s+(-?\d+).*?max\s+(-?\d+)",
    )
    # wm size 输出 "Physical size: 1080x2400"（优先 Override size 若存在）。
    _WM_SIZE_RE = re.compile(r"(?:Override|Physical)\s+size:\s*(\d+)\s*x\s*(\d+)")

    def __init__(self, adb: Optional[AdbRunner] = None) -> None:
        self._adb: AdbRunner = adb or _default_adb

    def probe(self, serial: str) -> TouchDeviceProfile:
        """探测触摸设备节点与坐标值域，产出 TouchDeviceProfile。

        解析 ``getevent -lp`` 输出，筛选同时上报 ABS_MT_POSITION_X / Y 的
        input 节点；多个候选时选 X/Y 值域(max-min)最大者（触摸屏值域最大，
        区别于按键/虚拟设备）。屏幕尺寸由 ``wm size`` 解析。

        探测不到触摸节点时抛 ProbeError（含序列号）。
        """
        raw = self._adb(serial, ["shell", "getevent", "-lp"])
        candidates = self._parse_touch_candidates(raw)
        if not candidates:
            raise ProbeError(serial)

        # 选 X/Y 值域之和最大的候选（触摸屏值域显著大于按键/虚拟设备）。
        def _range_span(c: dict) -> int:
            return (c["abs_x_max"] - c["abs_x_min"]) + (c["abs_y_max"] - c["abs_y_min"])

        pick = max(candidates, key=_range_span)

        screen_w, screen_h = self._parse_screen_size(serial)

        return TouchDeviceProfile(
            node=pick["node"],
            abs_x_min=pick["abs_x_min"],
            abs_x_max=pick["abs_x_max"],
            abs_y_min=pick["abs_y_min"],
            abs_y_max=pick["abs_y_max"],
            screen_w=screen_w,
            screen_h=screen_h,
        )

    def _parse_touch_candidates(self, raw: str) -> list[dict]:
        """从 getevent -lp 输出解析所有同时上报 ABS_MT_POSITION_X/Y 的节点。"""
        candidates: list[dict] = []
        cur_node: Optional[str] = None
        cur_abs: dict[str, tuple[int, int]] = {}

        def _flush() -> None:
            if cur_node and "ABS_MT_POSITION_X" in cur_abs and "ABS_MT_POSITION_Y" in cur_abs:
                x_min, x_max = cur_abs["ABS_MT_POSITION_X"]
                y_min, y_max = cur_abs["ABS_MT_POSITION_Y"]
                candidates.append(
                    {
                        "node": cur_node,
                        "abs_x_min": x_min,
                        "abs_x_max": x_max,
                        "abs_y_min": y_min,
                        "abs_y_max": y_max,
                    }
                )

        for line in raw.splitlines():
            m_dev = self._ADD_DEVICE_RE.search(line)
            if m_dev:
                _flush()
                cur_node = m_dev.group(1)
                cur_abs = {}
                continue
            m_abs = self._ABS_LINE_RE.search(line)
            if m_abs and cur_node:
                axis, lo, hi = m_abs.group(1), int(m_abs.group(2)), int(m_abs.group(3))
                cur_abs[axis] = (lo, hi)
        _flush()
        return candidates

    def _parse_screen_size(self, serial: str) -> tuple[int, int]:
        """解析 ``wm size`` 屏幕像素尺寸；解析失败回退 (0, 0)。"""
        raw = self._adb(serial, ["shell", "wm", "size"])
        matches = self._WM_SIZE_RE.findall(raw)
        if not matches:
            return 0, 0
        # 若同时存在 Physical 与 Override，取最后一个（Override 优先生效）。
        w, h = matches[-1]
        return int(w), int(h)

    def to_screen_xy(self, prof: TouchDeviceProfile, raw_x: int, raw_y: int) -> tuple[int, int]:
        """触摸原始坐标 → 屏幕像素坐标（线性换算 + clamp，不硬编码系数）。

        sx = (raw_x - abs_x_min) / (abs_x_max - abs_x_min) * (screen_w - 1)，
        sy 同理；结果 round 后 clamp 到 [0, screen_w-1] / [0, screen_h-1]。
        abs_max == abs_min（值域退化）时该维度直接取 0，避免除零。
        """
        sx = self._scale(raw_x, prof.abs_x_min, prof.abs_x_max, prof.screen_w)
        sy = self._scale(raw_y, prof.abs_y_min, prof.abs_y_max, prof.screen_h)
        return sx, sy

    @staticmethod
    def _scale(raw: int, abs_min: int, abs_max: int, screen_size: int) -> int:
        """单维度线性换算 + clamp；值域退化或屏幕尺寸非正时返回 0。"""
        upper = screen_size - 1
        if upper <= 0:
            return 0
        span = abs_max - abs_min
        if span == 0:  # 除零防护：值域退化
            return 0
        scaled = round((raw - abs_min) / span * upper)
        return max(0, min(scaled, upper))


# ============================================================================
# Event_Capture 解析常量与辅助（R1，模块级便于复用 / PBT 注入）
# ============================================================================

# tap / swipe 分界：起止屏幕像素位移阈值（欧氏距离）。< TAP_SLOP 视为原地手势（tap/长按）。
# 取 40px：真机手指点击时常有 20~35px 的轻微滑动（实测 1080p 机型抬手漂移可达 ~30px），
# 阈值过小（如 10px）会把"带轻微位移的点击"误判成 swipe；真实滑动通常 >100px，40px 能
# 稳定区分二者。如需更严格区分短滑动，再按设备分辨率调参。
TAP_SLOP: int = 40
# tap / longpress 分界：按下到抬手时长阈值（毫秒）。>= LONGPRESS_MS 视为长按。
LONGPRESS_MS: int = 500


def swipe_direction(start: tuple[int, int], end: tuple[int, int]) -> Direction:
    """按位移主轴(|dx| vs |dy|)与正负号归类滑动方向（R1.3）。

    屏幕坐标系 y 向下增大：dy>0 即向下滑。|dx| >= |dy| 取水平轴，否则取竖直轴；
    水平轴 dx>=0→右、否则左；竖直轴 dy>=0→下、否则上。位移为 0 时按竖直轴归 DOWN
    （调用方仅在判定为 swipe，即位移 >= TAP_SLOP 时才使用本函数）。
    """
    dx = end[0] - start[0]
    dy = end[1] - start[1]
    if abs(dx) >= abs(dy):
        return Direction.RIGHT if dx >= 0 else Direction.LEFT
    return Direction.DOWN if dy >= 0 else Direction.UP


@dataclass
class _TouchEvent:
    """解析后的单行 getevent 事件（内部用）。"""

    ts: float
    ev_type: str  # EV_KEY / EV_ABS / EV_SYN ...
    code: str  # BTN_TOUCH / ABS_MT_POSITION_X / SYN_REPORT / ABS_MT_TRACKING_ID ...
    value: str  # 原始值文本（hex 或 DOWN/UP）


class EventCapture:
    """事件录制（R1）：解析 getevent 带时间戳事件流为 tap/swipe/longpress。

    解析逻辑（``parse_stream``）为不依赖 adb / 真机的纯方法：输入事件流文本行 +
    注入的 ``DeviceAdapter`` 与 ``TouchDeviceProfile``，输出有序 ``Operation`` 列表，
    便于 PBT 合成事件流注入。会话生命周期（start/poll/stop、adb 进程管理与连接错误
    处理）由任务 3.2 实现。
    """

    # 单行（可选时间戳 + 可选设备节点前缀） EV_TYPE CODE VALUE。
    #   "[   12345.678901] /dev/input/event3: EV_ABS  ABS_MT_POSITION_X  000003a4"
    #   "[   12345.678901] EV_KEY       BTN_TOUCH            DOWN"
    _EVENT_LINE_RE = re.compile(
        r"^\s*(?:\[\s*([0-9]+\.[0-9]+)\]\s*)?"  # 可选时间戳（秒.微秒）
        r"(?:[^\s:]+:\s+)?"  # 可选设备节点前缀 "/dev/input/eventX:"
        r"(EV_\w+)\s+(\w+)\s+(\S+)"  # EV 类型 / code / value
    )

    _TRACKING_ID_UP = "ffffffff"  # ABS_MT_TRACKING_ID 变为该值表示抬手

    def __init__(
        self,
        adapter: Optional[DeviceAdapter] = None,
        profile: Optional[TouchDeviceProfile] = None,
        serial: str = "",
        list_devices: Optional[DeviceLister] = None,
        spawn: Optional[CaptureSpawner] = None,
    ) -> None:
        self._adapter: DeviceAdapter = adapter or DeviceAdapter()
        self._profile: Optional[TouchDeviceProfile] = profile
        self._serial = serial
        # 在线设备探测 / 采集子进程工厂可注入，便于单测 mock，不触真机。
        self._list_devices: DeviceLister = list_devices or _default_list_devices
        self._spawn: CaptureSpawner = spawn or _default_spawn

        # ---- 会话运行态（start 后填充）----
        self._proc: Optional[CaptureProcess] = None
        self._reader: Optional[threading.Thread] = None
        self._line_q: "queue.Queue[Optional[str]]" = queue.Queue()
        self._buffer: list[str] = []  # 当前尚未结算成完整手势的事件行（跨 poll 累积）
        self._operations: list[Operation] = []  # 已结算并产出的操作（按序）
        self._conn_error: Optional[Exception] = None  # R1.7 采集中断连错误
        self._stopped = False
        # 用户主动结束（Ctrl+C）标志。区分「用户停止时控制台 Ctrl+C 顺带杀掉了
        # getevent 子进程」（正常收尾，非断连）与「设备真断连导致 getevent 自行退出」。
        # 不置该标志时，子进程退出会被误判为 adb 断连（每次正常录制结束都误报）。
        self._user_stop = False

    # ---- 纯解析逻辑（可独立测试 / PBT 注入）----------------------------------

    @classmethod
    def _parse_event_line(cls, line: str) -> Optional[_TouchEvent]:
        """解析单行 ``getevent -lt`` 文本为 _TouchEvent；非事件行返回 None。

        时间戳缺省（未带 -t）时以 0.0 兜底，仍可解析事件序列。
        """
        m = cls._EVENT_LINE_RE.match(line)
        if not m:
            return None
        ts_raw, ev_type, code, value = m.group(1), m.group(2), m.group(3), m.group(4)
        ts = float(ts_raw) if ts_raw else 0.0
        return _TouchEvent(ts=ts, ev_type=ev_type, code=code, value=value)

    @staticmethod
    def _hex_to_int(value: str) -> Optional[int]:
        """把 getevent 的 hex 值文本转 int；非法返回 None。"""
        try:
            return int(value, 16)
        except (ValueError, TypeError):
            return None

    def parse_stream(
        self,
        lines: "Iterable[str]",
        profile: Optional[TouchDeviceProfile] = None,
    ) -> list[Operation]:
        """把 ``getevent -lt`` 事件流文本解析为有序 Operation 列表（R1.2/1.3/1.4）。

        状态机（单指 Type B）：
          - ``BTN_TOUCH DOWN``：手势开始，记 down_ts、清空帧点列表；
          - ``ABS_MT_POSITION_X/Y``：更新当前帧原始坐标；
          - ``SYN_REPORT``：处于按下态则把当前帧 (raw_x, raw_y, ts) 追加为一帧点；
          - ``BTN_TOUCH UP`` 或 ``ABS_MT_TRACKING_ID ffffffff``：抬手，结算一个手势。

        结算规则（坐标经注入的 adapter+profile 换算为屏幕像素）：
          - 位移 < TAP_SLOP 且 时长 < LONGPRESS_MS  → tap（取抬手帧坐标）；
          - 位移 < TAP_SLOP 且 时长 >= LONGPRESS_MS → longpress（取抬手帧坐标）；
          - 位移 >= TAP_SLOP                         → swipe（起止点 + 方向）。
        每条操作 ``timestamp = down_ts``，按发生顺序追加（R1.4）。
        """
        prof = profile or self._profile
        if prof is None:
            raise ValueError("parse_stream 需要 TouchDeviceProfile（构造注入或传参）")

        operations: list[Operation] = []

        pressed = False
        down_ts = 0.0
        cur_x: Optional[int] = None
        cur_y: Optional[int] = None
        pts: list[tuple[int, int, float]] = []  # (raw_x, raw_y, ts) 按帧

        def _finalize(up_ts: float) -> None:
            nonlocal pressed, pts
            if pts:
                op = self._build_operation(prof, pts, down_ts, up_ts)
                if op is not None:
                    operations.append(op)
            pressed = False
            pts = []

        for line in lines:
            ev = self._parse_event_line(line)
            if ev is None:
                continue

            if ev.code == "BTN_TOUCH":
                if ev.value.upper() == "DOWN":
                    pressed = True
                    down_ts = ev.ts
                    pts = []
                elif ev.value.upper() == "UP":
                    if pressed:
                        _finalize(ev.ts)
                continue

            if ev.code == "ABS_MT_TRACKING_ID":
                # 跟踪 id 变为 ffffffff 等价抬手边界（部分设备不发 BTN_TOUCH UP）。
                if ev.value.strip().lower() == self._TRACKING_ID_UP and pressed:
                    _finalize(ev.ts)
                continue

            if ev.code == "ABS_MT_POSITION_X":
                v = self._hex_to_int(ev.value)
                if v is not None:
                    cur_x = v
                continue

            if ev.code == "ABS_MT_POSITION_Y":
                v = self._hex_to_int(ev.value)
                if v is not None:
                    cur_y = v
                continue

            if ev.code == "SYN_REPORT":
                if pressed and cur_x is not None and cur_y is not None:
                    pts.append((cur_x, cur_y, ev.ts))
                continue

        return operations

    def _build_operation(
        self,
        prof: TouchDeviceProfile,
        pts: list[tuple[int, int, float]],
        down_ts: float,
        up_ts: float,
    ) -> Optional[Operation]:
        """由一个手势的帧点列表结算成一条 Operation（tap/longpress/swipe）。"""
        if not pts:
            return None

        start_raw = pts[0]
        end_raw = pts[-1]
        start = self._adapter.to_screen_xy(prof, start_raw[0], start_raw[1])
        end = self._adapter.to_screen_xy(prof, end_raw[0], end_raw[1])

        dx = end[0] - start[0]
        dy = end[1] - start[1]
        dist = (dx * dx + dy * dy) ** 0.5
        dur_ms = (up_ts - down_ts) * 1000.0

        if dist < TAP_SLOP:
            op_type = OpType.LONGPRESS if dur_ms >= LONGPRESS_MS else OpType.TAP
            return Operation(
                op_type=op_type,
                x=end[0],
                y=end[1],
                timestamp=down_ts,
            )

        return Operation(
            op_type=OpType.SWIPE,
            start=start,
            end=end,
            direction=swipe_direction(start, end),
            timestamp=down_ts,
        )

    # ---- 会话生命周期（start/poll/stop）-------------------------------------

    def start(self, prof: Optional[TouchDeviceProfile] = None) -> None:
        """开始采集事件流（R1.1）。

        前置校验：序列号必须在 ``adb devices`` 在线列表中，否则抛
        ``DeviceNotFoundError``（含序列号，R1.6）。校验通过后启动
        ``adb -s <serial> shell getevent -lt`` 采集子进程，并以后台线程把其
        stdout 逐行喂入内部队列，供 ``poll`` 增量解析。

        ``prof`` 缺省时回退构造注入的 profile；用于坐标换算（与 ``parse_stream``
        一致的注入风格）。
        """
        prof = prof or self._profile
        if prof is None:
            raise ValueError("start 需要 TouchDeviceProfile（构造注入或传参）")
        self._profile = prof

        # R1.6：序列号不在 adb devices 在线列表 → 终止并返回带序列号错误。
        online = self._list_devices()
        if self._serial not in online:
            raise DeviceNotFoundError(self._serial)

        # 重置会话运行态。
        self._buffer = []
        self._operations = []
        self._conn_error = None
        self._stopped = False
        self._line_q = queue.Queue()

        self._proc = self._spawn(self._serial)
        self._reader = threading.Thread(target=self._read_lines, daemon=True)
        self._reader.start()

    def _read_lines(self) -> None:
        """后台线程：逐行读取采集子进程 stdout，喂入队列；EOF/异常以 None 兜底。

        采集子进程 stdout 关闭（adb 断连导致 getevent 退出，或正常 stop 终止）
        会让迭代结束 → 放入 None 哨兵，由 poll/stop 区分断连与正常结束。
        """
        proc = self._proc
        if proc is None:  # pragma: no cover - start 后必非空
            return
        try:
            for line in proc.stdout:  # type: ignore[union-attr]
                self._line_q.put(line)
        except Exception:  # noqa: BLE001 读取中断（断连）→ 与 EOF 一致走哨兵
            pass
        finally:
            self._line_q.put(None)  # 流结束哨兵

    def _drain_queue(self) -> bool:
        """非阻塞抽干队列把新行追加到 buffer；遇到 None 哨兵返回 True（流已结束）。"""
        ended = False
        while True:
            try:
                item = self._line_q.get_nowait()
            except queue.Empty:
                break
            if item is None:
                ended = True
                break
            self._buffer.append(item)
        return ended

    def _reparse_buffer(self) -> list[Operation]:
        """对累计 buffer 复用 ``parse_stream`` 全量解析，返回已结算操作列表。

        ``parse_stream`` 为确定性纯函数，buffer 增长时其输出前缀稳定，故据已产出
        计数切片即得「本次新结算」的操作。复用既有已测解析状态机，不重复实现。
        """
        return self.parse_stream(self._buffer, self._profile)

    def request_stop(self) -> None:
        """标记「用户主动结束」（供 Ctrl+C 信号处理器在调用 :meth:`stop` 前调用）。

        置位后，``poll`` / ``stop`` 即知本次采集结束是用户发起的：此时控制台 Ctrl+C
        顺带杀掉 getevent 子进程属**正常收尾**，不再误判为 adb 断连（R1.7 仅针对录制中
        途设备真断连）。不调用本方法时，子进程退出一律按断连处理（保持原兜底语义）。
        """
        self._user_stop = True
        self._stopped = True

    def poll(self) -> Iterator[Operation]:
        """流式产出自上次 poll 以来新结算（已抬手）的操作（R1.4 按序）。

        把采集线程喂入的事件行抽干进 buffer，复用 ``parse_stream`` 全量重解析，
        仅产出超出已产出计数的新操作。若检测到事件流意外结束（采集中 adb 断连，
        且非主动 stop），记录一条 ``DeviceConnectionError`` 待 stop 返回（R1.7），
        不丢已录数据。
        """
        ended = self._drain_queue()
        ops = self._reparse_buffer()

        # 产出新结算的操作（按序，超出已产出计数部分）。
        new_ops = ops[len(self._operations):]
        self._operations = ops
        for op in new_ops:
            yield op

        # 流意外结束且非主动 stop → 判定为采集中断连（R1.7）。
        # 区分「stdout 暂时无更多行」与「采集进程已退出」：真机 getevent 仅在
        # adb 断连时退出，故以进程已退出（poll 非 None）为断连信号。
        if ended and not self._stopped and not self._user_stop and self._conn_error is None:
            proc_exited = False
            if self._proc is not None:
                try:
                    proc_exited = self._proc.poll() is not None
                except Exception:  # noqa: BLE001
                    proc_exited = False
            if proc_exited:
                self._conn_error = DeviceConnectionError(
                    f"采集过程中目标设备 adb 连接中断（设备序列号: {self._serial}）"
                )

    def stop(self) -> OperationSequence:
        """结束会话（R1.5）：终止采集子进程，结算并返回完整 Operation_Sequence。

        - 正常结束：返回有序操作序列（``error=None``）。
        - 若采集中 adb 断连（poll 已捕获，或 stop 时检测到进程异常退出），
          仍返回**已记录的**操作序列并在 ``error`` 附带连接中断错误（R1.7，不丢数据）。
        """
        self._stopped = True

        # 主动终止采集子进程（getevent 不会自行结束）。
        if self._proc is not None:
            # 终止前若进程已自行退出（getevent 因 adb 断连而结束），判定为断连（R1.7）。
            # 但「用户 Ctrl+C 结束」时控制台信号会顺带杀掉子进程，属正常收尾，不算断连。
            try:
                exited = self._proc.poll() is not None
            except Exception:  # noqa: BLE001
                exited = False
            if exited and not self._user_stop and self._conn_error is None:
                self._conn_error = DeviceConnectionError(
                    f"采集过程中目标设备 adb 连接中断（设备序列号: {self._serial}）"
                )
            try:
                self._proc.terminate()
            except Exception:  # noqa: BLE001 终止失败不影响已录数据返回
                pass

        # 等采集线程收尾并抽干剩余事件行。
        if self._reader is not None:
            self._reader.join(timeout=2.0)
        self._drain_queue()

        # 最终全量结算（复用 parse_stream）。
        self._operations = self._reparse_buffer()

        return OperationSequence(
            operations=list(self._operations),
            fingerprint=None,
            error=self._conn_error,
        )


class UIResolver:
    """控件反推（R2）：复用 dump_ui 命中操作坐标的控件，反推真实标签。

    **复用** ``dump_ui.dump_xml`` + ``dump_ui.parse_nodes`` 解析控件树，绝不在本类
    内重复实现控件树解析（R4.4 硬约束）。

    **生命周期 / pre-op 快照模式（design.md §3 「每个操作抬手后触发 uiautomator
    dump」）**：录制器（``_default_recorder``）在 ``capture.start()`` 之后先
    调用一次 ``refresh(serial)`` 预热缓存（即「op_0 之前的初始状态」），随后每当
    ``capture.poll()`` 产出新的已抬手操作 ``op_i``：

        1. 立即调用 ``resolve(op_i)``——使用当前 ``cached_nodes``（这是 op_i 抬起
           前那一帧的快照，即「pre-op_i 状态」）做命中判定；
        2. 紧接着调用 ``refresh(serial)``——把刚刷新到的最新 UI 作为下一个操作
           ``op_{i+1}`` 的 pre-op 状态缓存起来。

    这样每个操作匹配的是「该操作发生时屏幕上真实可见」的控件，避免录制结束后
    批量 ``dump_xml`` 拿到的"录制完成回到桌面"快照把所有操作错配为桌面图标。

    依赖可注入便于单测 mock：
      - ``serial``：录制设备序列号，传给 ``dump_ui.dump_xml``；
      - ``dump_xml`` / ``parse_nodes``：默认指向 ``dump_ui`` 模块的同名函数，
        测试可替换为桩函数验证「确实调用既有解析」且不自实现。
    """

    def __init__(
        self,
        serial: str = "",
        dump_xml: Optional[Callable[[str], str]] = None,
        parse_nodes: Optional[Callable[[str], "list[dict]"]] = None,
    ) -> None:
        self._serial = serial
        # 默认复用 dump_ui 既有实现；保留注入点便于 mock。
        self._dump_xml: Callable[[str], str] = dump_xml or dump_ui.dump_xml
        self._parse_nodes: Callable[[str], "list[dict]"] = parse_nodes or dump_ui.parse_nodes
        # pre-op 快照缓存：refresh 时填充，resolve 命中判定时读取。
        # None 表示「尚未刷新 / 刷新失败」——resolve 走一次性兜底 dump，仍失败则降级
        # 到 label_source="none"（坐标降级），不让整次录制失败（R2.6）。
        self.cached_nodes: Optional["list[dict]"] = None

    def refresh(self, serial: Optional[str] = None) -> None:
        """刷新 UI 快照缓存为「下一条操作的 pre-op 状态」。

        把 ``dump_xml(serial) + parse_nodes(xml)`` 的产出存入 ``cached_nodes``，
        供后续 ``resolve(op)`` 直接命中判定（不再于 resolve 内 dump，避免「录制
        结束后批量 dump 拿到的是回桌面快照」的架构 bug）。

        失败语义（dump 超时 / 进程非零 / parse 异常 / 任意异常）：把
        ``cached_nodes`` 置 ``None`` 但**不抛出**——下一次 ``resolve`` 会在
        ``cached_nodes is None`` 路径上做一次性兜底 dump，仍失败则降级到
        ``label_source="none"``，整次录制不中断（R2.6）。
        """
        target = serial if serial is not None else self._serial
        try:
            xml = self._dump_xml(target)
            nodes = self._parse_nodes(xml)
        except Exception:  # noqa: BLE001  R2.6：dump 失败逐帧降级，不抛
            self.cached_nodes = None
            return
        self.cached_nodes = list(nodes) if nodes else []

    def resolve(self, op: Operation) -> None:
        """对单条操作反推命中控件，回填 label/label_source/bounds。

        流程（对齐 design.md UI_Resolver 伪代码 + pre-op 快照模式）：
          1. 若 ``cached_nodes is not None``：直接对缓存做命中判定（pre-op 快照
             正是 op 抬起前那一帧的真实 UI 状态）；
          2. 否则（首次 resolve 前未 refresh / 上一次 refresh 失败）：一次性兜底
             ``dump_xml + parse_nodes`` 取控件树，仍失败则标记 ``label_source=
             "none"`` 降级（R2.6）；
          3. 筛选 bounds 覆盖操作坐标 (op.x, op.y) 的控件；
          4. 命中多个时取面积最小的叶子控件（最精确）；
          5. text 非空 → ``label_source="text"``；否则 content-desc 非空 →
             ``"content-desc"``；否则 ``"none"`` 保留原始坐标（供生成阶段坐标降级）；
          6. 回填 ``op.bounds``。

        ``uiautomator dump`` 失败/超时：该 op 标 ``label_source="none"``，吞
        异常降级，不让整次录制失败（R2.6）。
        """
        nodes = self.cached_nodes
        if nodes is None:
            # 兜底路径：refresh 缺失或失败，本次仍尝试一次 dump（保留旧行为以兼容
            # 单测与异常场景），失败则走 label_source="none" 降级。
            try:
                xml = self._dump_xml(self._serial)
                nodes = self._parse_nodes(xml)
            except Exception:  # noqa: BLE001  R2.6
                self._mark_none(op)
                return

        hits = [n for n in (nodes or []) if self._bounds_covers(n.get("bounds"), op.x, op.y)]
        if not hits:
            self._mark_none(op)  # R2.5 无可用标签 → 保留原始坐标
            return

        # 命中多个时取面积最小（最精确的叶子控件）。
        node = min(hits, key=lambda n: self._area(n.get("bounds")))
        op.bounds = tuple(node.get("bounds")) if node.get("bounds") is not None else None

        text = (node.get("text") or "").strip()
        desc = (node.get("desc") or "").strip()
        if text:  # R2.3 text 优先
            op.label = text
            op.label_source = "text"
        elif desc:  # R2.4 content-desc 次之
            op.label = desc
            op.label_source = "content-desc"
        else:  # R2.5 命中控件但无文字 → 无可用标签
            op.label = None
            op.label_source = "none"

    @staticmethod
    def _mark_none(op: Operation) -> None:
        """标记为无可用标签：label=None / label_source="none"，保留原始坐标。"""
        op.label = None
        op.label_source = "none"

    @staticmethod
    def _bounds_covers(bounds: Optional[tuple], x: int, y: int) -> bool:
        """判定点 (x, y) 是否落在控件 bounds=(x1,y1,x2,y2) 闭区间内。

        bounds 缺失或为 dump_ui 的哨兵值 (-1,-1,-1,-1) 视为不覆盖。
        """
        if not bounds or len(bounds) != 4:
            return False
        x1, y1, x2, y2 = bounds
        if x1 < 0 or y1 < 0 or x2 < 0 or y2 < 0:
            return False
        return x1 <= x <= x2 and y1 <= y <= y2

    @staticmethod
    def _area(bounds: Optional[tuple]) -> int:
        """控件面积（宽×高）；bounds 非法时返回极大值，避免被选为最小叶子。"""
        if not bounds or len(bounds) != 4:
            return sys.maxsize
        x1, y1, x2, y2 = bounds
        return max(0, x2 - x1) * max(0, y2 - y1)


# Initial_Screenshot 文件名固定（与 PoC `_poc_record_screencap.py` 一致）：
# 录制开始、第一次操作之前抓取，作为 op_1 的 prev_frame（R1.2）。
INITIAL_SCREENSHOT_NAME = "op_000_initial.png"

# PNG 文件魔术字节（screencap 返回内容须以此开头方视为有效截图）。
_PNG_MAGIC = b"\x89PNG"


@dataclass
class ScreencapCollector:
    """抬手截图采集器（替代 ``UIResolver`` 的 uiautomator dump 反推路径）。

    与 ``EventCapture`` 串联使用：录制开始前抓一张 Initial_Screenshot，随后每次
    抬手触发一次 ``adb -s <serial> exec-out screencap -p`` 把 PNG 字节直写落盘
    （详见 ``collect``，由后续任务实现）。

    **设计要点 / 约束**：
      - **不调 AI（R1.1）**：本类构造与运行**不依赖 ``openai``**、不接受任何 AI
        客户端。AI 视觉反推由解耦的 ``record_to_yaml.py`` 离线完成。
      - **失败兜底（R1.8）**：单次 ``screencap`` 失败（超时 / 进程非零 / 返回非
        PNG）时返回 ``False`` 且**不抛异常**，由调用方决定占位与续录，整次录制
        不中断。
      - ``screencap`` 与 ``getevent -lt`` 长链并发不撞 transport（PoC 5/5 实测）。

    依赖可注入便于单测 mock：
      - ``spawn``：``getevent`` 采集子进程工厂（供 ``collect`` 串联，默认
        ``_default_spawn``）。
      - ``list_devices``：在线设备探测（供 ``collect`` 校验设备在线，默认
        ``_default_list_devices``）。

    注：``screencap`` 需要原始 PNG **二进制**输出，故直接走 ``subprocess.run``
    （``capture_output=True`` 不解码），不复用返回文本的 ``_default_adb``。
    """

    spawn: CaptureSpawner = _default_spawn
    list_devices: DeviceLister = _default_list_devices
    # 设备指纹采集器（R5/R7.1 复用既有 FingerprintCollector）。collect 内调用
    # 其 collect(serial) 取环境指纹并写入 fingerprints.json。FingerprintCollector
    # 在本类之后定义，故用 lambda 延迟实例化（实例创建时其已定义）。
    fingerprint: "FingerprintCollector" = field(
        default_factory=lambda: FingerprintCollector()
    )

    def screencap(self, serial: str, dst_path: Path, timeout: int = 15) -> bool:
        """串行调一次 ``adb -s <serial> exec-out screencap -p``，PNG 字节直写磁盘。

        移植自 PoC ``_poc_record_screencap.py::screencap``。与 ``getevent -lt``
        长链并发不撞 transport（已实测）。

        失败语义（R1.8 兜底）——以下情形均**返回 ``False`` 且不抛异常**，由调用方
        决定占位 / 续录：
          - ``subprocess.TimeoutExpired``（截图超时）；
          - 进程返回码非 0；
          - 返回内容不以 PNG 魔术字节 ``\\x89PNG`` 开头（非合法 PNG）。

        成功时把 PNG 字节写入 ``dst_path``（自动建父目录）并返回 ``True``。
        """
        try:
            proc = subprocess.run(
                ["adb", "-s", serial, "exec-out", "screencap", "-p"],
                capture_output=True,
                timeout=timeout,
            )
        except subprocess.TimeoutExpired:
            _LOGGER.warning("screencap 超时（%s，serial=%s）", dst_path.name, serial)
            return False

        stdout = proc.stdout or b""
        if proc.returncode != 0 or not stdout.startswith(_PNG_MAGIC):
            _LOGGER.warning(
                "screencap 失败（%s，serial=%s）：rc=%s bytes=%d head=%r",
                dst_path.name,
                serial,
                proc.returncode,
                len(stdout),
                stdout[:8],
            )
            return False

        dst_path.parent.mkdir(parents=True, exist_ok=True)
        dst_path.write_bytes(stdout)
        return True

    def record_initial_screenshot(self, serial: str, run_dir: Path) -> Path:
        """录制开始、第一次操作之前抓取 Initial_Screenshot（R1.2）。

        固定落盘到 ``<run_dir>/screenshots/op_000_initial.png``，用作 op_1 的
        prev_frame，解决首步无前序帧、AI 无「操作前」画面可对比的问题。

        无论截图成功与否都返回目标路径（成功兜底由 ``screencap`` 的 ``False``
        语义承担）：成功则该路径存在合法 PNG；失败则文件不存在，op_1 反推阶段
        退回单图模式，不影响后续 op（R1.8）。
        """
        screenshots_dir = run_dir / "screenshots"
        dst_path = screenshots_dir / INITIAL_SCREENSHOT_NAME
        self.screencap(serial, dst_path)
        return dst_path

    def collect(
        self,
        serial: str,
        profile: TouchDeviceProfile,
        run_dir: Path,
        capture: "EventCapture",
    ) -> OperationSequence:
        """与 ``EventCapture`` 串联完成一次「事件 + 抬手截图 + 指纹」录制（R1）。

        流程（对齐 design.md「录制时序」）：

          1. 采集设备环境指纹（复用注入的 ``FingerprintCollector``，R5/R7.1）；
          2. ``record_initial_screenshot`` 抓 ``op_000_initial.png`` 作 op_1 的
             prev_frame（R1.2）；
          3. ``capture.start(profile)`` 开始事件采集（序列号不在线由 EventCapture
             抛 ``DeviceNotFoundError``，R1.6，向上传播由调用方归类）；
          4. 抬手 poll 循环：每产出一条已抬手 ``Operation`` 即触发一次
             ``screencap`` 落盘 ``screenshots/op_NNN.png``（R1.3）；单次截图失败
             返回 ``False`` → 该 op ``screenshot=None`` 占位、**不中断**后续录制
             （R1.8）；
          5. Ctrl+C / stop signal → ``capture.stop()`` 结算完整序列（采集中 adb
             断连时 ``sequence.error`` 携带 ``DeviceConnectionError``，保留已录数据，
             R1.7）；
          6. ``save_artifacts`` 落盘 ``operation_sequences.json`` /
             ``fingerprints.json`` / ``screenshots/``（R1.5，**不写 cases.yaml**）。

        **Ctrl+C 三道保险**：录制唯一的结束方式是 Ctrl+C，必须保证无论中断落在
        哪一步，``capture.stop()`` + ``save_artifacts`` 都会跑、已录数据不丢——

          (1) **SIGINT handler**：安装临时 SIGINT 处理器，把 Ctrl+C 转成「置
              stop 标志」而不抛 ``KeyboardInterrupt``，使 poll 循环与下面的收尾
              落盘临界区不会被中断打断；
          (2) **finally**：``capture.stop()`` + 指纹/截图回填 + ``save_artifacts``
              放在 ``finally`` 中，任何异常路径都会执行；
          (3) **except KeyboardInterrupt**：SIGINT handler 安装失败（非主线程）
              时退化为捕获 ``KeyboardInterrupt`` 置 stop 标志，``finally`` 仍兜底。

        ``capture.stop()`` 会基于事件 buffer 全量重解析、重建 ``Operation`` 对象，
        故 poll 阶段记录的截图路径按发生顺序缓存到 ``shot_paths``，stop 返回后再
        按下标回填到最终序列的各 op（尾部在 stop 时才结算、未截图的 op 置
        ``screenshot=None`` 占位）。

        Returns:
            ``capture.stop()`` 产出的 ``OperationSequence``（已关联指纹与截图路径，
            断连时 ``error`` 非空）。
        """
        import signal as _signal  # 局部导入，避免改动模块级 import 风格
        import time as _time

        run_dir = Path(run_dir)
        screenshots_dir = run_dir / "screenshots"
        screenshots_dir.mkdir(parents=True, exist_ok=True)

        # 1) 设备指纹（逐字段降级，不抛，R5.6）。
        fingerprint = self.fingerprint.collect(serial)

        # 2) Initial_Screenshot（R1.2）——必须在 capture.start 之前、第一次操作之前。
        self.record_initial_screenshot(serial, run_dir)

        # 3) 开始事件采集（R1.6：序列号不在线 → DeviceNotFoundError 向上抛，
        #    此时尚未进入 try/finally，不产生空 Run_Dir 落盘）。
        capture.start(profile)
        print(
            "  ● 录制中（screencap）……请在真机上手动操作，完成后按 Ctrl+C 结束本设备录制。"
        )

        stop = {"flag": False}
        shot_paths: "list[Optional[str]]" = []  # 按抬手顺序缓存截图路径（None=失败占位）
        op_count = 0

        # 保险 (1)：安装临时 SIGINT handler，把 Ctrl+C 转成置位而非抛异常。
        handler_installed = False
        previous_handler = None

        def _on_sigint(_signum, _frame):  # noqa: ANN001
            stop["flag"] = True
            # 标记用户主动结束：Ctrl+C 顺带杀掉 getevent 子进程属正常收尾，
            # 不应被 stop/poll 误判为 adb 断连（修复每次录制结束都误报断连）。
            if hasattr(capture, "request_stop"):
                capture.request_stop()

        try:
            previous_handler = _signal.getsignal(_signal.SIGINT)
            _signal.signal(_signal.SIGINT, _on_sigint)
            handler_installed = True
        except (ValueError, OSError):  # 非主线程无法装信号 → 退化到保险 (3)
            handler_installed = False

        sequence: Optional[OperationSequence] = None
        try:
            while not stop["flag"]:
                for op in capture.poll():
                    op_count += 1
                    dst = screenshots_dir / f"op_{op_count:03d}.png"
                    ok = self.screencap(serial, dst)  # R1.3 每抬手一截图
                    shot_paths.append(str(dst) if ok else None)  # R1.8 失败占位
                    _LOGGER.debug("已记录操作 #%d: %s（截图=%s）", op_count, op.op_type, ok)
                if not stop["flag"]:
                    _time.sleep(0.05)
        except KeyboardInterrupt:  # 保险 (3)：handler 未生效时兜底
            stop["flag"] = True
            if hasattr(capture, "request_stop"):
                capture.request_stop()  # 同样标记用户主动结束，避免误报断连
        finally:  # 保险 (2)：stop + 落盘临界区无条件执行
            sequence = capture.stop()
            sequence.fingerprint = fingerprint  # R5.2 关联指纹
            # 把截图路径按发生顺序回填到最终序列（尾部未截图的 op 置 None 占位）。
            for i, op in enumerate(sequence.operations):
                op.screenshot = shot_paths[i] if i < len(shot_paths) else None
            self._save_artifacts(run_dir, sequence)  # R1.5
            # 收尾完成后再恢复原 SIGINT handler，确保临界区全程受保护。
            if handler_installed and previous_handler is not None:
                try:
                    _signal.signal(_signal.SIGINT, previous_handler)
                except Exception:  # noqa: BLE001 恢复失败不影响已落盘数据返回
                    pass

        if stop["flag"]:
            print(f"\n  ● 收到结束信号，停止录制（已记录 {len(sequence.operations)} 个操作）。")
        return sequence

    def _save_artifacts(self, run_dir: Path, sequence: OperationSequence) -> None:
        """落盘 Run_Dir 中间产物（R1.5）：operation_sequences.json + fingerprints.json。

        ``screenshots/`` 已在 poll 循环逐 op 落盘，此处只补两份 JSON。**不写
        cases.yaml**——YAML 生成由解耦的 ``record_to_yaml.py`` 离线完成（R1.5）。
        JSON 序列化格式与 ``YamlGenerator`` 的中间产物对齐，并额外携带每个 op 的
        ``screenshot`` 路径，供 ``VisionAIReverser`` 反推时取双图。
        """
        run_dir = Path(run_dir)
        run_dir.mkdir(parents=True, exist_ok=True)

        meta = {
            "generated_by": "record_case.py --collector screencap",
            "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "operation_count": len(sequence.operations),
            "error": str(sequence.error) if sequence.error is not None else None,
        }

        seq_payload = {
            "meta": meta,
            "operation_sequences": [self._serialize_sequence(sequence)],
        }
        with open(run_dir / "operation_sequences.json", "w", encoding="utf-8") as f:
            json.dump(seq_payload, f, ensure_ascii=False, indent=2)

        fp = sequence.fingerprint
        fp_payload = {
            "meta": meta,
            "fingerprints": [dataclasses.asdict(fp)] if fp is not None else [],
        }
        with open(run_dir / "fingerprints.json", "w", encoding="utf-8") as f:
            json.dump(fp_payload, f, ensure_ascii=False, indent=2)

    @classmethod
    def _serialize_sequence(cls, seq: OperationSequence) -> dict:
        """OperationSequence → JSON 友好 dict（含操作明细 + 截图路径 + 关联指纹/错误）。"""
        return {
            "fingerprint": dataclasses.asdict(seq.fingerprint)
            if seq.fingerprint is not None
            else None,
            "error": str(seq.error) if seq.error is not None else None,
            "operations": [cls._serialize_operation(op) for op in seq.operations],
        }

    @staticmethod
    def _serialize_operation(op: Operation) -> dict:
        """Operation → JSON 友好 dict（枚举取 value、元组转 list、含 screenshot 路径）。"""
        return {
            "op_type": op.op_type.value if isinstance(op.op_type, OpType) else op.op_type,
            "x": op.x,
            "y": op.y,
            "start": list(op.start) if op.start is not None else None,
            "end": list(op.end) if op.end is not None else None,
            "direction": op.direction.value if isinstance(op.direction, Direction) else None,
            "timestamp": op.timestamp,
            "label": op.label,
            "label_source": op.label_source,
            "bounds": list(op.bounds) if op.bounds is not None else None,
            "adb_cmd": op.adb_cmd,
            "screenshot": op.screenshot,
        }


class FingerprintCollector:
    """环境指纹采集（R5）：逐字段采集，失败置 unknown 不中断。

    adb 调用通过可注入的 ``AdbRunner`` 封装，便于单测 mock。
    """

    _UNKNOWN = "unknown"

    # chip 关键字 → 平台映射（按设计指纹表）。匹配按前缀/包含。
    _CHIP_RULES: list[tuple[tuple[str, ...], str]] = [
        (("mt",), "MTK"),
        (("qcom", "msm", "kona", "lahaina"), "高通"),
        (("ums", "sp", "unisoc"), "展锐"),
    ]

    def __init__(self, adb: Optional[AdbRunner] = None) -> None:
        self._adb: AdbRunner = adb or _default_adb

    def collect(self, serial: str) -> EnvironmentFingerprint:
        """采集设备环境指纹，逐字段独立降级，缺失字段填 "unknown"。

        任一字段探测失败/为空 → 置 "unknown"，绝不因单字段失败中断或抛异常。
        """
        return EnvironmentFingerprint(
            brand_os=self._collect_brand_os(serial),
            brand=self._collect_brand(serial),
            chip=self._collect_chip(serial),
            resolution=self._collect_resolution(serial),
            serial=serial or self._UNKNOWN,
        )

    def _getprop(self, serial: str, prop: str) -> str:
        """安全读取单个 getprop，失败/异常返回空串（不抛出）。"""
        try:
            out = self._adb(serial, ["shell", "getprop", prop])
        except Exception:  # noqa: BLE001 逐字段降级，任何异常都不应中断
            return ""
        return (out or "").strip()

    def _collect_brand_os(self, serial: str) -> str:
        """brand_os：ro.tranos.type / ro.os_product.series 优先；
        兜底按 ro.product.brand + 系统包名前缀判定 XOS / HIOS。
        """
        for prop in ("ro.tranos.type", "ro.os_product.series"):
            val = self._getprop(serial, prop)
            norm = self._normalize_brand_os(val)
            if norm:
                return norm

        # 兜底 1（最权威）：系统包名前缀——实际安装的 launcher 即 OS 皮肤的直接证据
        # （com.transsion.hios.* vs com.transsion.xos.*）。
        try:
            pkgs = self._adb(serial, ["shell", "pm", "list", "packages"]) or ""
        except Exception:  # noqa: BLE001
            pkgs = ""
        pkgs_l = pkgs.lower()
        if "com.transsion.hios" in pkgs_l:
            return "HIOS"
        if "com.transsion.xos" in pkgs_l:
            return "XOS"

        # 兜底 2：按品牌判定（传音：TECNO→HiOS、Infinix→XOS、itel→itel OS 暂归 XOS 系）。
        brand = self._getprop(serial, "ro.product.brand").lower()
        if brand == "tecno":
            return "HIOS"
        if brand in ("infinix", "itel"):
            return "XOS"
        return self._UNKNOWN

    @staticmethod
    def _normalize_brand_os(val: str) -> str:
        """把任意 OS 标识串归一化为 XOS / HIOS / ''（无法判定）。"""
        v = (val or "").strip().lower()
        if not v:
            return ""
        if "hios" in v:
            return "HIOS"
        if "xos" in v:
            return "XOS"
        return ""

    def _collect_brand(self, serial: str) -> str:
        """brand：ro.product.brand / ro.product.manufacturer。"""
        for prop in ("ro.product.brand", "ro.product.manufacturer"):
            val = self._getprop(serial, prop)
            if val:
                return val
        return self._UNKNOWN

    def _collect_chip(self, serial: str) -> str:
        """chip：ro.board.platform + ro.hardware → MTK / 高通 / 展锐。"""
        tokens = [
            self._getprop(serial, "ro.board.platform"),
            self._getprop(serial, "ro.hardware"),
        ]
        for token in tokens:
            mapped = self._map_chip(token)
            if mapped:
                return mapped
        return self._UNKNOWN

    @classmethod
    def _map_chip(cls, token: str) -> str:
        """按关键字前缀映射芯片平台；无法判定返回 ''。"""
        t = (token or "").strip().lower()
        if not t:
            return ""
        for prefixes, platform in cls._CHIP_RULES:
            if any(t.startswith(p) for p in prefixes):
                return platform
        return ""

    def _collect_resolution(self, serial: str) -> str:
        """resolution：wm size → "WxH"。"""
        try:
            raw = self._adb(serial, ["shell", "wm", "size"])
        except Exception:  # noqa: BLE001
            return self._UNKNOWN
        matches = DeviceAdapter._WM_SIZE_RE.findall(raw or "")
        if not matches:
            return self._UNKNOWN
        w, h = matches[-1]
        return f"{w}x{h}"


# 坐标降级步识别（VariantMerger 评估分支标签完整度时排除未命中控件的坐标降级步）。
# 形如「点击屏幕坐标(360,720)」「长按屏幕坐标(400,300)」。
_COORD_FALLBACK_RE: "re.Pattern[str]" = re.compile(r"(点击|长按)屏幕坐标\(")


class VariantMerger:
    """多设备合并（R5.4/R5.5）：把多平台录制对齐为 platform_branches.

    每个 ``(fingerprint, OperationSequence)`` → 一个 ``PlatformBranch``：
      - ``label`` = 录制设备的 ``brand_os``（如 HIOS / XOS）；
      - ``match`` = ``{"brand_os": <brand_os>, "chip": <chip 或 "any">}``（chip
        探测为 "unknown" 时降级为 "any"，对齐 design.md 的 match 形如
        ``{brand_os: HIOS, chip: any}``）；
      - ``steps`` 复用 ``YamlGenerator.steps_from_sequence``（不重复实现操作→step
        映射），各分支独立保留本平台真机实际命中的控件序列，**不强行对齐到等长**
        （R5.5：方案 B 各分支只引用本平台命中的控件）。

    default_branch 选取：步骤标签最全的分支（命中真实控件标签最多者）作为默认分支。
    同 ``brand_os`` 录制多次：后录覆盖先录并告警（R5.4，提示研发确认保留哪次）。
    """

    def __init__(self, generator: "Optional[YamlGenerator]" = None) -> None:
        # 复用 YamlGenerator 的 steps_from_sequence，不重复实现操作→step 映射。
        self._generator = generator or YamlGenerator()

    def merge(
        self, sequences: "list[tuple[EnvironmentFingerprint, OperationSequence]]"
    ) -> "tuple[list[PlatformBranch], str]":
        """合并多平台序列，返回 (平台分支列表, default_branch 标签)。

        Args:
            sequences: ``(EnvironmentFingerprint, OperationSequence)`` 列表，
                每项为某品牌/平台真机的一次录制。

        Returns:
            ``(branches, default_label)``：``branches`` 按首次出现顺序排列、同
            ``brand_os`` 去重（后录覆盖）；``default_label`` 为标签最全分支的 label，
            无分支时为空串。
        """
        # 按 brand_os(label) 聚合，保序；同 label 再现 → 后录覆盖先录并告警（R5.4）。
        by_label: "dict[str, PlatformBranch]" = {}
        order: list[str] = []
        for fp, seq in sequences or []:
            label = (fp.brand_os if fp is not None else "") or "unknown"
            branch = PlatformBranch(
                label=label,
                match=self._build_match(fp),
                steps=self._generator.steps_from_sequence(seq),
            )
            if label in by_label:
                _LOGGER.warning(
                    "同 brand_os「%s」录制多次，后录覆盖先录（请研发确认保留哪次）",
                    label,
                )
            else:
                order.append(label)
            by_label[label] = branch

        branches = [by_label[label] for label in order]
        if not branches:
            return [], ""

        # default_branch：步骤标签最全（命中真实控件标签最多）的分支；并列取靠前者。
        best_score = max(self._count_resolved_labels(b.steps) for b in branches)
        default_label = next(
            b.label
            for b in branches
            if self._count_resolved_labels(b.steps) == best_score
        )

        return branches, default_label

    @staticmethod
    def _build_match(fp: "Optional[EnvironmentFingerprint]") -> dict:
        """构造分支 match 字典：``{brand_os, chip}``，chip 未知降级为 "any"。"""
        brand_os = (fp.brand_os if fp is not None else "") or "unknown"
        chip = (fp.chip if fp is not None else "") or "unknown"
        # 芯片探测失败/未知 → 该分支对任意芯片生效（design.md：chip: any）。
        match_chip = "any" if chip == "unknown" else chip
        return {"brand_os": brand_os, "chip": match_chip}

    @staticmethod
    def _count_resolved_labels(steps: "list[dict]") -> int:
        """统计 steps 中「命中真实控件标签」的步数（非坐标降级、非 @adb/滑动）。

        坐标降级步（``点击屏幕坐标(...)`` / ``长按屏幕坐标(...)``）未命中控件、标签
        不全，不计入；引用了真实控件标签的 ``点击"X"`` / ``长按"X"`` 计入。@adb
        直通指令与滑动无控件标签，不计入「标签完整度」。步数越多代表该分支命中的
        真实控件越全，最适合作为默认分支。
        """
        count = 0
        for step in steps or []:
            action = str(step.get("action", ""))
            if _COORD_FALLBACK_RE.search(action):
                continue
            if action.startswith("点击\"") or action.startswith("长按\""):
                count += 1
        return count


# ============================================================================
# YAML_Generator 映射常量（R3，模块级便于复用 / 测试引用）
# ============================================================================

# 占位断言统一标记，待研发工程师确认后改 active（R3.4 / R7.3）。
PENDING_REVIEW: str = "pending_review"

# step 默认超时（秒）：手势类（点击/滑动/长按）需经视觉 Agent 多步推理，给较宽超时；
# @adb 直通指令绕开大模型、执行快，给较短超时（与设计 YAML 示例一致）。
STEP_TIMEOUT_GESTURE: int = 90
STEP_TIMEOUT_ADB: int = 15

# 支持的 @adb 直通指令集合（与 runner.py 维护的指令族一致，project-rules §6）。
# 录制的物理操作只能映射为其中之一，否则视为非法（runner 会判该步 ERROR）。
ADB_PASSTHROUGH_CMDS: frozenset[str] = frozenset(
    {
        "@adb:home",
        "@adb:back",
        "@adb:edit_mode",
        "@adb:volume_up",
        "@adb:volume_down",
        "@adb:volume_mute",
        "@adb:rotate_landscape",
        "@adb:rotate_portrait",
        "@adb:rotate_auto",
        "@adb:reboot",
    }
)

# 用例 id 正则（YAML用例Schema规范 §4）：SF-YYYYMM-XXXXXX-NN。
CASE_ID_RE: "re.Pattern[str]" = re.compile(r"^SF-\d{6}-\d{6}-\d{2}$")

# case 级 teardown 默认归位指令（project-rules §6，双引号在 dump_yaml 阶段处理）。
DEFAULT_TEARDOWN_ADB: str = "@adb:home"

# 优先级 → level 映射（project-rules §2 / Schema §4）：P0→L1、P1→L1、P2→L2，默认 L2。
_PRIORITY_TO_LEVEL: dict[str, str] = {"P0": "L1", "P1": "L1", "P2": "L2"}
DEFAULT_LEVEL: str = "L2"
DEFAULT_PRIORITY: str = "P2"


def priority_to_level(priority: Optional[str]) -> str:
    """优先级 → level：P0/P1→L1、P2→L2，未知/缺省 → L2（project-rules §2）。"""
    if not priority:
        return DEFAULT_LEVEL
    return _PRIORITY_TO_LEVEL.get(str(priority).strip().upper(), DEFAULT_LEVEL)


# ----------------------------------------------------------------------------
# device 真机依赖判定关键词（project-rules §7）
# ----------------------------------------------------------------------------
# 命中以下任一关键词（出现在用例 name / 任一 step 的 action·assertion 文本）→
# device = real_device_only，否则 any。仅自动检测，不提供手动改写能力（R7.4/7.5）。
REAL_DEVICE_KEYWORDS: tuple[str, ...] = (
    # 通信 / 运营商
    "SIM",
    "运营商",
    "数据流量",
    "插卡",
    "拔卡",
    "插入不同",
    "热点",
    # 特定形态
    "Pad",
    "平板",
    "双系统",
    # 整机 / 系统流程
    "OOBE",
    "恢复出厂",
    "OTA",
    "T卡",
    "升级",
    "重启",
    "重新启动",
    "多用户",
    "儿童模式",
    "省电模式",
)


def detect_device(name: str, steps: "list[dict]") -> str:
    """按 name + 所有 step 文本判定 device（project-rules §7，R7.4/7.5）。

    命中任一真机依赖关键词 → ``real_device_only``，否则 ``any``。关键词大小写
    不敏感。step 文本取其 ``action`` 与 ``assertion`` 拼接参与匹配。
    """
    parts: list[str] = [name or ""]
    for step in steps or []:
        parts.append(str(step.get("action", "")))
        parts.append(str(step.get("assertion", "")))
    haystack = "\n".join(parts).lower()
    for kw in REAL_DEVICE_KEYWORDS:
        if kw.lower() in haystack:
            return "real_device_only"
    return "any"


# ----------------------------------------------------------------------------
# 责任田 / 部门回填（project-rules §5：仓库、目录明细表为权威来源）
# ----------------------------------------------------------------------------
# project-rules §5 规定 responsibility_field / dept_l2 / dept_l3 一律以
# 07-参考/仓库、目录明细表.xlsx 为权威来源回填，不靠 AI 推断、不留「待填写」。
# 该明细表暂无随仓库提供的程序可读副本，故内置「责任模块 → 字段」映射常量承载
# 已确认的模块取值（部门已按 §5 去 SW_ 前缀对齐既有命名），并对齐既有
# smoke_cases/launcher/cases.yaml 的实际回填值（app-launcher → 桌面 / 桌面开发部
# / 系统应用开发部）。新增模块在此登记即可，保持单一数据源、便于后续以明细表
# 解析器替换为运行时查表而接口不变。
@dataclass(frozen=True)
class ModuleOwnership:
    """单个责任模块的责任田 / 部门归属（对齐明细表列）。"""

    responsibility_field: str
    dept_l3: str
    dept_l2: str


# 责任模块 → 归属。键须对齐明细表「责任模块」（如 app-launcher），不要用源 Excel 的
# Component 值（如 Launcher）。
# 2026-06-22 扩展：增加常见系统模块映射（方案B-步骤3）。
MODULE_OWNERSHIP: dict[str, ModuleOwnership] = {
    "app-launcher": ModuleOwnership(
        responsibility_field="桌面",
        dept_l3="桌面开发部",
        dept_l2="系统应用开发部",
    ),
    "wms": ModuleOwnership(
        responsibility_field="窗口管理",
        dept_l3="系统框架开发部",
        dept_l2="系统应用开发部",
    ),
    "systemui": ModuleOwnership(
        responsibility_field="系统UI",
        dept_l3="系统UI开发部",
        dept_l2="系统应用开发部",
    ),
    "settings": ModuleOwnership(
        responsibility_field="设置",
        dept_l3="设置开发部",
        dept_l2="系统应用开发部",
    ),
    "framework": ModuleOwnership(
        responsibility_field="系统框架",
        dept_l3="系统框架开发部",
        dept_l2="系统应用开发部",
    ),
}

# 占位符——本工具的 happy path 不得产出该值（project-rules §5）。
PLACEHOLDER: str = "待填写"


def lookup_module_ownership(
    module: str, ownership_table: "Optional[dict[str, ModuleOwnership]]" = None
) -> ModuleOwnership:
    """按 module 回填责任田 / 部门（project-rules §5）。

    以 ``module``（须对齐明细表「责任模块」）为键查 ``MODULE_OWNERSHIP``。命中
    则回填全部字段（不留「待填写」）；未登记的模块返回占位 ModuleOwnership 并由
    调用方按需提示研发补登记/查明细表——但既有 app-launcher 等 happy-path 模块
    恒命中。``ownership_table`` 可注入便于测试 / 后续以明细表解析器替换。
    """
    table = ownership_table if ownership_table is not None else MODULE_OWNERSHIP
    found = table.get((module or "").strip())
    if found is not None:
        return found
    return ModuleOwnership(
        responsibility_field=PLACEHOLDER, dept_l3=PLACEHOLDER, dept_l2=PLACEHOLDER
    )


class YamlGenerator:
    """用例生成（R3）：操作序列 → 含平台分支的合规用例 YAML。"""

    def steps_from_sequence(self, seq: OperationSequence) -> list[dict]:
        """单序列操作 → step 列表（含 @adb 映射与 pending_review 占位断言）。

        逐条把 Operation 映射为一个 step dict（对齐 design.md「YAML_Generator」
        映射表 + YAML用例Schema），shape::

            {"action": <str>, "assertion": <str>, "timeout": <int>,
             "status": "pending_review"}

        映射规则（R3.1/3.2/3.3/3.8）：
          - TAP 有标签           → ``点击"<label>"``；
          - TAP 无标签(none)     → 坐标降级 ``点击屏幕坐标(x,y)``（R3.8）；
          - SWIPE                → ``向{上/下/左/右}滑动``（取 Direction 中文值，R3.2）；
          - LONGPRESS 有标签     → ``长按"<label>"``；
          - LONGPRESS 无标签     → 坐标降级 ``长按屏幕坐标(x,y)``（R3.8）；
          - 物理操作(ADB)        → ``@adb:`` 直通指令（YAML 落盘时双引号包裹，R3.3）。

        每个 step 一律附 ``status: pending_review`` 占位断言（R3.4），描述
        「操作后界面应出现什么」的可观测占位，待研发工程师确认。
        """
        return [self._op_to_step(op) for op in seq.operations]

    def _op_to_step(self, op: Operation) -> dict:
        """单条 Operation → step dict。"""
        if op.op_type is OpType.ADB:
            action = self._adb_action(op)
            timeout = STEP_TIMEOUT_ADB
        elif op.op_type is OpType.SWIPE:
            action = self._swipe_action(op)
            timeout = STEP_TIMEOUT_GESTURE
        elif op.op_type is OpType.LONGPRESS:
            action = self._longpress_action(op)
            timeout = STEP_TIMEOUT_GESTURE
        else:  # 默认 TAP
            action = self._tap_action(op)
            timeout = STEP_TIMEOUT_GESTURE

        return {
            "action": action,
            "assertion": self._placeholder_assertion(op),
            "timeout": timeout,
            "status": PENDING_REVIEW,
        }

    @staticmethod
    def _tap_action(op: Operation) -> str:
        """TAP → ``点击"<label>"``；无标签时坐标降级（R3.1 / R3.8）。"""
        if op.label and op.label_source != "none":
            return f'点击"{op.label}"'
        return f"点击屏幕坐标({op.x},{op.y})"

    @staticmethod
    def _longpress_action(op: Operation) -> str:
        """LONGPRESS → ``长按"<label>"``；无标签时坐标降级（R3.8）。"""
        if op.label and op.label_source != "none":
            return f'长按"{op.label}"'
        return f"长按屏幕坐标({op.x},{op.y})"

    @staticmethod
    def _swipe_action(op: Operation) -> str:
        """SWIPE → ``向{上/下/左/右}滑动``（取 Direction 中文值，R3.2）。"""
        direction = op.direction
        # 防御：方向缺失时按竖直向下兜底（调用方应已在解析阶段填好方向）。
        value = direction.value if isinstance(direction, Direction) else Direction.DOWN.value
        return f"向{value}滑动"

    @staticmethod
    def _adb_action(op: Operation) -> str:
        """物理操作 → ``@adb:`` 直通指令字符串（R3.3）。

        ``Operation.adb_cmd`` 必须是受支持的 ``@adb:`` 指令；YAML 落盘阶段
        （task 7.3）由 representer 以双引号包裹。非法/缺失指令直接报错，避免
        生成 runner 不识别的步骤（runner 会判该步 ERROR）。
        """
        cmd = (op.adb_cmd or "").strip()
        if cmd not in ADB_PASSTHROUGH_CMDS:
            raise ValueError(
                f"非法的 @adb 直通指令: {op.adb_cmd!r}，"
                f"仅支持 {sorted(ADB_PASSTHROUGH_CMDS)}"
            )
        return cmd

    @staticmethod
    def _placeholder_assertion(op: Operation) -> str:
        """生成 pending_review 占位断言文案（R3.4），描述「操作后界面应出现什么」。"""
        if op.op_type is OpType.ADB:
            return f"执行 {op.adb_cmd} 后界面应出现预期变化（待研发确认）"
        if op.label and op.label_source != "none":
            return f'操作后界面应出现与"{op.label}"相关的预期变化（待研发确认）'
        return "操作后界面应出现预期变化（待研发确认）"

    def build_case(
        self,
        branches: list[PlatformBranch],
        default_label: str,
        fp_list: list[EnvironmentFingerprint],
        module: str,
        *,
        name: Optional[str] = None,
        priority: Optional[str] = None,
        tags: Optional[list[str]] = None,
        existing_ids: Optional["set[str]"] = None,
        ownership_table: "Optional[dict[str, ModuleOwnership]]" = None,
        now: Optional[datetime] = None,
        rng: Optional[random.Random] = None,
    ) -> dict:
        """填充对齐 YAML用例Schema 的必填字段，产出方案 B 用例 dict（R3.5/3.6/3.7/3.9）。

        Args:
            branches: 多平台分支（VariantMerger 产物）；其中 ``default_label`` 对应
                的分支步骤作为顶层 ``steps``（validate_suite 与未升级 runner 看这里）。
            default_label: 默认分支 label；非空且能在 ``branches`` 命中时其步骤作为
                顶层 steps，否则回退首个分支。
            fp_list: 各分支录制指纹（用于分支 ``recorded_on`` 留痕，可空）。
            module: 责任模块（须对齐明细表「责任模块」，如 app-launcher）。
            name: 用例名称；缺省按模块生成「<module> 录制冒烟用例」。
            priority: P0/P1/P2；决定 level（P0/P1→L1、P2→L2，缺省 L2）。
            tags: 自由标签（≥1）；缺省按模块/责任田生成。
            existing_ids: 同文件已存在的 id 集合，用于去重加后缀（R3.5）。
            ownership_table / now / rng: 测试可注入，保证可复现。

        必填字段齐全且非「待填写」：id/name/module/responsibility_field/
        dept_l3/dept_l2/level/tags(≥1)/smoke_eligible/steps(≥1)。
        ``smoke_eligible=true``、``smoke_approved=false``、``status=pending_review``。
        ``teardown`` 默认补 ``@adb:home``。``device`` 按关键词自动判定（R7.4/7.5）。
        """
        # ---- 顶层 steps：取默认分支步骤（方案 B：顶层 steps == default 分支）----
        top_steps = self._select_default_steps(branches, default_label)

        # ---- 责任田 / 部门回填（project-rules §5，不留「待填写」）----
        ownership = lookup_module_ownership(module, ownership_table)

        # ---- 名称 / 优先级 / level / tags ----
        case_name = (name or "").strip() or f"{module} 录制冒烟用例"
        prio = (priority or DEFAULT_PRIORITY).strip().upper()
        level = priority_to_level(prio)
        case_tags = self._build_tags(tags, module, ownership.responsibility_field)

        # ---- id 生成 + 同文件去重（R3.5）----
        # 注意：不能用 `existing_ids or set()`——空集为 falsy 会丢失调用方传入的
        # 累积集合，导致跨用例去重失效。
        ids_set = existing_ids if existing_ids is not None else set()
        case_id = self._generate_id(ids_set, now=now, rng=rng)

        # ---- device 自动判定（按 name + 顶层 steps 文本，project-rules §7）----
        device = detect_device(case_name, top_steps)

        case: dict = {
            "id": case_id,
            "name": case_name,
            "module": module,
            "responsibility_field": ownership.responsibility_field,
            "dept_l3": ownership.dept_l3,
            "dept_l2": ownership.dept_l2,
            "level": level,
            "tags": case_tags,
            "smoke_eligible": True,
            "smoke_approved": False,
            "device": device,
            "priority": prio,
            "status": PENDING_REVIEW,
            "steps": top_steps,
            "teardown": [{"action": DEFAULT_TEARDOWN_ADB, "timeout": STEP_TIMEOUT_ADB}],
        }

        # ---- 方案 B 平台分支扩展（未升级 loader 静默忽略，向后兼容）----
        if branches:
            case["default_branch"] = self._resolve_default_label(branches, default_label)
            case["platform_branches"] = self._branches_to_yaml(branches, fp_list)

        return case

    # ---- build_case 辅助 ----

    @staticmethod
    def _resolve_default_label(branches: list[PlatformBranch], default_label: str) -> str:
        """确定有效的 default_branch label：命中则用之，否则回退首个分支 label。"""
        labels = {b.label for b in branches}
        if default_label and default_label in labels:
            return default_label
        return branches[0].label

    def _select_default_steps(
        self, branches: list[PlatformBranch], default_label: str
    ) -> list[dict]:
        """取默认分支的 steps 作为顶层 steps；无分支时给一个占位步骤兜底。

        顶层 steps 必须非空（Schema steps≥1 / validate_suite）。分支步骤已是
        steps_from_sequence 产出的 step dict。无分支或分支步骤为空时，回退一个
        pending_review 占位步骤，保证 validate_suite 0 错误。
        """
        steps: list[dict] = []
        if branches:
            label = self._resolve_default_label(branches, default_label)
            chosen = next((b for b in branches if b.label == label), branches[0])
            steps = list(chosen.steps or [])
        if not steps:
            steps = [
                {
                    "action": DEFAULT_TEARDOWN_ADB,
                    "assertion": "录制未捕获到有效操作，请研发确认补录（待研发确认）",
                    "timeout": STEP_TIMEOUT_ADB,
                    "status": PENDING_REVIEW,
                }
            ]
        return steps

    @staticmethod
    def _build_tags(
        tags: Optional[list[str]], module: str, responsibility_field: str
    ) -> list[str]:
        """构造 tags（≥1）：优先用入参，去空去重保序；缺省按责任田/模块兜底。"""
        result: list[str] = []
        seen: set[str] = set()
        for t in tags or []:
            s = str(t).strip()
            if s and s not in seen:
                seen.add(s)
                result.append(s)
        if not result:
            for cand in (responsibility_field, module, "真机录制"):
                s = str(cand).strip()
                if s and s != PLACEHOLDER and s not in seen:
                    seen.add(s)
                    result.append(s)
        if not result:  # 极端兜底，保证 ≥1
            result = ["真机录制"]
        return result

    def _generate_id(
        self,
        existing_ids: "set[str]",
        *,
        now: Optional[datetime] = None,
        rng: Optional[random.Random] = None,
    ) -> str:
        """生成符合 ``SF-YYYYMM-XXXXXX-NN`` 的 id，并在同文件内去重（R3.5）。

        YYYYMM 取当月；XXXXXX 为随机 6 位数字；NN 为两位序号，从 01 起在与
        ``existing_ids`` 冲突时递增。同 XXXXXX 下 NN 增至 99 仍冲突则换新 XXXXXX。
        """
        moment = now or datetime.now()
        ym = moment.strftime("%Y%m")
        r = rng or random.Random()

        for _ in range(10_000):  # 充裕上界，避免极端碰撞死循环
            serial6 = f"{r.randint(0, 999999):06d}"
            for nn in range(1, 100):
                candidate = f"SF-{ym}-{serial6}-{nn:02d}"
                if candidate not in existing_ids:
                    existing_ids.add(candidate)
                    return candidate
        # 理论不可达：回退一个时间戳派生 id（仍合规格式）。
        fallback = f"SF-{ym}-{moment.strftime('%H%M%S')[:6]}-01"
        existing_ids.add(fallback)
        return fallback

    @staticmethod
    def _branches_to_yaml(
        branches: list[PlatformBranch], fp_list: list[EnvironmentFingerprint]
    ) -> list[dict]:
        """把 PlatformBranch 列表转为 YAML 分支 dict（含 recorded_on 指纹留痕）。

        指纹按顺序与分支对应（VariantMerger 保证一致顺序）；缺失则不写
        recorded_on。每个分支保留 label / match / steps（steps 为 step dict）。
        """
        fp_by_label: dict[str, EnvironmentFingerprint] = {}
        for fp in fp_list or []:
            if fp and getattr(fp, "brand_os", None):
                fp_by_label.setdefault(fp.brand_os, fp)

        out: list[dict] = []
        for idx, b in enumerate(branches):
            entry: dict = {
                "label": b.label,
                "match": dict(b.match),
                "steps": list(b.steps or []),
            }
            fp = fp_by_label.get(b.label)
            if fp is None and idx < len(fp_list or []):
                fp = fp_list[idx]
            if fp is not None:
                entry["recorded_on"] = {
                    "brand_os": fp.brand_os,
                    "chip": fp.chip,
                    "resolution": fp.resolution,
                    "serial": fp.serial,
                }
            out.append(entry)
        return out

    def dump_yaml(self, suite: dict, path: str) -> None:
        """落盘最终 Generated_YAML 到 ``smoke_cases/<模块>/``（复用 @adb 双引号风格，R7.1）。

        复用既有 ``generate_cases._AdbQuotingDumper``（方式二已实现的 SafeDumper
        子类，对以 ``@adb:`` 开头的字符串用双引号输出），**不另起炉灶重写
        representer**（project-rules §6）。dump 参数与 generate_cases 落盘保持
        一致：``allow_unicode=True / default_flow_style=False / sort_keys=False``，
        外加与方式二一致的头部注释（标注本工具来源，便于追溯）。

        - ``path`` 为目标用例文件（如 ``smoke_cases/app-launcher/cases.yaml``）；
          父目录不存在时自动创建（R7.1）。
        - 采用「临时文件 + 原子替换」写入，避免半写文件污染既有用例目录。
        """
        out_p = Path(path)
        out_p.parent.mkdir(parents=True, exist_ok=True)

        dumper = _AdbQuotingDumper if _AdbQuotingDumper is not None else yaml.SafeDumper

        tmp_p = out_p.with_suffix(out_p.suffix + ".tmp")
        with open(tmp_p, "w", encoding="utf-8") as f:
            f.write(f"# 自动生成于 {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n")
            f.write("# 工具: record_case.py（方式三：真机行为录制）\n\n")
            yaml.dump(
                suite,
                f,
                Dumper=dumper,
                allow_unicode=True,
                default_flow_style=False,
                sort_keys=False,
            )
        import os as _os  # 局部导入，避免在模块级与既有 subprocess 风格混淆

        _os.replace(tmp_p, out_p)

    def dump_artifacts(
        self,
        yaml_path: str,
        sequences: "list[OperationSequence]",
        fingerprints: "Optional[list[EnvironmentFingerprint]]" = None,
    ) -> Path:
        """落盘录制中间产物（Operation_Sequence / 快照 / 指纹）到模块目录（R7.2）。

        与最终 YAML 关联可追溯：中间产物统一放在最终 YAML 同级目录下、以最终
        YAML 文件名（去后缀）为前缀的 ``<stem>_record_artifacts`` 子目录内，使
        「哪份录制中间产物对应哪份最终用例」一目了然。

        产物布局（``yaml_path = smoke_cases/<模块>/cases.yaml`` 为例）::

            smoke_cases/<模块>/
              cases.yaml                                  # 最终 Generated_YAML
              cases_record_artifacts/
                operation_sequences.json                  # 所有录制序列（含操作明细）
                fingerprints.json                         # 各次录制环境指纹
                snapshots/                                # 界面快照引用占位目录

        Returns:
            落盘的中间产物目录 Path（便于调用方记录 / 提示研发追溯）。
        """
        out_p = Path(yaml_path)
        artifact_dir = out_p.parent / f"{out_p.stem}_record_artifacts"
        artifact_dir.mkdir(parents=True, exist_ok=True)

        # 关联元信息：指回最终 YAML，建立双向可追溯。
        meta = {
            "generated_by": "record_case.py",
            "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "final_yaml": out_p.name,
            "sequence_count": len(sequences or []),
        }

        seq_payload = {
            "meta": meta,
            "operation_sequences": [
                self._serialize_sequence(seq) for seq in (sequences or [])
            ],
        }
        with open(artifact_dir / "operation_sequences.json", "w", encoding="utf-8") as f:
            json.dump(seq_payload, f, ensure_ascii=False, indent=2)

        # 指纹：优先用显式传入；否则从各序列关联的指纹收集（R5.2）。
        fps = list(fingerprints or [])
        if not fps:
            fps = [seq.fingerprint for seq in (sequences or []) if seq.fingerprint is not None]
        fp_payload = {
            "meta": meta,
            "fingerprints": [self._serialize_fingerprint(fp) for fp in fps],
        }
        with open(artifact_dir / "fingerprints.json", "w", encoding="utf-8") as f:
            json.dump(fp_payload, f, ensure_ascii=False, indent=2)

        # 界面快照引用目录（占位，供后续 UI dump 截图归档；保证追溯结构完整）。
        (artifact_dir / "snapshots").mkdir(exist_ok=True)

        return artifact_dir

    @classmethod
    def _serialize_sequence(cls, seq: "OperationSequence") -> dict:
        """OperationSequence → JSON 友好 dict（含操作明细与关联指纹/错误）。"""
        return {
            "fingerprint": cls._serialize_fingerprint(seq.fingerprint)
            if seq.fingerprint is not None
            else None,
            "error": str(seq.error) if seq.error is not None else None,
            "operations": [cls._serialize_operation(op) for op in seq.operations],
        }

    @staticmethod
    def _serialize_operation(op: "Operation") -> dict:
        """Operation → JSON 友好 dict（枚举取 value，元组转 list）。"""
        return {
            "op_type": op.op_type.value if isinstance(op.op_type, OpType) else op.op_type,
            "x": op.x,
            "y": op.y,
            "start": list(op.start) if op.start is not None else None,
            "end": list(op.end) if op.end is not None else None,
            "direction": op.direction.value
            if isinstance(op.direction, Direction)
            else None,
            "timestamp": op.timestamp,
            "label": op.label,
            "label_source": op.label_source,
            "bounds": list(op.bounds) if op.bounds is not None else None,
            "adb_cmd": op.adb_cmd,
        }

    @staticmethod
    def _serialize_fingerprint(fp: "Optional[EnvironmentFingerprint]") -> "Optional[dict]":
        """EnvironmentFingerprint → JSON 友好 dict。"""
        if fp is None:
            return None
        return dataclasses.asdict(fp)


# ============================================================================
# CLI 主流程串联（argparse）—— 任务 12.1
# ----------------------------------------------------------------------------
# 把各组件（DeviceAdapter / FingerprintCollector / EventCapture / UIResolver /
# VariantMerger / YamlGenerator + loader 校验）按 design.md「主流程串联」与错误
# 处理表串成一条命令行管线：
#
#   per device: probe → collect 指纹 → EventCapture 录制(start/poll→stop)
#               → UIResolver 反推每个操作
#   (多设备)    → VariantMerger.merge
#               → YamlGenerator.build_case / dump_yaml + dump_artifacts
#   落盘后      → loader.load_suite + validate_suite：
#                 0 错误 → 完成；有错误 → 输出含具体错误项的报告并**保留**
#                 Generated_YAML 供研发修正（R4.3）。
#
# 为可测试性（无真机也能驱动 main）：组件以可注入的 ``RecordComponents`` 工厂承载，
# 录制会话以可注入的 ``recorder`` 承载，单测用 mock 组件直接驱动 ``run_record``。
# 组件方法实现一概不改（其它测试依赖之）。
# ============================================================================

import argparse  # noqa: E402

# 默认产物落盘根目录：harness 约定 scripts/team_smoke/smoke_cases/<模块>/（R7.1）。
_DEFAULT_SMOKE_CASES_DIR: Path = Path(__file__).resolve().parent / "smoke_cases"

# screencap 录制 Run_Dir 默认根目录（中间产物，已在 .gitignore 排除入仓，R6.3）。
_DEFAULT_RECORD_RUNS_DIR: Path = Path(__file__).resolve().parent / "_record_runs"


# 录制会话签名：(capture, profile, resolver) -> OperationSequence。
# 默认实现做 start → resolver.refresh 预热 → 轮询 poll，对每条新操作先 resolve
# (用 pre-op 缓存) 再 refresh (作为下一操作的 pre-op 缓存) → Ctrl+C → stop。
# resolver 显式入参便于测试注入；不在录制结束后批量 resolve（避免拿到回桌面快照）。
Recorder = Callable[
    ["EventCapture", TouchDeviceProfile, "UIResolver"], OperationSequence
]

# 组件工厂签名（可注入便于 mock）：
#   capture_factory(serial, adapter, profile) -> EventCapture
#   resolver_factory(serial) -> UIResolver
CaptureFactory = Callable[[str, DeviceAdapter, TouchDeviceProfile], "EventCapture"]
ResolverFactory = Callable[[str], "UIResolver"]


def _default_capture_factory(
    serial: str, adapter: DeviceAdapter, profile: TouchDeviceProfile
) -> "EventCapture":
    """默认 EventCapture 工厂：绑定序列号 / adapter / profile（adb 走真实实现）。"""
    return EventCapture(adapter=adapter, profile=profile, serial=serial)


def _default_resolver_factory(serial: str) -> "UIResolver":
    """默认 UIResolver 工厂：复用 dump_ui 真实实现。"""
    return UIResolver(serial=serial)


def _default_recorder(
    capture: "EventCapture",
    profile: TouchDeviceProfile,
    resolver: "UIResolver",
) -> OperationSequence:
    """默认录制会话：start → resolver.refresh 预热 → 轮询 poll 流式产出操作 →
    每条新操作先 resolve(pre-op 快照) 再 refresh(下一条操作的 pre-op 快照) → Ctrl+C → stop。

    研发工程师在真机上手动操作，工具持续轮询已抬手的操作。**关键：解析必须在
    录制过程中逐操作进行，不能在录制结束后批量 resolve**——录制结束时设备已回
    桌面，``dump_xml`` 拿到的是桌面快照，会把所有操作错配为桌面图标（design.md
    §3 「每个操作抬手后触发 uiautomator dump」明确要求 dump 在抬手时触发）。

    pre-op 快照协议：
      - ``capture.start`` 之后立即 ``resolver.refresh(serial)`` 预热缓存（即
        op_0 之前看到的 UI，例如桌面初始状态）；
      - 每当 ``capture.poll`` 产出一条新操作 ``op_i``：先 ``resolver.resolve(op_i)``
        （用当前缓存——op_i 抬起前那一帧）→ 再 ``resolver.refresh(serial)``
        （把刚刷新的最新 UI 作为下一条操作 ``op_{i+1}`` 的 pre-op 缓存）。

    按 Ctrl+C（KeyboardInterrupt）优雅结束录制，仍由 ``stop`` 返回已录制的完整
    Operation_Sequence（不丢已录数据）。``start`` 若因序列号不在线抛
    ``DeviceNotFoundError`` 则向上抛出，由调用方按错误处理表归类（R1.6）。

    Ctrl+C 鲁棒性（用户唯一的结束方式，必须能在任意点优雅停下）：

      1. ``resolver.refresh`` 内部走 ~1-2 秒 ``uiautomator dump`` + ``cat``，是
         真机录制中阻塞最久的一步，因此 Ctrl+C 极易落在 refresh 的
         ``subprocess.run`` 里。每处 refresh 调用都包了 ``try/except
         KeyboardInterrupt``，捕获后置 ``stop=True`` 让流程进入收尾分支，**不**
         向上抛——避免「主循环 KI 未被吃掉 → 收尾分支再次 refresh 又被第二次
         KI 打断 → ``capture.stop()`` 没机会返回 → 录到的事件全丢」。
      2. 收尾分支**绝不再调用** ``resolver.refresh``：录制即将停止，已经没有
         「下一条操作」需要 pre-op 快照；继续 dump 只会延长阻塞窗口、给用户
         的第二次 Ctrl+C 更大命中机会。收尾仅做一次 ``capture.poll`` 把尾部
         事件取出 + ``resolve``（用最后一次有效 pre-op 缓存做命中判定，命中
         不到则坐标降级——遵循 ``UIResolver`` 既有 fallback 语义，R2.6）。
      3. 收尾分支的 ``resolver.resolve`` 同样可能被第二/三次 Ctrl+C 打断；打断
         后跳出收尾循环，剩余尾部操作保留坐标降级标签。无论 KI 落在哪一处，
         本函数**始终**返回 ``capture.stop()`` 的产物（不向上抛 KeyboardInterrupt
         也不抛任何其它异常），让 ``record_one_device`` 永远拿到可用序列、能
         调用 ``YamlGenerator`` 落盘 yaml。
    """
    import time as _time  # 局部导入，避免改动模块级 import 风格

    capture.start(profile)

    serial = getattr(capture, "_serial", "") or getattr(capture, "serial", "")
    print("  ● 录制中……请在真机上手动操作，完成后按 Ctrl+C 结束本设备录制。")
    op_count = 0
    stop = False

    # 预热缓存：op_0 之前的 UI 状态（典型为桌面初始态）。Ctrl+C 落在这里时
    # 直接置 stop=True，让收尾分支照常执行 + ``capture.stop()`` 返回（空）序列。
    try:
        resolver.refresh(serial)
    except KeyboardInterrupt:
        stop = True

    try:
        while not stop:
            for op in capture.poll():
                op_count += 1
                # 用当前缓存（pre-op 快照）做命中判定，不在 resolve 内 dump。
                try:
                    resolver.resolve(op)
                except KeyboardInterrupt:
                    stop = True
                    break
                # 刷新缓存为下一条操作的 pre-op 快照。该 ~1-2 秒 dump 是 Ctrl+C
                # 最常见落点；捕获后置 stop=True 进入收尾分支，**不**向上抛。
                try:
                    resolver.refresh(serial)
                except KeyboardInterrupt:
                    stop = True
                    break
                _LOGGER.debug("已记录操作 #%d: %s", op_count, op.op_type)
            if not stop:
                _time.sleep(0.05)
    except KeyboardInterrupt:
        # 主循环内 ``capture.poll`` / ``_time.sleep`` 等其它点的 Ctrl+C 兜底。
        stop = True

    # 收尾：尾部事件再走一轮 poll 解析 + 命中判定，**不再 refresh**（见函数
    # docstring §2）。第二/三次 Ctrl+C 落在 resolve 上时跳出收尾，但仍能走到
    # 下面的 ``capture.stop()`` 返回完整序列。
    try:
        for op in capture.poll():
            op_count += 1
            try:
                resolver.resolve(op)
            except KeyboardInterrupt:
                break
    except KeyboardInterrupt:
        pass

    if stop:
        print(f"\n  ● 收到结束信号，停止录制（已记录 {op_count} 个操作）。")
    # 标记用户主动结束：到这里说明录制由 Ctrl+C 结束，子进程被控制台信号顺带杀掉
    # 属正常收尾，避免 capture.stop() 把它误判为 adb 断连（真断连已在 poll 阶段捕获）。
    if hasattr(capture, "request_stop"):
        capture.request_stop()
    return capture.stop()


@dataclass
class RecordComponents:
    """录制管线的可注入组件集合（默认指向真实实现；单测注入 mock）。"""

    adapter: DeviceAdapter = field(default_factory=DeviceAdapter)
    fingerprint: FingerprintCollector = field(default_factory=FingerprintCollector)
    merger: VariantMerger = field(default_factory=VariantMerger)
    generator: YamlGenerator = field(default_factory=YamlGenerator)
    loader: "object" = None  # autoglm_test.loader.TestCaseLoader（延迟构造，避免顶层硬依赖）
    capture_factory: CaptureFactory = _default_capture_factory
    resolver_factory: ResolverFactory = _default_resolver_factory
    # screencap 录制路径采集器（--collector screencap 分流时使用；dump 路径不触及）。
    screencap_collector: ScreencapCollector = field(default_factory=ScreencapCollector)

    def get_loader(self):
        """返回 loader（缺省时延迟构造 TestCaseLoader，复用既有校验，不另起炉灶）。"""
        if self.loader is None:
            from autoglm_test.loader import TestCaseLoader

            self.loader = TestCaseLoader()
        return self.loader


@dataclass
class DeviceRecordResult:
    """单台设备的录制结果（成功含序列/指纹；失败含错误，错误信息均带序列号）。"""

    serial: str
    fingerprint: Optional[EnvironmentFingerprint] = None
    sequence: Optional[OperationSequence] = None
    error: Optional[Exception] = None

    @property
    def ok(self) -> bool:
        """是否产出了可用的 Operation_Sequence（断连仍算 ok，保留已录数据）。"""
        return self.sequence is not None


@dataclass
class RecordRunResult:
    """整次 CLI 运行的汇总结果（便于单测断言，不依赖 stdout）。"""

    exit_code: int
    output_path: Optional[Path] = None
    validation_errors: list = field(default_factory=list)
    device_results: list = field(default_factory=list)
    artifact_dir: Optional[Path] = None


def record_one_device(
    serial: str,
    components: RecordComponents,
    *,
    recorder: Recorder,
) -> DeviceRecordResult:
    """对单台设备执行 probe → 指纹采集 → 录制（含 inline UI 反推）→ 返回 DeviceRecordResult。

    **架构注意**：UIResolver 必须**在录制过程中**逐操作做命中判定（pre-op 快照
    模式，见 ``_default_recorder`` 文档），而不是录制结束后批量 resolve——录制
    结束时设备已回桌面，``dump_xml`` 拿到的是桌面快照，会把所有操作错配为桌面
    图标（design.md §3）。本函数因此把 resolver 显式传给 recorder，由 recorder
    在 poll 循环里调用 ``resolver.resolve`` + ``resolver.refresh``。

    错误处理（对齐 design.md 错误处理表，错误信息均含序列号）：
      - 触摸节点探测失败 → ``ProbeError``（R6.3），终止该设备、返回错误；
      - 序列号不在 adb 在线列表 → ``DeviceNotFoundError``（R1.6），返回错误；
      - 录制中 adb 断连 → ``stop`` 返回的序列 ``error`` 携带 ``DeviceConnectionError``
        （R1.7），**保留**已录序列并把错误一并记入结果（不丢数据）。
    """
    # 1) 探测触摸节点 + 坐标值域（probe-fail → ProbeError，含序列号，R6.3）。
    try:
        profile = components.adapter.probe(serial)
    except (ProbeError, DeviceNotFoundError) as exc:
        return DeviceRecordResult(serial=serial, error=exc)

    # 2) 采集设备环境指纹（逐字段降级，不中断，R5.6）。
    fingerprint = components.fingerprint.collect(serial)

    # 3) 构造 capture / resolver；recorder 在 poll 循环内 inline 调用 resolver
    #    完成 pre-op 快照命中判定（不再于录制结束后批量 resolve）。
    capture = components.capture_factory(serial, components.adapter, profile)
    resolver = components.resolver_factory(serial)
    try:
        sequence = recorder(capture, profile, resolver)
    except DeviceNotFoundError as exc:
        return DeviceRecordResult(serial=serial, fingerprint=fingerprint, error=exc)

    # 4) 关联指纹（R5.2）。断连错误（R1.7）随序列返回，保留已录数据。
    #    UIResolver 反推已在录制过程中 inline 完成，此处不再批量 resolve——避免
    #    拿到的 dump 是「录制结束后的桌面快照」而把所有操作错配为桌面图标。
    sequence.fingerprint = fingerprint
    return DeviceRecordResult(
        serial=serial,
        fingerprint=fingerprint,
        sequence=sequence,
        error=sequence.error,
    )


def _default_output_path(module: str) -> Path:
    """默认产物路径：``smoke_cases/<模块>/cases.yaml``（R7.1）。"""
    return _DEFAULT_SMOKE_CASES_DIR / (module or "unknown") / "cases.yaml"


def build_arg_parser() -> argparse.ArgumentParser:
    """构造 record_case.py 的 argparse 解析器。"""
    parser = argparse.ArgumentParser(
        prog="record_case.py",
        description=(
            "真机行为录制生成冒烟用例（方式三）：研发在真机手动操作，反推对齐 "
            "YAML用例Schema、可过 validate_suite 的合规用例 YAML。"
        ),
    )
    parser.add_argument(
        "--device",
        dest="devices",
        action="append",
        required=True,
        metavar="SERIAL",
        help="目标设备序列号；可重复传入多台设备做跨平台录制（每台各录一次）。",
    )
    parser.add_argument(
        "--module",
        required=True,
        help="责任模块（须对齐仓库、目录明细表「责任模块」，如 app-launcher）。",
    )
    parser.add_argument(
        "--collector",
        choices=["dump", "screencap"],
        default="dump",
        help=(
            "控件反推方式：dump=既有 uiautomator 控件树反推（默认，向后兼容、直接生成 "
            "cases.yaml）；screencap=抬手截图录制（推荐，只产出 Run_Dir 中间产物，"
            "再用 record_to_yaml.py 做 AI 视觉反推生成 cases.yaml）。"
        ),
    )
    parser.add_argument(
        "--default",
        dest="default_label",
        default=None,
        metavar="LABEL",
        help="指定默认平台分支 label（如 HIOS）；缺省自动选标签最全的分支。",
    )
    parser.add_argument("--name", default=None, help="用例名称；缺省按模块生成。")
    parser.add_argument(
        "--priority",
        default=None,
        choices=["P0", "P1", "P2"],
        help="用例优先级（P0/P1→L1、P2→L2，缺省 L2）。",
    )
    parser.add_argument(
        "--output",
        default=None,
        metavar="PATH",
        help="产物 YAML 路径；缺省 smoke_cases/<模块>/cases.yaml。",
    )
    # --stop 仅为文档化结束方式：录制实际通过 Ctrl+C（KeyboardInterrupt）优雅结束。
    parser.add_argument(
        "--stop",
        action="store_true",
        help="（说明项）录制通过 Ctrl+C 结束；本标记仅作文档提示，不改变行为。",
    )
    return parser


def _default_run_dir(module: str, serial: str) -> Path:
    """screencap 录制 Run_Dir 默认路径：``_record_runs/<模块>_<序列号>_<时间戳>/``。

    序列号可能含 adb transport 风格的特殊字符（如 ``192.168.1.2:5555``），统一把
    非 ``[\\w.-]`` 字符替换为 ``_``，保证落盘目录名在 Windows 上合法。
    """
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    safe_serial = re.sub(r"[^\w.-]", "_", serial or "unknown")
    return _DEFAULT_RECORD_RUNS_DIR / f"{module or 'unknown'}_{safe_serial}_{ts}"


def _run_record_screencap(
    args: argparse.Namespace,
    components: RecordComponents,
) -> RecordRunResult:
    """``--collector screencap`` 录制主流程：逐设备录制产出 Run_Dir，不生成 cases.yaml。

    与 dump 路径（``run_record`` 主体）解耦：复用 ``DeviceAdapter`` 探测、
    ``capture_factory`` 构造 ``EventCapture``、``ScreencapCollector.collect`` 串联
    「事件 + 抬手截图 + 指纹」，最终各设备落盘独立 Run_Dir
    （``operation_sequences.json`` / ``fingerprints.json`` / ``screenshots/``）。

    错误处理（与 dump 路径同源，信息均含序列号）：
      - 触摸节点探测失败 → ``ProbeError``（R6.3），跳过该设备；
      - 序列号不在 adb 在线列表 → ``DeviceNotFoundError``（R1.6，由 collect 内
        ``capture.start`` 抛出），跳过该设备；
      - 录制中 adb 断连 → ``sequence.error`` 携带 ``DeviceConnectionError``
        （R1.7），**保留**已落盘 Run_Dir 与已录数据。

    退出码：0=至少一台设备产出可用 Run_Dir；2=所有设备均失败（无任何 Run_Dir）。
    """
    device_results: list[DeviceRecordResult] = []
    run_dirs: list[Path] = []

    for serial in args.devices:
        print(f"▶ 设备 {serial}: 开始探测与录制（screencap）……")
        # 1) 探测触摸节点 + 坐标值域（probe-fail / 不在线 → 跳过该设备）。
        try:
            profile = components.adapter.probe(serial)
        except (ProbeError, DeviceNotFoundError) as exc:
            print(f"  ✖ 设备 {serial} 探测失败：{exc}")
            device_results.append(DeviceRecordResult(serial=serial, error=exc))
            continue

        run_dir = _default_run_dir(args.module, serial)
        capture = components.capture_factory(serial, components.adapter, profile)

        # 2) 串联录制（含 Initial_Screenshot + 抬手截图 + 指纹 + 落盘）。
        try:
            sequence = components.screencap_collector.collect(
                serial, profile, run_dir, capture
            )
        except DeviceNotFoundError as exc:  # R1.6：序列号不在线
            print(f"  ✖ 设备 {serial} 不在线：{exc}")
            device_results.append(DeviceRecordResult(serial=serial, error=exc))
            continue

        run_dirs.append(run_dir)
        if sequence.error is not None:  # R1.7：断连仍保留已录数据
            print(f"  ✖ 设备 {serial} 已记录数据但发生错误：{sequence.error}")
        print(f"  ✔ 录制完成（{len(sequence.operations)} 个操作），Run_Dir：{run_dir}")
        device_results.append(
            DeviceRecordResult(
                serial=serial,
                fingerprint=sequence.fingerprint,
                sequence=sequence,
                error=sequence.error,
            )
        )

    usable = [r for r in device_results if r.ok]
    if not usable:
        print("✖ 所有设备均未产出可用录制序列，终止（未生成 Run_Dir）。")
        return RecordRunResult(exit_code=2, device_results=device_results)

    print("✔ 录制阶段完成（screencap 模式只产出 Run_Dir，不生成 cases.yaml）。")
    print("  下一步：用 record_to_yaml.py 对 Run_Dir 做多模态 AI 视觉反推生成 cases.yaml：")
    if len(run_dirs) >= 2:
        joined = " ".join(str(rd) for rd in run_dirs)
        print(f"    py scripts\\team_smoke\\record_to_yaml.py {joined} --merge --module {args.module}")
    else:
        for rd in run_dirs:
            print(f"    py scripts\\team_smoke\\record_to_yaml.py {rd} --module {args.module}")

    return RecordRunResult(
        exit_code=0,
        output_path=None,
        validation_errors=[],
        device_results=device_results,
        artifact_dir=run_dirs[0] if run_dirs else None,
    )


def run_record(
    args: argparse.Namespace,
    *,
    components: Optional[RecordComponents] = None,
    recorder: Optional[Recorder] = None,
) -> RecordRunResult:
    """执行录制主流程并返回汇总结果（可被单测以 mock 组件直接驱动）。

    流程：逐设备 record_one_device → 收集 (指纹, 序列) → VariantMerger.merge →
    YamlGenerator.build_case → 包成 suite dict 落盘（dump_yaml + dump_artifacts）→
    loader.load_suite + validate_suite。校验 0 错误返回 exit_code=0；有错误时
    **保留**已落盘 YAML 并把错误项汇总进结果（exit_code=1，R4.3）。所有设备均失败
    （无任何可用序列）时不落盘，返回 exit_code=2。
    """
    components = components or RecordComponents()
    recorder = recorder or _default_recorder

    # --collector screencap：只录制、产出 Run_Dir 中间产物，不生成 cases.yaml
    # （R1.5）。YAML 由解耦的 record_to_yaml.py 离线 AI 视觉反推生成。dump 路径
    # （下文）保持向后兼容、完全不变。
    if getattr(args, "collector", "dump") == "screencap":
        return _run_record_screencap(args, components)

    # ---- 逐设备录制 ----
    device_results: list[DeviceRecordResult] = []
    for serial in args.devices:
        print(f"▶ 设备 {serial}: 开始探测与录制……")
        result = record_one_device(serial, components, recorder=recorder)
        if result.error is not None:
            # 断连(R1.7)仍保留序列；探测/不在线(R6.3/R1.6)无序列。
            tag = "已记录数据但" if result.ok else ""
            print(f"  ✖ 设备 {serial} {tag}发生错误：{result.error}")
        device_results.append(result)

    # ---- 收集可用序列（断连也保留已录数据）----
    usable = [r for r in device_results if r.ok]
    if not usable:
        print("✖ 所有设备均未产出可用录制序列，终止（未落盘）。")
        return RecordRunResult(exit_code=2, device_results=device_results)

    sequences: list[tuple[EnvironmentFingerprint, OperationSequence]] = [
        (r.fingerprint or EnvironmentFingerprint(serial=r.serial), r.sequence)  # type: ignore[misc]
        for r in usable
    ]
    fp_list = [fp for fp, _ in sequences]

    # ---- 多设备对齐为平台分支（单设备亦走同一路径，产出单分支）----
    branches, auto_default = components.merger.merge(sequences)
    default_label = args.default_label or auto_default

    # ---- 生成用例 dict + 包成 suite ----
    case = components.generator.build_case(
        branches=branches,
        default_label=default_label,
        fp_list=fp_list,
        module=args.module,
        name=args.name,
        priority=args.priority,
    )
    suite = _wrap_suite(case, args.module)

    # ---- 落盘 YAML + 中间产物 ----
    out_path = Path(args.output) if args.output else _default_output_path(args.module)
    components.generator.dump_yaml(suite, str(out_path))
    artifact_dir = components.generator.dump_artifacts(
        str(out_path),
        [r.sequence for r in usable if r.sequence is not None],
        fingerprints=fp_list,
    )
    print(f"✔ 已生成用例 YAML：{out_path}")
    print(f"  中间产物目录：{artifact_dir}")

    # ---- 复用 loader 校验：0 错误 → 完成；有错误 → 报告并保留 YAML（R4.3）----
    loader = components.get_loader()
    loaded = loader.load_suite(str(out_path))
    validation_errors = loader.validate_suite(loaded)

    if validation_errors:
        print("✖ validate_suite 校验未通过，发现以下错误项（已保留 YAML 供修正）：")
        for i, err in enumerate(validation_errors, 1):
            print(f"    {i}. {err}")
        print(f"  请修正后重跑校验。Generated_YAML 保留于：{out_path}")
        return RecordRunResult(
            exit_code=1,
            output_path=out_path,
            validation_errors=validation_errors,
            device_results=device_results,
            artifact_dir=artifact_dir,
        )

    print("✔ validate_suite 校验通过（0 错误），录制生成完成。")
    return RecordRunResult(
        exit_code=0,
        output_path=out_path,
        validation_errors=[],
        device_results=device_results,
        artifact_dir=artifact_dir,
    )


def _wrap_suite(case: dict, module: str) -> dict:
    """把单条 build_case 用例包成 loader 期望的 suite dict（suite + cases）。

    suite 级 setup/teardown 用 ``@adb:home`` 归位（project-rules §6），与既有
    smoke_cases 落盘结构一致。
    """
    return {
        "suite": {
            "name": f"{module} 录制冒烟用例",
            "description": "真机录制生成（方式三：record_case.py）",
            "setup": [{"action": DEFAULT_TEARDOWN_ADB}],
            "teardown": [{"action": DEFAULT_TEARDOWN_ADB}],
        },
        "cases": [case],
    }


def main(argv: "Optional[list[str]]" = None) -> int:
    """CLI 入口：解析参数并执行录制主流程，返回进程退出码。

    退出码：0=校验通过完成；1=校验有错误（已保留 YAML 供修正，R4.3）；
    2=所有设备均失败、无可用序列（未落盘）。
    """
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    result = run_record(args)
    return result.exit_code


if __name__ == "__main__":
    sys.exit(main())
