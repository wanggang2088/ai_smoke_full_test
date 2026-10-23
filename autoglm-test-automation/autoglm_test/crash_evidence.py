"""Crash / ANR 证据采集与判定（需求 B，design §4）。

纯函数为主：adb 采集函数与时钟都由调用方注入（runner 只做胶水），本模块不 import runner。

- 窗口：前置门通过后读一次设备 ``date``（起点），teardown 后再读一次（终点）。
- 来源（全部只读，**绝不执行 ``logcat -c``**）：``logcat -d -b crash -v epoch``、
  ``dumpsys dropbox <date>`` 列表 + 白名单 tag 逐条 ``--print '<头行时间>' <tag>``（≤5 条）。
- 判定：被测包（launch / agent_launch / foreground / crash_dialog）或 system_server 的
  确定性事件 → 由 runner 插入 confidence=1.0 的合成证据步骤并改判 FAILED。
- 失败隔离：所有异常在本模块内吞掉，只记 status=partial/failed 与 warning，绝不改变结论。
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# 命令与常量
# ---------------------------------------------------------------------------

# 格式串连同 date 作为**一个** shell 字符串：拆成多个 argv 时 adb 按空格拼接，
# 设备端 date 收到多个参数会被当成"设置时间"的输入而报错。
DATE_SHELL = "date '+%s %Y-%m-%d %H:%M:%S %z'"
DATE_ARGV = ["shell", DATE_SHELL]
LOGCAT_SHELL = "logcat -d -b crash -v epoch | tail -c 524288"
DROPBOX_PRINT_HEAD_BYTES = 262144
# 与 runner._wait_focus_package / _read_foreground_package 同写法：末尾 `; true`
# 让 grep 无匹配时退出码仍为 0，否则 _adb_run 会抛 RuntimeError 被误计为采样失败。
FOCUS_SHELL = "dumpsys window | grep -m 1 mCurrentFocus; true"
FOCUS_TIMEOUT = 3
FOCUS_ACTION = "@adb:crash_evidence_focus"

DEFAULT_BUDGET_SEC = 20       # 单用例采集总预算（预采集 + 最终采集共享）
PRE_BUDGET_CAP = 8            # 重试前预采集上限
CMD_TIMEOUT_CAP = 10          # 单命令超时上限
DEFAULT_START_GRACE_SEC = 20  # 只有头行时间的 ANR/native 事件在起点后该时长内不作判定依据
CLOCK_SKEW_SEC = 60
CORROBORATE_AFTER_SEC = 5
DEDUP_SEC = 5
MAX_PRINT_ENTRIES = 5
MAX_TEST_PACKAGES = 20
EVENT_LINES = 200             # 产物 json 中每条事件的片段行数上限
SNIPPET_LINES = 40            # 内存 / HTML 片段行数上限
EVENT_SUMMARY_MAX = 160
SUMMARY_EVENTS = 3
SUMMARY_TEXT = 80

SUMMARY_MAX_BYTES = 768
SYNTHETIC_MAX_BYTES = 1024
CASE_EXTRA_MAX_BYTES = 2048
ARTIFACT_JSON_MAX = 128 * 1024
ARTIFACT_RAW_MAX = 384 * 1024

CRASH_DETECTED_PREFIX = "CRASH_DETECTED:"
SYNTHETIC_ACTION = "[框架] 崩溃/ANR 证据检查"
SYNTHETIC_ASSERTION = "无被测包/system_server 崩溃或ANR"
SYNTHETIC_EXECUTOR = "crash_evidence"

# dropbox tag 白名单 → 事件类型。SYSTEM_TOMBSTONE* 不纳入（与 *_native_crash 重复、体积大、可能是 proto）。
TAG_TYPES: dict[str, str] = {
    "data_app_crash": "crash",
    "system_app_crash": "crash",
    "data_app_anr": "anr",
    "system_app_anr": "anr",
    "data_app_native_crash": "native_crash",
    "system_app_native_crash": "native_crash",
    "system_server_crash": "system_server",
    "system_server_native_crash": "system_server",
    "system_server_anr": "system_server",
    "system_server_watchdog": "watchdog",
}
APP_TYPES = frozenset({"crash", "anr", "native_crash"})
SYSTEM_TYPES = frozenset({"system_server", "watchdog"})
_FAMILY = {
    "crash": "crash", "native_crash": "native", "anr": "anr",
    "system_server": "system", "watchdog": "system",
}
STRONG_SOURCES = frozenset({"launch", "agent_launch"})
SYSTEM_PACKAGE = "system_server"

# 前台排除名单（只作用于 foreground / crash_dialog 来源；launch / agent_launch 不受限）
FOREGROUND_EXCLUDE = frozenset({
    # 框架/工具
    "android", "com.android.adbkeyboard", "com.android.shell",
    "com.github.uiautomator", "com.github.uiautomator.test",
    "io.appium.uiautomator2.server", "io.appium.uiautomator2.server.test",
    # 跨用例共用的系统组件（用例只是途经其弹窗/页面）
    "com.google.android.gms", "com.android.vending",
    "com.google.android.permissioncontroller", "com.android.permissioncontroller",
    "com.google.android.packageinstaller", "com.android.packageinstaller",
    "com.android.intentresolver", "com.google.android.webview", "com.android.webview",
})
SYSTEMUI_PACKAGE = "com.android.systemui"
# 与 runner._NOTIFICATION_SHADE_WINDOW_HINTS 同表，另加 navigationbar
_SYSTEMUI_WINDOW_HINTS = ("notificationshade", "statusbar", "shadewindow", "navigationbar")

# 设备掉线关键词：原结论 ERROR 且命中时不改判（与插件 REASON_DEVICE_LOST 规则同表）
DEVICE_LOST_KEYWORDS = (
    "device offline", "adb offline", "device not found", "unauthorized",
    "设备连接", "设备未就绪", "deviceconnectionerror",
)

# ---------------------------------------------------------------------------
# 正则
# ---------------------------------------------------------------------------

_DATE_LINE_RE = re.compile(r"^(\d+) (\d{4}-\d{2}-\d{2}) (\d{2}:\d{2}:\d{2}) ([+-]\d{4})$")
_DATE_ARG_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_TS_ARG_RE = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")
# 与 runner._PACKAGE_NAME_RE 相同（本模块不 import runner）
_PACKAGE_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*(\.[A-Za-z0-9_]+)+$")
_LOGCAT_EPOCH_RE = re.compile(
    r"^\s*(\d{9,11}\.\d{3})\s+(\d+)\s+(\d+)\s+([VDIWEF])\s+(.*?)\s*:\s?(.*)$"
)
_LOGCAT_THREADTIME_RE = re.compile(
    r"^(\d\d-\d\d) (\d\d:\d\d:\d\d)(\.\d{3})\s+(\d+)\s+(\d+)\s+([VDIWEF])\s+(.*?)\s*:\s(.*)$"
)
_JAVA_PROCESS_RE = re.compile(r"Process: ([A-Za-z0-9_.:]+), PID: (\d+)")
_NATIVE_PROCESS_RE = re.compile(r">>> (\S+) <<<")
_SIGNAL_RE = re.compile(r"signal \d+ \(\w+\)")
_ABORT_RE = re.compile(r"Abort message:\s*(.*)")
_NATIVE_TAGS = frozenset({"DEBUG", "crash_dump64", "crash_dump32"})
_DROPBOX_HEAD_RE = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}) (\S+) \(")
# 不能用 \S+：预览形如 `Process: com.android.settings/PID: 12345/…`，字符集遇 `/` 即停
_PREVIEW_PROCESS_RE = re.compile(r"Process: ([A-Za-z0-9_.:]+)")
_BLOCK_SEP_RE = re.compile(r"^={10,}$")
_KV_RE = re.compile(r"^([A-Za-z][A-Za-z0-9_-]*):\s?(.*)$")
_EXC_LINE_RE = re.compile(r"^([\w$]+\.)+[\w$]*(Exception|Error|Throwable)\b")
_EXC_CLASS_RE = re.compile(r"^(?:[\w$]+\.)+[\w$]*(?:Exception|Error|Throwable)\b")
_ANR_TRACE_TIME_RE = re.compile(
    r"----- pid \d+ at (\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})(\.\d+)?([+-]\d{4})? -----"
)
_CPU_USAGE_TIME_RE = re.compile(r"CPU usage from .*?\((\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})")
_NATIVE_TS_RE = re.compile(r"Timestamp: (\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})(\.\d+)?([+-]\d{4})?")
_CRASH_DIALOG_RE = re.compile(r"Application (?:Error|Not Responding): ([A-Za-z][\w.]*)")
_FOCUS_PACKAGE_RE = re.compile(r"mCurrentFocus=Window\{[^}]*?\s([A-Za-z][\w.]*)/")

# ---------------------------------------------------------------------------
# 时间工具
# ---------------------------------------------------------------------------


def _monotonic() -> float:
    """默认时钟（测试 monkeypatch 本函数模拟慢命令，不动全局 time.monotonic）。"""
    return time.monotonic()


def _tzinfo(tz: str) -> timezone:
    sign = -1 if tz.startswith("-") else 1
    return timezone(sign * timedelta(hours=int(tz[1:3]), minutes=int(tz[3:5])))


def local_to_epoch(local: str, tz: str) -> int | None:
    """``YYYY-MM-DD HH:MM:SS`` + ``%z`` → epoch 秒；非法输入返回 None。"""
    try:
        dt = datetime.strptime(local, "%Y-%m-%d %H:%M:%S").replace(tzinfo=_tzinfo(tz))
        return int(dt.timestamp())
    except (ValueError, TypeError, IndexError):
        return None


def epoch_to_local(epoch: float, tz: str) -> str:
    return datetime.fromtimestamp(int(epoch), _tzinfo(tz)).strftime("%Y-%m-%d %H:%M:%S")


def epoch_iso(epoch: float | None, tz: str) -> str | None:
    if epoch is None:
        return None
    try:
        return datetime.fromtimestamp(int(epoch), _tzinfo(tz)).isoformat()
    except (ValueError, OverflowError, OSError, TypeError, IndexError):
        return None


@dataclass
class ClockPoint:
    """一次设备 ``date`` 读数 + host monotonic。"""
    epoch: int
    date: str
    time: str
    tz: str
    mono: float = 0.0


def parse_date_line(text: str | None) -> tuple[int, str, str, str] | None:
    """解析 ``date '+%s %Y-%m-%d %H:%M:%S %z'`` 输出；不匹配返回 None。"""
    s = (text or "").strip()
    m = _DATE_LINE_RE.match(s)
    if not m:
        return None
    return int(m.group(1)), m.group(2), m.group(3), m.group(4)


def window_dates(lo: int, hi: int, tz: str) -> list[str]:
    """把 [lo, hi] 换算成 tz（终点时区）下的本地日期，跨日时 2 个。"""
    dates: list[str] = []
    for ep in (lo, hi):
        d = epoch_to_local(ep, tz)[:10]
        if d not in dates:
            dates.append(d)
    return dates[:2]


# ---------------------------------------------------------------------------
# 上下文
# ---------------------------------------------------------------------------


@dataclass
class CrashEvidenceContext:
    """单条用例的证据上下文；生命周期严格限定在一次 run_case 内（runner 负责清空）。"""
    case_id: str = ""
    module: str = ""
    output_case_id: str = ""
    budget_total: float = DEFAULT_BUDGET_SEC
    start_grace: int = DEFAULT_START_GRACE_SEC
    start: ClockPoint | None = None
    budget_used: float = 0.0
    status: str = "ok"            # 起点时钟不可用时为 failed
    reason: str = ""
    test_packages: dict[str, list[str]] = field(
        default_factory=lambda: {SYSTEM_PACKAGE: ["system"]}
    )
    flags: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    pre_events: list[dict[str, Any]] = field(default_factory=list)
    pre_collected: bool = False
    retry_blocked: bool = False
    foreground_disabled: bool = False
    fg_fail_streak: int = 0
    lock: Any = field(default_factory=threading.Lock, repr=False, compare=False)

    def budget_left(self) -> float:
        return max(0.0, float(self.budget_total) - float(self.budget_used))

    def note_package(self, pkg: str, source: str) -> bool:
        """登记被测包（线程安全；Agent 线程会调）。包名须合法，最多 MAX_TEST_PACKAGES 个。"""
        if not isinstance(pkg, str) or not _PACKAGE_NAME_RE.match(pkg):
            return False
        with self.lock:
            if pkg not in self.test_packages and len(self.test_packages) >= MAX_TEST_PACKAGES:
                return False
            sources = self.test_packages.setdefault(pkg, [])
            if source not in sources:
                sources.append(source)
            return True

    def note_flag(self, flag: str) -> None:
        with self.lock:
            if flag not in self.flags:
                self.flags.append(flag)

    def add_note(self, note: str) -> None:
        with self.lock:
            if note not in self.notes:
                self.notes.append(note)

    def packages_snapshot(self) -> dict[str, list[str]]:
        with self.lock:
            return {k: list(v) for k, v in self.test_packages.items()}

# ---------------------------------------------------------------------------
# 脱敏 / 包名 / 被测包匹配 / 焦点解析
# ---------------------------------------------------------------------------

_REDACT_RULES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?i)(authorization\s*[:=]\s*)\S+(\s+\S+)?"), r"\1***"),
    (re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]+"), "Bearer ***"),
    (re.compile(
        r"(?i)\b(token|access_token|password|passwd|secret|api_key|apikey)\s*[=:]\s*[^\s&,;\"']+"
    ), r"\1=***"),
    # design 原文是 `(\w+://)`：在几百 KB 的长 \w 串上（raw 产物）会 O(n²) 回溯卡死，
    # scheme 长度限到 16 个字符、并要求前面不是 \w，语义不变。
    (re.compile(r"(?<!\w)(\w{1,16}://)[^/\s:@]+:[^/\s@]+@"), r"\1***:***@"),
)


def redact(text: Any) -> Any:
    """脱敏片段/摘要/原因/产物/日志行。非字符串原样返回。"""
    if not isinstance(text, str) or not text:
        return text
    s = text
    key = os.environ.get("AUTOGLM_API_KEY", "")
    if len(key) >= 6:
        s = s.replace(key, "***")
    for rx, rep in _REDACT_RULES:
        s = rx.sub(rep, s)
    return s


def _valid_package(name: str | None) -> str | None:
    if name and _PACKAGE_NAME_RE.match(name):
        return name
    return None


def _process_to_package(process: str | None) -> str | None:
    if not process:
        return None
    return _valid_package(process.split(":", 1)[0])


def matched_test_package(event: dict[str, Any], test_packages: dict[str, list[str]]) -> str | None:
    """返回事件命中的被测包名；未命中返回 None（app 类事件的唯一匹配入口）。

    - 包带 launch / agent_launch 来源：``process == pkg``、``process`` 以 ``pkg:`` 开头，
      或无 process 时 ``package == pkg``；
    - 包只有 foreground / crash_dialog 来源：仅 ``process == pkg``（仅主进程约束）。
    """
    process = event.get("process") or None
    package = event.get("package") or None
    for pkg, sources in (test_packages or {}).items():
        if pkg == SYSTEM_PACKAGE:
            continue
        strong = any(s in STRONG_SOURCES for s in sources or ())
        if process:
            if process == pkg:
                return pkg
            if strong and process.startswith(pkg + ":"):
                return pkg
        elif strong and package == pkg:
            return pkg
    return None


def match_test_package(event: dict[str, Any], test_packages: dict[str, list[str]]) -> bool:
    return matched_test_package(event, test_packages) is not None


def parse_focus(line: str | None) -> tuple[str | None, str | None]:
    """解析 ``mCurrentFocus`` 行 → (包名, 来源)；不登记时返回 (None, None)。

    来源：``crash_dialog``（Application Error / Not Responding 对话框）、``foreground``
    （普通焦点；通知栏/状态栏/导航栏等无包名系统窗口映射为 SystemUI）。排除名单内的包不登记。
    """
    text = (line or "").strip()
    if not text:
        return None, None
    pkg: str | None = None
    source: str | None = None
    m = _CRASH_DIALOG_RE.search(text)
    if m:
        pkg, source = m.group(1).rstrip("."), "crash_dialog"
    else:
        m = _FOCUS_PACKAGE_RE.search(text)
        if m:
            pkg, source = m.group(1), "foreground"
        else:
            low = text.lower()
            if "mcurrentfocus=window{" in low and any(h in low for h in _SYSTEMUI_WINDOW_HINTS):
                pkg, source = SYSTEMUI_PACKAGE, "foreground"
    if not pkg or not _PACKAGE_NAME_RE.match(pkg) or pkg in FOREGROUND_EXCLUDE:
        return None, None
    return pkg, source

# ---------------------------------------------------------------------------
# logcat crash buffer 解析
# ---------------------------------------------------------------------------


def _new_event(etype: str, t: float, source: str, **kw: Any) -> dict[str, Any]:
    ev: dict[str, Any] = {
        "type": etype, "package": None, "process": None, "time": t,
        "time_src": "logcat", "tz_explicit": True, "summary": "", "subject": None,
        "abort": None, "source": [source], "foreground": None, "lines": [],
        "head": None, "head_epoch": None, "tag": None,
    }
    ev.update(kw)
    return ev


def _logcat_rows(text: str, tz: str, year: int | None) -> tuple[list[tuple], bool]:
    """返回 (rows, ok)。rows: (epoch, pid, tag, msg, raw_line)。"""
    lines = [ln.rstrip("\r") for ln in (text or "").splitlines()]
    content = [ln for ln in lines if ln.strip() and not ln.startswith("--------- beginning of")]
    if not content:
        return [], True
    rows: list[tuple] = []
    for ln in content:
        m = _LOGCAT_EPOCH_RE.match(ln)
        if m:
            rows.append((float(m.group(1)), int(m.group(2)), m.group(5).strip(), m.group(6), ln))
    if rows:
        return rows, True
    yr = year or datetime.now().year
    for ln in content:
        m = _LOGCAT_THREADTIME_RE.match(ln)
        if not m:
            continue
        ep = local_to_epoch(f"{yr}-{m.group(1)} {m.group(2)}", tz)
        if ep is None:
            continue
        rows.append((ep + float("0" + m.group(3)), int(m.group(4)), m.group(7).strip(),
                     m.group(8), ln))
    return rows, bool(rows)


def parse_logcat_crash(
    text: str | None, tz: str = "+0000", year: int | None = None
) -> tuple[list[dict[str, Any]], bool]:
    """解析 crash buffer → (events, ok)。主格式 ``-v epoch``，退到 threadtime（年份/时区取起点）。"""
    rows, ok = _logcat_rows(text or "", tz, year)
    events: list[dict[str, Any]] = []
    java: dict[int, dict[str, Any]] = {}
    native: dict[int, dict[str, Any]] = {}
    for ts, pid, tag, msg, raw in rows:
        if tag == "AndroidRuntime":
            if msg.lstrip("* ").startswith("FATAL EXCEPTION"):
                ev = _new_event("crash", ts, "logcat:crash", lines=[raw],
                                _system="IN SYSTEM PROCESS" in msg, _await=True)
                java[pid] = ev
                events.append(ev)
                continue
            ev = java.get(pid)
            if ev is None:
                continue
            if len(ev["lines"]) < EVENT_LINES:
                ev["lines"].append(raw)
            pm = _JAVA_PROCESS_RE.search(msg)
            if pm and ev["process"] is None:
                ev["process"] = pm.group(1)
                continue
            body = msg.strip()
            if body and ev.get("_await") and not ev["summary"] and (
                ev["process"] or ev.get("_system") or _EXC_LINE_RE.match(body)
            ):
                ev["summary"] = body[:EVENT_SUMMARY_MAX]
                ev["_await"] = False
            continue
        if tag in _NATIVE_TAGS:
            if "*** *** ***" in msg:
                ev = _new_event("native_crash", ts, "logcat:crash", lines=[raw])
                native[pid] = ev
                events.append(ev)
                continue
            ev = native.get(pid)
            if ev is None:
                continue
            if len(ev["lines"]) < EVENT_LINES:
                ev["lines"].append(raw)
            nm = _NATIVE_PROCESS_RE.search(msg)
            if nm and ev["process"] is None:
                ev["process"] = nm.group(1)
            if not ev["summary"] and _SIGNAL_RE.search(msg):
                ev["summary"] = msg.strip()[:EVENT_SUMMARY_MAX]
            am = _ABORT_RE.search(msg)
            if am and ev["abort"] is None:
                ev["abort"] = am.group(1).strip().strip("'")[:EVENT_SUMMARY_MAX]
    for ev in events:
        system = ev.pop("_system", False)
        ev.pop("_await", None)
        if system or ev["process"] == SYSTEM_PACKAGE:
            ev["type"] = "system_server"
            ev["process"] = ev["package"] = SYSTEM_PACKAGE
        else:
            ev["package"] = _process_to_package(ev["process"])
    return events, ok

# ---------------------------------------------------------------------------
# dropbox 列表 / 逐条打印解析
# ---------------------------------------------------------------------------


def _preview_process(preview: str) -> tuple[str | None, str | None]:
    m = _PREVIEW_PROCESS_RE.search(preview or "")
    if not m:
        return None, None
    process = m.group(1)
    package = _process_to_package(process)
    if package is None:
        return None, None
    return process, package


def parse_dropbox_listing(
    text: str | None, tz: str, lo: int | None = None, hi: int | None = None
) -> tuple[list[dict[str, Any]], str]:
    """解析 ``dumpsys dropbox <date>`` → (窗内白名单条目, 失败原因)。

    头行时间按 tz（终点 ``%z``）换算；头行早于 lo（头行 ≥ 事件时间）或晚于 hi 的条目丢弃。
    失败原因：``dropbox_permission`` / ``dropbox_unparsable``；成功为空串。
    """
    body = text or ""
    if "Permission Denial" in body:
        return [], "dropbox_permission"
    lines = body.splitlines()
    entries: list[dict[str, Any]] = []
    any_head = False
    for i, line in enumerate(lines):
        m = _DROPBOX_HEAD_RE.match(line.strip())
        if not m:
            continue
        any_head = True
        head, tag = m.group(1), m.group(2)
        if tag not in TAG_TYPES:
            continue
        epoch = local_to_epoch(head, tz)
        if epoch is None or (lo is not None and epoch < lo) or (hi is not None and epoch > hi):
            continue
        preview = ""
        if i + 1 < len(lines) and not _DROPBOX_HEAD_RE.match(lines[i + 1].strip()):
            preview = lines[i + 1].strip()
        process, package = _preview_process(preview)
        if TAG_TYPES[tag] in SYSTEM_TYPES:
            process = package = SYSTEM_PACKAGE
        entries.append({
            "head": head, "tag": tag, "epoch": epoch, "preview": preview,
            "process": process, "package": package,
            "lost": "(contents lost)" in line or "(no file)" in line,
            "head_line": line.strip(),
        })
    if not any_head and body.strip() and "Drop box contents" not in body:
        return [], "dropbox_unparsable"
    return entries, ""


def entry_to_event(entry: dict[str, Any]) -> dict[str, Any]:
    """列表条目 → 最小事件（无正文；时间只能取头行）。"""
    lines = [entry.get("head_line") or f"{entry['head']} {entry['tag']}"]
    if entry.get("preview"):
        lines.append(entry["preview"])
    return _new_event(
        TAG_TYPES[entry["tag"]], float(entry["epoch"]), f"dropbox:{entry['tag']}",
        package=entry.get("package"), process=entry.get("process"),
        time_src="head", tz_explicit=False, head=entry["head"], head_epoch=entry["epoch"],
        tag=entry["tag"], summary=(entry.get("preview") or "")[:EVENT_SUMMARY_MAX], lines=lines,
    )


def valid_print_args(head: str, tag: str) -> bool:
    """逐条 ``--print`` 的拼接参数校验：时间串正则 + tag 白名单（NFR-7）。"""
    return bool(_TS_ARG_RE.match(head or "")) and tag in TAG_TYPES


def select_print_entries(
    entries: list[dict[str, Any]], test_packages: dict[str, list[str]],
    max_n: int = MAX_PRINT_ENTRIES,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """选出要逐条打印的条目 → (selected≤max_n, capped, rejected)。

    优先级：① system_server_* tag；② 预览进程名命中被测包（按来源规则）；③ 头行时间倒序。
    ``(contents lost)`` 条目不打印（只有头信息），归入 capped 之外的最小事件由调用方处理。
    """
    valid: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    for e in entries:
        if e.get("lost"):
            continue
        if not valid_print_args(e.get("head", ""), e.get("tag", "")):
            rejected.append(e)
            continue
        valid.append(e)

    def prio(e: dict[str, Any]) -> tuple[int, float]:
        if e["tag"].startswith("system_server_"):
            rank = 0
        elif match_test_package({"process": e.get("process"), "package": e.get("package")},
                                test_packages):
            rank = 1
        else:
            rank = 2
        return rank, -float(e.get("epoch") or 0)

    valid.sort(key=prio)
    return valid[:max_n], valid[max_n:], rejected

def _body_time(etype: str, body: str, tz: str) -> tuple[int | None, bool]:
    """正文时间 → (epoch, 是否带偏移)。ANR 取 traces 头 / CPU usage；native 取 Timestamp。"""
    m = None
    if etype == "anr" or (etype == "system_server" and "----- pid" in body):
        m = _ANR_TRACE_TIME_RE.search(body)
        if m is None:
            c = _CPU_USAGE_TIME_RE.search(body)
            if c:
                return local_to_epoch(c.group(1), tz), False
    elif etype == "native_crash" or "Timestamp:" in body:
        m = _NATIVE_TS_RE.search(body)
    if m is None:
        return None, False
    offset = m.group(3)
    return local_to_epoch(m.group(1), offset or tz), bool(offset)


def parse_dropbox_entries(
    text: str | None, tag: str, head: str | None = None, tz: str = "+0000"
) -> list[dict[str, Any]]:
    """解析 ``dumpsys dropbox --print`` 输出 → 头行时间 + tag 对号的条目列表（同秒同 tag 逐块保留）。"""
    blocks: list[list[str]] = [[]]
    for line in (text or "").splitlines():
        if _BLOCK_SEP_RE.match(line.strip()):
            blocks.append([])
        else:
            blocks[-1].append(line.rstrip("\r"))
    etype = TAG_TYPES.get(tag, "crash")
    out: list[dict[str, Any]] = []
    for block in blocks:
        idx = next((i for i, ln in enumerate(block) if ln.strip()), None)
        if idx is None:
            continue
        hm = _DROPBOX_HEAD_RE.match(block[idx].strip())
        if not hm or hm.group(2) != tag or (head is not None and hm.group(1) != head):
            continue
        head_line = block[idx].strip()
        kv: dict[str, str] = {}
        i = idx + 1
        while i < len(block) and block[i].strip():
            km = _KV_RE.match(block[i].strip())
            if km and km.group(1) not in kv:
                kv[km.group(1)] = km.group(2).strip()
            i += 1
        body_lines = block[i:]
        body = "\n".join(body_lines)
        summary = ""
        abort = None
        for ln in body_lines:
            s = ln.strip()
            if not summary and (_EXC_LINE_RE.match(s) or _SIGNAL_RE.search(s)):
                summary = s
            am = _ABORT_RE.search(s)
            if am and abort is None:
                abort = am.group(1).strip().strip("'")
        subject = kv.get("Subject") or None
        if etype in ("anr", "watchdog") or (etype == "system_server" and tag.endswith("_anr")):
            summary = (subject or summary or "").splitlines()[0] if (subject or summary) else ""
        if not summary:
            summary = subject or next((ln.strip() for ln in body_lines if ln.strip()), "")
        pm = _PREVIEW_PROCESS_RE.match("Process: " + kv["Process"]) if "Process" in kv else None
        body_epoch, explicit = _body_time(etype, body, tz)
        fg = kv.get("Foreground", "").lower()
        out.append({
            "head": hm.group(1), "tag": tag, "head_line": head_line,
            "lost": "(contents lost)" in head_line or "(no file)" in head_line,
            "process": pm.group(1) if pm else None,
            "package_field": (kv.get("Package") or "").split(" ")[0] or None,
            "foreground": True if fg == "yes" else (False if fg == "no" else None),
            "subject": subject, "summary": summary[:EVENT_SUMMARY_MAX],
            "abort": abort[:EVENT_SUMMARY_MAX] if abort else None,
            "body_epoch": body_epoch, "body_tz_explicit": explicit,
            "lines": [head_line] + [ln for ln in block[idx + 1:]][: EVENT_LINES - 1],
            "text": "\n".join(block[idx:]),
        })
    return out


def printed_to_event(parsed: dict[str, Any], entry: dict[str, Any] | None, tz: str) -> dict[str, Any]:
    """``--print`` 解析结果 → 事件（Package > Process 去 `:` 后缀；system_server_* 一律 system_server）。"""
    tag = parsed["tag"]
    etype = TAG_TYPES[tag]
    head_epoch = entry["epoch"] if entry else local_to_epoch(parsed["head"], tz)
    process = parsed.get("process")
    if etype in SYSTEM_TYPES:
        process = package = SYSTEM_PACKAGE
    else:
        package = _valid_package(parsed.get("package_field")) or _process_to_package(process)
    ev = _new_event(
        etype, float(head_epoch or 0), f"dropbox:{tag}", package=package, process=process,
        time_src="head", tz_explicit=False, head=parsed["head"], head_epoch=head_epoch, tag=tag,
        summary=parsed.get("summary") or "", subject=parsed.get("subject"),
        abort=parsed.get("abort"), foreground=parsed.get("foreground"),
        lines=list(parsed.get("lines") or []),
    )
    ev["_body_epoch"] = parsed.get("body_epoch")
    ev["_body_explicit"] = parsed.get("body_tz_explicit", False)
    return ev

# ---------------------------------------------------------------------------
# 事件时间 / 去重 / 判定
# ---------------------------------------------------------------------------


def family(ev: dict[str, Any]) -> str:
    return _FAMILY.get(ev.get("type", ""), ev.get("type", ""))


def _merge_sources(dst: dict[str, Any], src: dict[str, Any]) -> None:
    for s in src.get("source") or []:
        if s not in dst["source"]:
            dst["source"].append(s)


def resolve_dropbox_time(
    dropbox_events: list[dict[str, Any]], logcat_events: list[dict[str, Any]], grace: int
) -> None:
    """按 logcat 佐证 > 正文 > 头行 确定每条 dropbox 事件的 time / time_src（原地修改）。

    佐证比对**未经窗口过滤**的全部 logcat 事件：佐证事件早于起点时，dropbox 事件随之被窗口滤掉。
    被采用的 logcat 事件标 ``_merged``，不再单独成事件。
    """
    for ev in dropbox_events:
        head = ev.get("head_epoch")
        best = None
        if head is not None:
            for le in logcat_events:
                if le.get("_merged") or family(le) != family(ev):
                    continue
                if le.get("package") != ev.get("package"):
                    continue
                if head - grace <= le["time"] <= head + CORROBORATE_AFTER_SEC:
                    if best is None or abs(le["time"] - head) < abs(best["time"] - head):
                        best = le
        body_epoch = ev.pop("_body_epoch", None)
        body_explicit = ev.pop("_body_explicit", False)
        if best is not None:
            best["_merged"] = True
            ev["time"], ev["time_src"], ev["tz_explicit"] = best["time"], "logcat", True
            _merge_sources(ev, best)
            if not ev.get("summary"):
                ev["summary"] = best.get("summary", "")
            if not ev.get("abort"):
                ev["abort"] = best.get("abort")
        elif body_epoch is not None:
            ev["time"], ev["time_src"], ev["tz_explicit"] = float(body_epoch), "body", body_explicit


def in_window(ev: dict[str, Any], lo: int, hi: int) -> bool:
    return lo <= int(ev.get("time") or 0) <= hi


def _is_dropbox(ev: dict[str, Any]) -> bool:
    return any(str(s).startswith("dropbox:") for s in ev.get("source") or [])


def same_event(a: dict[str, Any], b: dict[str, Any]) -> bool:
    """同包 + 同类型族 + 时间差 ≤5s（或同一 dropbox 头行 + tag）。"""
    if a.get("head") and a.get("head") == b.get("head") and a.get("tag") == b.get("tag"):
        return True
    if family(a) != family(b) or (a.get("package") or a.get("process")) != (
        b.get("package") or b.get("process")
    ):
        return False
    ta = a.get("head_epoch") if a.get("head_epoch") is not None else a.get("time")
    tb = b.get("head_epoch") if b.get("head_epoch") is not None else b.get("time")
    return abs(float(ta or 0) - float(tb or 0)) <= DEDUP_SEC or abs(
        float(a.get("time") or 0) - float(b.get("time") or 0)
    ) <= DEDUP_SEC


def dedup_events(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """同包同族 ≤5s 合并：source 取并集，字段以 dropbox 为准（更全）。"""
    merged: list[dict[str, Any]] = []
    for ev in sorted(events, key=lambda e: float(e.get("time") or 0)):
        hit = next((m for m in merged if same_event(m, ev)), None)
        if hit is None:
            merged.append(ev)
            continue
        if _is_dropbox(ev) and not _is_dropbox(hit):
            sources = list(hit["source"])
            idx = merged.index(hit)
            merged[idx] = ev
            _merge_sources(ev, {"source": sources})
        else:
            _merge_sources(hit, ev)
    return merged


def judge_event(
    ev: dict[str, Any], test_packages: dict[str, list[str]], *, start: int, grace: int,
    clock_skew: bool, tz_changed: bool,
) -> None:
    """写入 is_test_package / decisive / nd（原地修改）。"""
    if ev.get("type") in SYSTEM_TYPES:
        ev["matched"] = SYSTEM_PACKAGE
    else:
        ev["matched"] = matched_test_package(ev, test_packages)
    ev["is_test_package"] = ev["matched"] is not None
    nd = None
    if clock_skew:
        nd = "clock_skew"
    elif ev["is_test_package"]:
        if (ev.get("type") in ("anr", "native_crash") and ev.get("time_src") == "head"
                and float(ev.get("time") or 0) < start + grace):
            nd = "start_grace"
        elif tz_changed and ev.get("time_src") in ("head", "body") and not ev.get("tz_explicit"):
            nd = "tz_changed"
    ev["nd"] = nd
    ev["decisive"] = bool(ev["is_test_package"] and nd is None)

# ---------------------------------------------------------------------------
# 原因文案
# ---------------------------------------------------------------------------


def event_kind(ev: dict[str, Any]) -> str:
    etype = ev.get("type") or "crash"
    if etype == "anr":
        return "ANR"
    if etype == "watchdog":
        return "WATCHDOG"
    summary = (ev.get("summary") or "").strip()
    if etype in ("crash", "system_server"):
        m = _EXC_CLASS_RE.match(summary)
        if m:
            return m.group(0)
    sig = _SIGNAL_RE.search(summary)
    if sig:
        return sig.group(0)
    if etype == "native_crash":
        return "Abort"
    if etype == "system_server" and (ev.get("tag") or "").endswith("_anr"):
        return "ANR"
    return etype


def event_message(ev: dict[str, Any]) -> str:
    etype = ev.get("type")
    if etype in ("anr", "watchdog") or (etype == "system_server" and ev.get("subject")):
        subj = (ev.get("subject") or ev.get("summary") or "").strip()
        return subj.splitlines()[0] if subj else ""
    if ev.get("abort"):
        return str(ev["abort"]).strip()
    summary = (ev.get("summary") or "").strip()
    m = _EXC_CLASS_RE.match(summary)
    if m:
        return summary[m.end():].lstrip(":").strip()
    return ""


def head_segment(ev: dict[str, Any]) -> str:
    pkg = ev.get("package") or ev.get("process") or "unknown"
    return f"{CRASH_DETECTED_PREFIX} {ev.get('type')} {pkg}: {event_kind(ev)}"


def build_explanation(
    events: list[dict[str, Any]], limit: int = 120,
    test_packages: dict[str, list[str]] | None = None,
) -> str:
    """分段拼接原因文案：头段永不截断；超长时从后往前整段丢弃，最后才截消息。"""
    dec = [e for e in events if e.get("decisive")] or list(events)
    if not dec:
        return ""
    first = dec[0]
    head = head_segment(first)
    msg = redact(event_message(first)) or ""
    opts: list[str] = []
    t_iso = first.get("time_iso") or ""
    if len(t_iso) >= 19:
        opts.append(f" @{t_iso[11:19]}")
    if first.get("source"):
        opts.append(f" | 来源 {first['source'][0]}")
    matched = first.get("matched")
    srcs = (test_packages or {}).get(matched) if matched else None
    if srcs:
        opts.append(f" | 依据 {'/'.join(srcs)}")
    if len(dec) > 1:
        opts.append(f" ; {head_segment(dec[1])}")

    def render(m: str, parts: list[str]) -> str:
        return head + (f": {m}" if m else "") + "".join(parts)

    text = render(msg, opts)
    while len(text) > limit and opts:
        opts.pop()
        text = render(msg, opts)
    if len(text) > limit and msg:
        avail = limit - len(head) - 3   # ": " + "…"
        text = render(msg[:avail] + "…", []) if avail >= 0 else head
    return text

# ---------------------------------------------------------------------------
# 报告摘要（report.json 用例条目的 crash_evidence 投影，≤768B、不含 snippets）
# ---------------------------------------------------------------------------


def compact_bytes(obj: Any) -> int:
    """紧凑 UTF-8 JSON 字节数（与 agent_hooks.compact_json_bytes 同口径）。"""
    return len(json.dumps(obj, ensure_ascii=False, separators=(",", ":"), default=str).encode("utf-8"))


def _clip(text: Any, n: int) -> str:
    s = str(text or "")
    return s if len(s) <= n else s[: max(0, n - 1)] + "…"


def _project_event(ev: dict[str, Any], n: int) -> dict[str, Any]:
    return {
        "type": ev.get("type"), "package": ev.get("package"), "process": ev.get("process"),
        "time": ev.get("time_iso"), "summary": _clip(redact(ev.get("summary") or ""), n),
        "source": list(ev.get("source") or []), "foreground": ev.get("foreground"),
        "is_test_package": bool(ev.get("is_test_package")), "decisive": bool(ev.get("decisive")),
    }


def report_summary(evidence: dict[str, Any] | None) -> dict[str, Any] | None:
    """完整证据 → 报告摘要。超过 768B 时按 design §4.7 顺序裁剪，并兜底保证封顶。"""
    if not evidence:
        return None
    events = list(evidence.get("events") or [])
    dec = [e for e in events if e.get("decisive")]
    others = sorted((e for e in events if not e.get("decisive")),
                    key=lambda e: float(e.get("time") or 0))
    window = evidence.get("window") or {}
    tps = dict(evidence.get("test_packages") or {})
    state = {"events": (dec + others)[:SUMMARY_EVENTS], "n": SUMMARY_TEXT, "tps": tps,
             "notes": list(evidence.get("notes") or []), "truncated": bool(evidence.get("truncated"))}

    def build() -> dict[str, Any]:
        return {
            "status": evidence.get("status", "ok"), "reason": evidence.get("reason", ""),
            "window": {"start": window.get("start"), "end": window.get("end"),
                       "clock_skew": bool(window.get("clock_skew"))},
            "test_packages": state["tps"],
            "event_count": len(events), "decisive": bool(evidence.get("decisive")),
            "overridden": bool(evidence.get("overridden")),
            "original_status": evidence.get("original_status"),
            "retry_blocked": bool(evidence.get("retry_blocked")),
            "events": [_project_event(e, state["n"]) for e in state["events"]],
            "artifact": evidence.get("artifact"), "truncated": state["truncated"],
            "notes": state["notes"],
        }

    def trim_steps():
        yield lambda: state.update(events=(dec + others[:1])[:SUMMARY_EVENTS])
        yield lambda: state.update(n=40)
        yield lambda: state.update(tps=dict(list(tps.items())[:3]))
        yield lambda: state.update(events=state["events"][:1])
        # 兜底（极长包名/路径/备注时仍保证封顶）
        yield lambda: state.update(notes=state["notes"][:3])
        yield lambda: state.update(tps={})
        yield lambda: state.update(n=0)
        yield lambda: state.update(notes=[])
        yield lambda: state.update(events=[])

    out = build()
    if compact_bytes(out) <= SUMMARY_MAX_BYTES:
        return out
    for step in trim_steps():
        step()
        state["truncated"] = True
        out = build()
        if compact_bytes(out) <= SUMMARY_MAX_BYTES:
            break
    return out

# ---------------------------------------------------------------------------
# 产物落盘
# ---------------------------------------------------------------------------


def evidence_dir(output_dir: str | os.PathLike, module: str, output_case_id: str) -> Path:
    """``{output_dir}/screenshots/{sanitize(module)}/{sanitize(case)}/evidence``（与截图 execution/ 同级）。"""
    from autoglm_test.screenshot import _sanitize_label

    parts = [_sanitize_label(module)] if module else []
    parts.append(_sanitize_label(output_case_id or "case"))
    return Path(output_dir).joinpath("screenshots", *parts, "evidence")


def _artifact_doc(evidence: dict[str, Any], max_lines: int | None) -> dict[str, Any]:
    doc = {k: v for k, v in evidence.items() if k not in ("_raw", "snippets")}
    evs = []
    for ev in evidence.get("events") or []:
        e = {k: v for k, v in ev.items() if not k.startswith("_")}
        lines = [redact(x) for x in (ev.get("lines") or [])]
        e["lines"] = lines if max_lines is None else lines[:max_lines]
        for key in ("summary", "subject", "abort"):
            e[key] = redact(e.get(key))
        evs.append(e)
    doc["events"] = evs
    return doc


def write_artifacts(
    evidence: dict[str, Any], out_dir: str | os.PathLike, output_dir: str | os.PathLike
) -> str | None:
    """写 crash_evidence.json（≤128KB）+ crash_raw.txt（≤384KB）；干净用例不写。

    返回相对 output_dir 的正斜杠路径（同时写回 ``evidence["artifact"]``）；写入失败返回 None，
    ``notes += artifact_write_failed``。永不抛异常。
    """
    raw = evidence.pop("_raw", "") or ""
    if not evidence.get("events") and evidence.get("status") not in ("partial", "failed"):
        return None
    try:
        d = Path(out_dir)
        d.mkdir(parents=True, exist_ok=True)
        raw_b = redact(raw).encode("utf-8")
        if len(raw_b) > ARTIFACT_RAW_MAX:
            raw_b = raw_b[:ARTIFACT_RAW_MAX]
            evidence["truncated"] = True
        (d / "crash_raw.txt").write_bytes(raw_b.decode("utf-8", "ignore").encode("utf-8"))
        json_path = d / "crash_evidence.json"
        rel = os.path.relpath(json_path, output_dir).replace("\\", "/")
        evidence["artifact"] = rel
        for max_lines in (None, 100, 40, 10, 0):
            data = json.dumps(_artifact_doc(evidence, max_lines), ensure_ascii=False, indent=1,
                              default=str).encode("utf-8")
            if len(data) <= ARTIFACT_JSON_MAX:
                break
            evidence["truncated"] = True
        json_path.write_bytes(data[:ARTIFACT_JSON_MAX])
        return rel
    except (OSError, ValueError) as exc:
        evidence["artifact"] = None
        notes = evidence.setdefault("notes", [])
        if "artifact_write_failed" not in notes:
            notes.append("artifact_write_failed")
        logger.warning("[%s] Crash 证据产物写入失败: %s", evidence.get("case_id", ""),
                       type(exc).__name__)
        return None

# ---------------------------------------------------------------------------
# 采集
# ---------------------------------------------------------------------------

AdbCapture = Callable[[list[str], int, str], Any]


def _cmd_timeout(remaining: float) -> int:
    return max(1, min(CMD_TIMEOUT_CAP, int(remaining)))


def begin(adb_capture: AdbCapture, ctx: CrashEvidenceContext,
          clock: Callable[[], float] | None = None) -> CrashEvidenceContext:
    """读起点时钟（计入共享预算）。失败 → ``status=failed, reason=clock_unavailable``，永不抛。"""
    clock = clock or _monotonic
    t0 = clock()
    parsed = None
    err = ""
    try:
        out = adb_capture(list(DATE_ARGV), _cmd_timeout(ctx.budget_left()), "@crash_evidence:date_start")
        parsed = parse_date_line(getattr(out, "stdout", ""))
        if parsed is None:
            err = "unparsable"
    except Exception as exc:  # noqa: BLE001 - 采集是旁路，任何异常都不外泄
        err = type(exc).__name__
    now = clock()
    ctx.budget_used += max(0.0, now - t0)
    if parsed is None:
        ctx.status, ctx.reason = "failed", "clock_unavailable"
        logger.warning("[%s] Crash 证据：起点时钟读取失败（%s），本用例不采集", ctx.case_id, err)
    else:
        ctx.start = ClockPoint(*parsed, mono=now)
    return ctx


def _new_evidence(ctx: CrashEvidenceContext, final: bool) -> dict[str, Any]:
    tz = ctx.start.tz if ctx.start else "+0000"
    return {
        "case_id": ctx.case_id, "final": final, "status": "ok", "reason": "",
        "window": {"start": epoch_iso(ctx.start.epoch, tz) if ctx.start else None,
                   "end": None, "clock_skew": False},
        "tz_changed": False, "sources": {}, "errors": [],
        "test_packages": ctx.packages_snapshot(), "events": [], "event_count": 0,
        "decisive": False, "overridden": False, "original_status": None,
        "retry_blocked": bool(ctx.retry_blocked), "notes": [], "artifact": None,
        "truncated": False, "snippets": [], "duration": 0.0, "_raw": "",
    }


def _add_note(ev: dict[str, Any], note: str) -> None:
    if note and note not in ev["notes"]:
        ev["notes"].append(note)


def collect(
    adb_capture: AdbCapture, ctx: CrashEvidenceContext, *,
    clock: Callable[[], float] | None = None, final: bool = True,
) -> dict[str, Any]:
    """对 [start, now] 采集一次 → 证据 dict。永不抛异常。

    final=False（重试前预采集）：预算 ≤min(8, 剩余)，只做 date + logcat + dropbox 列表，不 --print。
    final=True：使用余下预算，逐条 --print；并与 ``ctx.pre_events`` 合并（§4.6）。
    """
    clock = clock or _monotonic
    t0 = clock()
    ev = _new_evidence(ctx, final)
    try:
        limit = ctx.budget_left() if final else min(PRE_BUDGET_CAP, ctx.budget_left())
        _collect_into(ev, adb_capture, ctx, clock, t0, limit, final)
    except Exception as exc:  # noqa: BLE001
        ev.update(status="failed", reason="internal_error", events=[], decisive=False)
        logger.warning("[%s] Crash 证据采集内部异常（不影响结论）: %s", ctx.case_id,
                       type(exc).__name__)
    finally:
        spent = max(0.0, clock() - t0)
        ctx.budget_used += spent
        ev["duration"] = round(spent, 3)
    return ev

def _use_pre_events(ev: dict[str, Any], ctx: CrashEvidenceContext, reason: str, final: bool) -> None:
    """终点不可用：有预采集判定性事件时降为 partial/final_collection_failed 并按其改判，否则 failed。"""
    if final and ctx.pre_events:
        ev["events"] = [dict(p, source=list(p.get("source") or [])) for p in ctx.pre_events]
        ev.update(status="partial", reason="final_collection_failed",
                  decisive=any(p.get("decisive") for p in ev["events"]))
        _add_note(ev, "final_collection_failed")
    else:
        ev.update(status="failed", reason=reason, events=[], decisive=False)


def _collect_into(
    ev: dict[str, Any], adb_capture: AdbCapture, ctx: CrashEvidenceContext,
    clock: Callable[[], float], t0: float, limit: float, final: bool,
) -> None:
    sources: dict[str, str] = ev["sources"]
    reasons: list[str] = []

    def run(args: list[str], src: str) -> Any:
        rem = limit - (clock() - t0)
        if rem <= 0:
            sources[src] = "skipped_budget"
            reasons.append("skipped_budget")
            return None
        try:
            return adb_capture(list(args), _cmd_timeout(rem), f"@crash_evidence:{src}")
        except Exception as exc:  # noqa: BLE001 - 掉线/超时/RuntimeError 一律只记来源失败
            sources[src] = "failed"
            reasons.append(f"{src}_failed")
            ev["errors"].append(f"{src}: {type(exc).__name__}")
            return None

    for note in list(ctx.flags) + list(ctx.notes):
        _add_note(ev, note)
    start = ctx.start
    if start is None or ctx.status == "failed":
        _use_pre_events(ev, ctx, "clock_unavailable", final)
        return

    out = run(DATE_ARGV, "date_end")
    parsed = parse_date_line(getattr(out, "stdout", "")) if out is not None else None
    if parsed is None:
        sources.setdefault("date_end", "failed")
        logger.warning("[%s] Crash 证据：终点时钟读取失败，跳过采集", ctx.case_id)
        _use_pre_events(ev, ctx, "clock_unavailable", final)
        return
    sources["date_end"] = "ok"
    end = ClockPoint(*parsed, mono=clock())
    tz = end.tz
    clock_skew = end.epoch < start.epoch or abs(
        (end.epoch - start.epoch) - (end.mono - start.mono)
    ) > CLOCK_SKEW_SEC
    lo, hi = min(start.epoch, end.epoch), max(start.epoch, end.epoch)
    tz_changed = start.tz != end.tz
    ev["window"] = {"start": epoch_iso(start.epoch, tz), "end": epoch_iso(end.epoch, tz),
                    "clock_skew": clock_skew}
    ev["tz_changed"] = tz_changed
    if clock_skew:
        _add_note(ev, "clock_skew")
    if tz_changed:
        _add_note(ev, "tz_changed")

    # ---- logcat crash buffer ----
    logcat_events: list[dict[str, Any]] = []
    out = run(["shell", LOGCAT_SHELL], "logcat")
    if out is not None:
        stdout, stderr = out.stdout or "", out.stderr or ""
        if "Unknown buffer" in stdout or "Unknown buffer" in stderr:
            sources["logcat"] = "failed"
            reasons.append("logcat_failed")
        else:
            logcat_events, ok = parse_logcat_crash(stdout, start.tz, int(start.date[:4]))
            sources["logcat"] = "ok" if ok else "unparsable"
            if not ok:
                reasons.append("logcat_unparsable")

    # ---- dropbox 列表（终点时区下的 1~2 个日期）----
    entries: list[dict[str, Any]] = []
    list_ok = True
    for d in window_dates(lo, hi, tz):
        if not _DATE_ARG_RE.match(d):
            list_ok = False
            reasons.append("dropbox_arg_rejected")
            continue
        out = run(["shell", f"dumpsys dropbox {d}"], "dropbox_list")
        if out is None:
            list_ok = False
            continue
        got, why = parse_dropbox_listing(out.stdout, tz, lo, hi)
        if why:
            list_ok = False
            reasons.append(why)
            sources["dropbox_list"] = why.replace("dropbox_", "")
        for e in got:
            if not any(x["head"] == e["head"] and x["tag"] == e["tag"]
                       and x["preview"] == e["preview"] for x in entries):
                entries.append(e)
    sources.setdefault("dropbox_list", "ok" if list_ok else "failed")

    raw_parts: list[str] = []
    dropbox_events = _dropbox_events(ev, ctx, entries, tz, final, run, sources, reasons, raw_parts)
    _finish(ev, ctx, final, start, tz, lo, hi, clock_skew, tz_changed,
            logcat_events, dropbox_events, sources, reasons, raw_parts)

def _dropbox_events(ev, ctx, entries, tz, final, run, sources, reasons, raw_parts):
    """列表条目 → 事件：final 时逐条 --print（≤5 条），其余/预采集只用列表预览生成最小事件。"""
    if not final:
        return [entry_to_event(e) for e in entries]
    out_events: list[dict[str, Any]] = []
    selected, capped, rejected = select_print_entries(entries, ctx.packages_snapshot())
    groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for e in selected:
        groups.setdefault((e["head"], e["tag"]), []).append(e)
    for (head, tag), group in groups.items():
        cmd = f"dumpsys dropbox --print '{head}' {tag} | head -c {DROPBOX_PRINT_HEAD_BYTES}"
        out = run(["shell", cmd], "dropbox_print")
        blocks = parse_dropbox_entries(out.stdout, tag, head, tz) if out is not None else []
        for b in blocks:
            raw_parts.append(b.get("text") or "")
        for i, e in enumerate(group):
            if i < len(blocks):
                out_events.append(printed_to_event(blocks[i], e, tz))
                continue
            out_events.append(entry_to_event(e))
            if out is not None:
                _add_note(ev, "dropbox_entry_unparsable")
                reasons.append("dropbox_entry_unparsable")
        for extra in blocks[len(group):]:
            out_events.append(printed_to_event(extra, group[0], tz))
    if groups:
        sources.setdefault("dropbox_print", "ok")
    for e in capped:
        out_events.append(entry_to_event(e))
        _add_note(ev, "print_capped")
    for e in rejected:
        out_events.append(entry_to_event(e))
        _add_note(ev, "dropbox_arg_rejected")
        reasons.append("dropbox_arg_rejected")
    out_events.extend(entry_to_event(e) for e in entries if e.get("lost"))
    return out_events


def _finish(ev, ctx, final, start, tz, lo, hi, clock_skew, tz_changed,
            logcat_events, dropbox_events, sources, reasons, raw_parts):
    grace = int(ctx.start_grace)
    resolve_dropbox_time(dropbox_events, logcat_events, grace)
    candidates = dropbox_events + [le for le in logcat_events if not le.get("_merged")]
    events = dedup_events([e for e in candidates if in_window(e, lo, hi)])
    if final and ctx.pre_events:
        # 同一事件以最终采集为准（含被最终采集判出窗外的）；最终没看到的预采集事件保留
        keep = [dict(p, source=list(p.get("source") or [])) for p in ctx.pre_events
                if not any(same_event(p, c) for c in candidates)]
        events = dedup_events(events + keep)
    tps = ctx.packages_snapshot()
    for e in events:
        judge_event(e, tps, start=start.epoch, grace=grace,
                    clock_skew=clock_skew, tz_changed=tz_changed)
        e["time_iso"] = epoch_iso(e.get("time"), tz)
        e["summary"] = redact(e.get("summary") or "")
        e.pop("_merged", None)
        if e.get("nd"):
            _add_note(ev, e["nd"])
    events.sort(key=lambda e: (not e.get("decisive"), float(e.get("time") or 0)))
    ev["events"] = events
    ev["event_count"] = len(events)
    ev["test_packages"] = tps

    primary = (sources.get("logcat"), sources.get("dropbox_list"))
    if all(s != "ok" for s in primary):
        if final and ctx.pre_events:
            ev.update(status="partial", reason="final_collection_failed")
            _add_note(ev, "final_collection_failed")
        else:
            ev.update(status="failed", reason=reasons[0] if reasons else "all_sources_failed",
                      events=[], event_count=0)
    elif reasons:
        ev.update(status="partial", reason=reasons[0])
    ev["decisive"] = ev["status"] != "failed" and any(e.get("decisive") for e in ev["events"])
    if final and ctx.retry_blocked and not ev["decisive"]:
        _add_note(ev, "retry_blocked_non_decisive")
        logger.warning("[%s] 用例未重试：预采集命中的崩溃证据在最终采集中被判为非判定性，结论不改判",
                       ctx.case_id)
    if ev["status"] in ("partial", "failed"):
        logger.warning("[%s] Crash 证据采集 %s（%s）：%s", ctx.case_id, ev["status"],
                       ev["reason"], ", ".join(ev["errors"]) or ", ".join(
                           f"{k}={v}" for k, v in sources.items()))

    window_lines = [ln for le in logcat_events if in_window(le, lo, hi) for ln in le.get("lines") or []]
    ev["_raw"] = "\n".join(window_lines + raw_parts)
    ev["snippets"] = [
        {"title": f"{e.get('type')} {e.get('package') or e.get('process') or ''} "
                  f"@{(e.get('time_iso') or '')[11:19]}",
         "text": redact("\n".join((e.get("lines") or [])[:SNIPPET_LINES]))}
        for e in ev["events"]
    ]
