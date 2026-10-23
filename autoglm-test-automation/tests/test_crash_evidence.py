"""crash_evidence 纯逻辑测试（design §8 B1–B17）。

夹具 tests/fixtures/crash_evidence/*.txt 为**合成夹具**：2026-10-21 `adb devices` 无在线设备，
按 AOSP logcat（-v epoch / threadtime）、`dumpsys dropbox` 列表与 `--print` 输出格式手写；
真机采样后需替换/补充（design §4.3 "真机样本"）。不访问真机 / 模型 / NAS。
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from autoglm_test import crash_evidence as ce
from autoglm_test.cmd_assertion import CmdOutput
from autoglm_test.exceptions import DeviceConnectionError, StepTimeoutError

FX = Path(__file__).parent / "fixtures" / "crash_evidence"
START = 1792555200                      # 2026-10-21 12:00:00 +0800
START_LINE = "1792555200 2026-10-21 12:00:00 +0800"
END_LINE = "1792555290 2026-10-21 12:01:30 +0800"
SETTINGS = "com.android.settings"
PRINT_RE = re.compile(r"--print '([^']+)' (\S+)")


def fx(name: str) -> str:
    return (FX / name).read_text(encoding="utf-8")


class FakeClock:
    def __init__(self, t: float = 0.0):
        self.t = t

    def __call__(self) -> float:
        return self.t


class FakeCapture:
    """按命令前缀分派的 adb_capture 替身；延迟走假时钟，超过 timeout 时按超时抛 StepTimeoutError。"""

    def __init__(self, clock: FakeClock, *, end=END_LINE, logcat="", listing="",
                 prints=None, delays=None, exc=None):
        self.clock = clock
        self.end = end
        self.logcat = logcat
        self.listing = listing          # str 或 {date: text}
        self.prints = prints or {}      # {(head, tag): text}
        self.delays = delays or {}      # {kind: seconds} 或 {kind: [seconds...]}
        self.exc = exc or {}            # {kind: Exception}
        self.calls: list[tuple[list[str], int, str]] = []

    @staticmethod
    def kind(cmd: str) -> str:
        if cmd.startswith("date "):
            return "date"
        if cmd.startswith("logcat"):
            return "logcat"
        if "--print" in cmd:
            return "print"
        if cmd.startswith("dumpsys dropbox"):
            return "list"
        return "other"

    def cmds(self, kind: str) -> list[str]:
        return [a[-1] for a, _, _ in self.calls if self.kind(a[-1]) == kind]

    def __call__(self, args, timeout, action):
        assert "logcat -c" not in " ".join(args)
        self.calls.append((list(args), timeout, action))
        cmd = args[-1]
        k = self.kind(cmd)
        d = self.delays.get(k, 0.0)
        if isinstance(d, list):
            d = d.pop(0) if d else 0.0
        if d > timeout:
            self.clock.t += timeout
            raise StepTimeoutError(f"timeout {timeout}")
        self.clock.t += d
        if k in self.exc:
            raise self.exc[k]
        if k == "date":
            return CmdOutput(0, self.end, "")
        if k == "logcat":
            return CmdOutput(0, self.logcat, "")
        if k == "print":
            m = PRINT_RE.search(cmd)
            return CmdOutput(0, self.prints.get((m.group(1), m.group(2)), ""), "")
        if k == "list":
            date = cmd.split()[-1]
            text = self.listing.get(date, "") if isinstance(self.listing, dict) else self.listing
            return CmdOutput(0, text, "")
        return CmdOutput(0, "", "")


def make_ctx(clock: FakeClock, start_line: str = START_LINE, packages=None, **kw):
    ctx = ce.CrashEvidenceContext(case_id="SF-202610-000001-01", **kw)
    ctx.start = ce.ClockPoint(*ce.parse_date_line(start_line), mono=clock())
    for pkg, srcs in (packages or {}).items():
        for s in srcs:
            ctx.note_package(pkg, s)
    return ctx


def listing(*rows: tuple[str, str, str]) -> str:
    """rows: (head, tag, preview) → dumpsys dropbox 列表文本。"""
    out = ["Drop box contents: 9 entries", "Max entries: 1000", "", ]
    for head, tag, preview in rows:
        out += [f"{head} {tag} (text, 1000 bytes)", f"    {preview}"]
    return "\n".join(out) + "\n"


def run_collect(cap: FakeCapture, ctx, clock: FakeClock, final=True, advance=90.0):
    clock.t += advance
    return ce.collect(cap, ctx, clock=clock, final=final)

# ---------------------------------------------------------------------------
# B1 logcat 解析
# ---------------------------------------------------------------------------

class TestB1Logcat:
    def test_java_fatal_epoch(self):
        events, ok = ce.parse_logcat_crash(fx("logcat_java_epoch.txt"), "+0800", 2026)
        assert ok
        assert [e["process"] for e in events] == ["com.example.old", SETTINGS]
        ev = events[1]
        assert ev["type"] == "crash" and ev["package"] == SETTINGS
        assert ev["summary"].startswith("java.lang.NullPointerException: Attempt")
        assert ev["time"] == pytest.approx(1792555241.123)
        assert ev["source"] == ["logcat:crash"]

    def test_in_system_process(self):
        events, ok = ce.parse_logcat_crash(fx("logcat_system_process.txt"), "+0800", 2026)
        assert ok and len(events) == 1
        assert events[0]["type"] == "system_server"
        assert events[0]["package"] == "system_server"
        assert events[0]["summary"] == "java.lang.IllegalStateException: system boom"

    def test_native_signal(self):
        events, ok = ce.parse_logcat_crash(fx("logcat_native.txt"), "+0800", 2026)
        assert ok and len(events) == 1
        ev = events[0]
        assert ev["type"] == "native_crash" and ev["process"] == "com.transsion.camera"
        assert "signal 11 (SIGSEGV)" in ev["summary"]
        assert ev["abort"] == "bad pointer"
        assert ce.event_kind(ev) == "signal 11 (SIGSEGV)"

    def test_threadtime_fallback(self):
        events, ok = ce.parse_logcat_crash(fx("logcat_threadtime.txt"), "+0800", 2026)
        assert ok and len(events) == 1
        assert events[0]["time"] == pytest.approx(1792555241.123)
        assert events[0]["package"] == SETTINGS

    def test_garbage_not_ok_and_banner_ok(self):
        assert ce.parse_logcat_crash("hello world\n\x00\x01 garbage", "+0800", 2026) == ([], False)
        assert ce.parse_logcat_crash("--------- beginning of crash\n", "+0800", 2026) == ([], True)
        assert ce.parse_logcat_crash("", "+0800", 2026) == ([], True)


# ---------------------------------------------------------------------------
# B2 dropbox 列表
# ---------------------------------------------------------------------------

class TestB2Listing:
    def test_whitelist_and_window(self):
        entries, why = ce.parse_dropbox_listing(fx("dropbox_list.txt"), "+0800", START, START + 90)
        assert why == ""
        assert [(e["head"][11:], e["tag"]) for e in entries] == [
            ("12:00:41", "data_app_crash"), ("12:01:10", "data_app_crash")]
        assert entries[0]["process"] == SETTINGS and entries[0]["epoch"] == START + 41

    def test_timezone_conversion(self):
        # 同一份列表按 +0000 换算：12:00:41 变成窗后 8 小时，全部被滤掉
        entries, _ = ce.parse_dropbox_listing(fx("dropbox_list.txt"), "+0000", START, START + 90)
        assert entries == []

    def test_permission_and_unparsable(self):
        assert ce.parse_dropbox_listing("Permission Denial: can't dump", "+0800") == (
            [], "dropbox_permission")
        assert ce.parse_dropbox_listing("totally unexpected", "+0800") == ([], "dropbox_unparsable")
        assert ce.parse_dropbox_listing("Drop box contents: 0 entries\n", "+0800") == ([], "")

    def test_preview_process_stops_at_slash(self):
        entries, _ = ce.parse_dropbox_listing(fx("dropbox_list_preview_slash.txt"), "+0800")
        got = [(e["process"], e["package"]) for e in entries]
        assert got == [(SETTINGS, SETTINGS), ("com.x:remote", "com.x"), (None, None)]


# ---------------------------------------------------------------------------
# B3 dropbox 条目
# ---------------------------------------------------------------------------

class TestB3Entries:
    def test_crash_entry(self):
        [e] = ce.parse_dropbox_entries(fx("dropbox_print_crash.txt"), "data_app_crash",
                                       "2026-10-21 12:00:41", "+0800")
        assert e["process"] == SETTINGS and e["package_field"] == SETTINGS
        assert e["foreground"] is True
        assert e["summary"].startswith("java.lang.NullPointerException")

    def test_anr_subject_and_body_time(self):
        [e] = ce.parse_dropbox_entries(fx("dropbox_print_anr.txt"), "data_app_anr",
                                       "2026-10-21 12:00:41", "+0800")
        assert e["summary"].startswith("Input dispatching timed out")
        assert e["body_epoch"] == START + 35 and e["body_tz_explicit"] is True

    def test_watchdog_and_contents_lost(self):
        [w] = ce.parse_dropbox_entries(fx("dropbox_print_watchdog.txt"), "system_server_watchdog")
        assert w["summary"].startswith("Blocked in handler on foreground thread")
        ev = ce.printed_to_event(w, None, "+0800")
        assert ev["type"] == "watchdog" and ev["package"] == "system_server"
        [lost] = ce.parse_dropbox_entries(fx("dropbox_contents_lost.txt"), "data_app_crash")
        assert lost["lost"] is True and lost["process"] is None

    def test_same_second_two_blocks(self):
        one = fx("dropbox_print_crash.txt").split("========================================")[1]
        two = one.replace("Process: com.android.settings", "Process: com.android.settings:sub")
        other = one.replace("12:00:41", "12:00:42")
        sep = "========================================"
        text = sep.join(["head\n", one, two, other, "\n"])
        got = ce.parse_dropbox_entries(text, "data_app_crash", "2026-10-21 12:00:41", "+0800")
        assert [g["process"] for g in got] == [SETTINGS, SETTINGS + ":sub"]

# ---------------------------------------------------------------------------
# B4 去重 / B5 窗口
# ---------------------------------------------------------------------------

def _settings_crash_cap(clock, **kw):
    crash = fx("dropbox_print_crash.txt")
    other = crash.replace("12:00:41", "12:01:10").replace(SETTINGS, "com.other.app")
    return FakeCapture(
        clock, logcat=fx("logcat_java_epoch.txt"), listing=fx("dropbox_list.txt"),
        prints={("2026-10-21 12:00:41", "data_app_crash"): crash,
                ("2026-10-21 12:01:10", "data_app_crash"): other}, **kw)


class TestB4B5DedupWindow:
    def test_logcat_and_dropbox_merge(self):
        clock = FakeClock()
        ctx = make_ctx(clock, packages={SETTINGS: ["launch"]})
        ev = run_collect(_settings_crash_cap(clock), ctx, clock)
        settings = [e for e in ev["events"] if e["package"] == SETTINGS]
        assert len(settings) == 1
        assert settings[0]["source"] == ["dropbox:data_app_crash", "logcat:crash"]
        assert settings[0]["time_src"] == "logcat" and settings[0]["decisive"] is True
        assert ev["status"] == "ok" and ev["decisive"] is True

    def test_event_before_start_dropped(self):
        clock = FakeClock()
        ctx = make_ctx(clock, packages={"com.example.old": ["launch"]})
        ev = run_collect(_settings_crash_cap(clock), ctx, clock)
        assert all(e["package"] != "com.example.old" for e in ev["events"])
        assert ev["decisive"] is False

    def test_end_before_start_clock_skew(self):
        clock = FakeClock()
        ctx = make_ctx(clock, packages={SETTINGS: ["launch"]})
        cap = _settings_crash_cap(clock, end="1792555100 2026-10-21 11:58:20 +0800")
        ev = run_collect(cap, ctx, clock, advance=1)
        assert ev["window"]["clock_skew"] is True and "clock_skew" in ev["notes"]
        assert all(e["decisive"] is False for e in ev["events"]) and ev["decisive"] is False

    def test_host_drift_over_60s_clock_skew(self):
        clock = FakeClock()
        ctx = make_ctx(clock, packages={SETTINGS: ["launch"]})
        ev = run_collect(_settings_crash_cap(clock), ctx, clock, advance=1)  # dev 90s / host 1s
        assert ev["window"]["clock_skew"] is True
        assert ev["events"] and all(e["decisive"] is False for e in ev["events"])


# ---------------------------------------------------------------------------
# B6 被测包匹配（仅主进程约束）
# ---------------------------------------------------------------------------

def _judge(event, tps, **kw):
    ev = dict({"time": START + 50, "time_src": "logcat", "tz_explicit": True}, **event)
    ce.judge_event(ev, tps, start=START, grace=20, clock_skew=False, tz_changed=False, **kw)
    return ev


class TestB6Match:
    def test_launch_subprocess_and_package_only(self):
        tps = {"com.x": ["launch"], "system_server": ["system"]}
        assert _judge({"type": "crash", "process": "com.x:remote", "package": "com.x"}, tps)["decisive"]
        assert _judge({"type": "crash", "process": None, "package": "com.x"}, tps)["decisive"]

    def test_non_test_package(self):
        ev = _judge({"type": "crash", "process": "com.y", "package": "com.y"}, {"com.x": ["launch"]})
        assert ev["is_test_package"] is False and ev["decisive"] is False

    def test_system_server_without_test_packages(self):
        assert _judge({"type": "system_server", "process": "system_server"}, {})["decisive"]
        assert _judge({"type": "watchdog", "process": "system_server"}, {})["decisive"]

    def test_foreground_only_main_process(self):
        tps = {SETTINGS: ["foreground"]}
        assert _judge({"type": "crash", "process": SETTINGS, "package": SETTINGS}, tps)["decisive"]
        assert not _judge({"type": "crash", "process": SETTINGS + ":remote",
                           "package": SETTINGS}, tps)["decisive"]
        assert not _judge({"type": "anr", "process": None, "package": SETTINGS}, tps)["decisive"]

    def test_gms_persistent_not_matched(self):
        tps = {"com.google.android.gms": ["foreground"]}
        ev = _judge({"type": "crash", "process": "com.google.android.gms.persistent",
                     "package": "com.google.android.gms"}, tps)
        assert ev["decisive"] is False

    def test_context_note_package_validation_and_cap(self):
        ctx = ce.CrashEvidenceContext()
        assert ctx.note_package("bad name", "launch") is False
        for i in range(30):
            ctx.note_package(f"com.p{i}.app", "foreground")
        assert len(ctx.test_packages) == ce.MAX_TEST_PACKAGES


# ---------------------------------------------------------------------------
# B7 焦点解析
# ---------------------------------------------------------------------------

class TestB7Focus:
    def test_normal_and_dialog(self):
        line = "  mCurrentFocus=Window{56df3a4 u0 com.android.settings/com.android.settings.Settings}"
        assert ce.parse_focus(line) == (SETTINGS, "foreground")
        assert ce.parse_focus("mCurrentFocus=Window{1 u0 Application Error: com.foo.bar}") == (
            "com.foo.bar", "crash_dialog")
        assert ce.parse_focus("mCurrentFocus=Window{1 u0 Application Not Responding: com.foo.bar}") == (
            "com.foo.bar", "crash_dialog")

    def test_exclusions(self):
        assert ce.parse_focus(fx("focus_permission_controller.txt")) == (None, None)
        assert ce.parse_focus("mCurrentFocus=Window{1 u0 com.google.android.gms/.Foo}") == (None, None)
        assert ce.parse_focus("mCurrentFocus=Window{1 u0 com.android.adbkeyboard/.Ime}") == (None, None)
        assert ce.parse_focus("") == (None, None)
        assert ce.parse_focus("mCurrentFocus=null") == (None, None)

    def test_launch_source_not_excluded(self):
        ctx = ce.CrashEvidenceContext()
        assert ctx.note_package("com.google.android.gms", "launch") is True

    @pytest.mark.parametrize("win", ["NotificationShade", "StatusBar", "NavigationBar"])
    def test_systemui_windows(self, win):
        line = f"  mCurrentFocus=Window{{1a2b u0 {win}}}"
        assert ce.parse_focus(line) == ("com.android.systemui", "foreground")
        assert ce.parse_focus(fx("focus_notification_shade.txt"))[0] == "com.android.systemui"


# ---------------------------------------------------------------------------
# B8 脱敏
# ---------------------------------------------------------------------------

class TestB8Redact:
    def test_patterns_and_api_key(self, monkeypatch):
        monkeypatch.setenv("AUTOGLM_API_KEY", "FAKE-API-KEY-0123456789")
        out = ce.redact(fx("secrets.txt"))
        for secret in ("abcDEF123", "tok_12345", "hunter2xyz", "alice", "s3cr3tpw",
                       "FAKE-API-KEY-0123456789", "zzzYYY987"):
            assert secret not in out
        assert "***:***@proxy.example.com" in out

    def test_summary_reason_artifact_masked(self, monkeypatch, tmp_path):
        monkeypatch.setenv("AUTOGLM_API_KEY", "FAKE-API-KEY-0123456789")
        clock = FakeClock()
        ctx = make_ctx(clock, packages={SETTINGS: ["launch"]})
        leak = "java.lang.IllegalStateException: token=tok_12345 FAKE-API-KEY-0123456789"
        prints = {("2026-10-21 12:00:41", "data_app_crash"):
                  fx("dropbox_print_crash.txt").replace(
                      "java.lang.NullPointerException: Attempt to invoke virtual method "
                      "'int java.lang.String.length()' on a null object reference", leak)}
        cap = FakeCapture(clock, listing=fx("dropbox_list.txt"), prints=prints)
        ev = run_collect(cap, ctx, clock)
        summary = json.dumps(ce.report_summary(ev), ensure_ascii=False)
        expl = ce.build_explanation(ev["events"], 120, ev["test_packages"])
        ce.write_artifacts(ev, tmp_path / "evidence", tmp_path)
        files = "".join(p.read_text(encoding="utf-8") for p in (tmp_path / "evidence").iterdir())
        for blob in (summary, expl, files, json.dumps(ev["snippets"], ensure_ascii=False)):
            assert "tok_12345" not in blob and "FAKE-API-KEY-0123456789" not in blob

# ---------------------------------------------------------------------------
# B9 / B15 摘要封顶
# ---------------------------------------------------------------------------

def _fake_evidence(n: int, *, retry_blocked=False, text_len=600) -> dict:
    events = []
    for i in range(n):
        events.append({
            "type": "crash", "package": f"com.transsion.example.verylongmodulename{i}",
            "process": f"com.transsion.example.verylongmodulename{i}:sub", "time": START + i,
            "time_iso": ce.epoch_iso(START + i, "+0800"), "summary": "java.lang.X: " + "y" * text_len,
            "source": ["dropbox:data_app_crash", "logcat:crash"], "foreground": True,
            "is_test_package": i == min(7, n - 1), "decisive": i == min(7, n - 1),
            "lines": ["l"] * 300,
        })
    tps = {f"com.transsion.example.verylongmodulename{i}": ["launch", "foreground"] for i in range(6)}
    return {"status": "ok", "reason": "", "window": {"start": "2026-10-21T12:00:00+08:00",
            "end": "2026-10-21T12:01:30+08:00", "clock_skew": False},
            "test_packages": tps, "events": events, "decisive": True, "overridden": True,
            "original_status": "passed", "retry_blocked": retry_blocked,
            "notes": ["print_capped", "reboot_in_window"], "truncated": False,
            "artifact": "screenshots/app-settings/SF-202508-000043-01/evidence/crash_evidence.json",
            "snippets": [{"title": "t", "text": "x" * 5000}]}


class TestB9B15Summary:
    def test_fifty_events_capped(self):
        s = ce.report_summary(_fake_evidence(50))
        assert ce.compact_bytes(s) <= ce.SUMMARY_MAX_BYTES
        assert s["truncated"] is True and "snippets" not in s
        assert s["events"][0]["decisive"] is True and s["event_count"] == 50

    def test_retry_blocked_always_present(self):
        s = ce.report_summary(_fake_evidence(4, retry_blocked=True))
        assert ce.compact_bytes(s) <= ce.SUMMARY_MAX_BYTES
        assert s["retry_blocked"] is True and s["truncated"] is True
        assert any(e["decisive"] for e in s["events"])
        small = ce.report_summary({"status": "ok", "events": []})
        assert small["retry_blocked"] is False and small["truncated"] is False

    def test_none(self):
        assert ce.report_summary(None) is None


# ---------------------------------------------------------------------------
# B10 / B14 预算与失败隔离
# ---------------------------------------------------------------------------

class TestB10B14Budget:
    def test_slow_commands_skipped_budget_partial(self):
        clock = FakeClock()
        ctx = make_ctx(clock, packages={SETTINGS: ["launch"]})
        many = listing(*[(f"2026-10-21 12:00:{40 + i}", "data_app_crash",
                          f"Process: com.o{i}.app/PID: 1") for i in range(3)])
        cap = FakeCapture(clock, listing=many, delays={"logcat": 9, "list": 9, "print": [5, 1, 1]})
        before = ctx.budget_used
        ev = run_collect(cap, ctx, clock)
        assert ctx.budget_used - before <= ce.DEFAULT_BUDGET_SEC + 1e-6
        assert ev["status"] == "partial"
        assert ev["sources"]["dropbox_print"] == "skipped_budget"

    @pytest.mark.parametrize("exc", [RuntimeError("boom"), StepTimeoutError("t"),
                                     DeviceConnectionError("offline")])
    def test_exceptions_never_raise(self, exc):
        clock = FakeClock()
        ctx = make_ctx(clock)
        ev = run_collect(FakeCapture(clock, exc={"logcat": exc, "list": exc}), ctx, clock)
        assert ev["status"] == "failed" and ev["decisive"] is False
        ev2 = run_collect(FakeCapture(clock, exc={"logcat": exc}, listing=fx("dropbox_list.txt")),
                          make_ctx(clock), clock)
        assert ev2["status"] == "partial" and ev2["reason"] == "logcat_failed"

    def test_start_clock_failure_no_more_calls(self):
        clock = FakeClock()
        ctx = ce.CrashEvidenceContext(case_id="SF-1")
        cap = FakeCapture(clock, exc={"date": RuntimeError("x")})
        ce.begin(cap, ctx, clock)
        assert ctx.status == "failed" and ctx.reason == "clock_unavailable"
        n = len(cap.calls)
        ev = ce.collect(cap, ctx, clock=clock)
        assert len(cap.calls) == n and ev["status"] == "failed" and ev["reason"] == "clock_unavailable"

    def test_begin_uses_single_shell_string(self):
        clock = FakeClock()
        ctx = ce.CrashEvidenceContext()
        cap = FakeCapture(clock, end=START_LINE)
        ce.begin(cap, ctx, clock)
        assert cap.calls[0][0] == ["shell", "date '+%s %Y-%m-%d %H:%M:%S %z'"]
        assert ctx.start.epoch == START and ctx.start.tz == "+0800"

    def test_pre_and_final_share_budget(self):
        clock = FakeClock()
        ctx = make_ctx(clock, packages={SETTINGS: ["launch"]})
        cap = _settings_crash_cap(clock, delays={"logcat": [7, 6], "list": [3, 3], "print": [9]})
        pre = run_collect(cap, ctx, clock, final=False, advance=40)
        assert cap.cmds("print") == []
        assert pre["duration"] <= ce.PRE_BUDGET_CAP + 1e-6
        assert pre["sources"]["dropbox_list"] in ("failed", "skipped_budget")
        left = ctx.budget_left()
        assert left >= 12 - 1e-6
        final = run_collect(cap, ctx, clock, advance=50)
        assert final["duration"] <= left + 1e-6
        assert ctx.budget_used <= ce.DEFAULT_BUDGET_SEC + 1e-6
        assert "skipped_budget" in final["sources"].values() or final["sources"].get(
            "dropbox_print") == "failed"


# ---------------------------------------------------------------------------
# B11 产物
# ---------------------------------------------------------------------------

class TestB11Artifacts:
    def test_write_with_events(self, tmp_path):
        clock = FakeClock()
        ctx = make_ctx(clock, packages={SETTINGS: ["launch"]})
        ev = run_collect(_settings_crash_cap(clock), ctx, clock)
        out = ce.evidence_dir(tmp_path, "app-settings", "SF-202508-000043-01")
        rel = ce.write_artifacts(ev, out, tmp_path)
        assert rel == "screenshots/app-settings/SF-202508-000043-01/evidence/crash_evidence.json"
        assert (out / "crash_evidence.json").stat().st_size <= ce.ARTIFACT_JSON_MAX
        assert (out / "crash_raw.txt").stat().st_size <= ce.ARTIFACT_RAW_MAX
        doc = json.loads((out / "crash_evidence.json").read_text(encoding="utf-8"))
        assert doc["events"][0]["lines"] and "_raw" not in doc and "snippets" not in doc

    def test_clean_case_no_files(self, tmp_path):
        clock = FakeClock()
        ev = run_collect(FakeCapture(clock, listing="Drop box contents: 0 entries\n"),
                         make_ctx(clock), clock)
        assert ev["status"] == "ok" and ev["events"] == []
        assert ce.write_artifacts(ev, tmp_path / "evidence", tmp_path) is None
        assert not (tmp_path / "evidence").exists()

    def test_write_failure_and_raw_truncation(self, tmp_path):
        blocker = tmp_path / "blocker"
        blocker.write_text("x")
        ev = {"status": "partial", "events": [], "notes": [], "_raw": "a"}
        assert ce.write_artifacts(ev, blocker / "evidence", tmp_path) is None
        assert ev["artifact"] is None and "artifact_write_failed" in ev["notes"]
        big = {"status": "partial", "events": [], "notes": [], "_raw": "z" * (500 * 1024)}
        ce.write_artifacts(big, tmp_path / "ev2", tmp_path)
        assert big["truncated"] is True
        assert (tmp_path / "ev2" / "crash_raw.txt").stat().st_size <= ce.ARTIFACT_RAW_MAX

# ---------------------------------------------------------------------------
# B12 事件时间（logcat 佐证 > 正文 > 头行）
# ---------------------------------------------------------------------------

def _anr_cap(clock, head: str, print_text: str, logcat: str = ""):
    lst = listing((head, "data_app_anr", f"Process: {SETTINGS}/PID: 12345/UID: 1000"))
    return FakeCapture(clock, logcat=logcat, listing=lst,
                       prints={(head, "data_app_anr"): print_text.replace(
                           "2026-10-21 12:00:05", head)})


class TestB12EventTime:
    def test_late_anr_body_before_start_dropped(self):
        clock = FakeClock()
        ctx = make_ctx(clock, packages={SETTINGS: ["launch"]})
        ev = run_collect(_anr_cap(clock, "2026-10-21 12:00:05", fx("dropbox_print_anr_late.txt")),
                         ctx, clock)
        assert ev["events"] == [] and ev["decisive"] is False

    def test_head_only_anr_in_grace_not_decisive(self):
        clock = FakeClock()
        ctx = make_ctx(clock, packages={SETTINGS: ["launch"]})
        ev = run_collect(_anr_cap(clock, "2026-10-21 12:00:05", fx("dropbox_print_anr_notime.txt")),
                         ctx, clock)
        [e] = ev["events"]
        assert e["time_src"] == "head" and e["decisive"] is False and e["nd"] == "start_grace"
        assert "start_grace" in ev["notes"]

    def test_head_only_anr_after_grace_decisive(self):
        clock = FakeClock()
        ctx = make_ctx(clock, packages={SETTINGS: ["launch"]})
        ev = run_collect(_anr_cap(clock, "2026-10-21 12:00:30", fx("dropbox_print_anr_notime.txt")),
                         ctx, clock)
        [e] = ev["events"]
        assert e["decisive"] is True and e["subject"].startswith("Broadcast of Intent")

    def _native(self, clock, logcat_epoch: str):
        head = "2026-10-21 12:00:10"
        lst = listing((head, "data_app_native_crash", "Process: com.transsion.camera/PID: 9800"))
        logcat = fx("logcat_native.txt").replace("1792555245.321", logcat_epoch)
        prints = {(head, "data_app_native_crash"):
                  fx("dropbox_print_native.txt").replace("2026-10-21 12:00:46", head)}
        return FakeCapture(clock, logcat=logcat, listing=lst, prints=prints)

    def test_native_in_grace_corroborated_by_logcat(self):
        clock = FakeClock()
        ctx = make_ctx(clock, packages={"com.transsion.camera": ["launch"]})
        ev = run_collect(self._native(clock, "1792555208.321"), ctx, clock)
        [e] = ev["events"]
        assert e["time_src"] == "logcat" and e["decisive"] is True
        assert sorted(e["source"]) == ["dropbox:data_app_native_crash", "logcat:crash"]

    def test_logcat_corroboration_before_start_drops_dropbox(self):
        clock = FakeClock()
        ctx = make_ctx(clock, packages={"com.transsion.camera": ["launch"]})
        ev = run_collect(self._native(clock, "1792555195.000"), ctx, clock)
        assert ev["events"] == []


# ---------------------------------------------------------------------------
# B13 时区变化
# ---------------------------------------------------------------------------

class TestB13Timezone:
    def _cap(self, clock, logcat=""):
        head = "2026-10-21 04:00:45"
        prints = {(head, "data_app_crash"):
                  fx("dropbox_print_crash.txt").replace("2026-10-21 12:00:41", head)}
        return FakeCapture(clock, end="1792555290 2026-10-21 04:01:30 +0000", logcat=logcat,
                           listing={"2026-10-21": fx("dropbox_list_tz_changed.txt")}, prints=prints)

    def test_dropbox_only_not_decisive(self):
        clock = FakeClock()
        ctx = make_ctx(clock, packages={SETTINGS: ["launch"]})
        cap = self._cap(clock)
        ev = run_collect(cap, ctx, clock)
        assert cap.cmds("list") == ["dumpsys dropbox 2026-10-21"]
        [e] = ev["events"]
        assert e["time"] == START + 45 and e["decisive"] is False and e["nd"] == "tz_changed"
        assert "tz_changed" in ev["notes"] and ev["tz_changed"] is True

    def test_logcat_corroborated_still_decisive(self):
        clock = FakeClock()
        ctx = make_ctx(clock, packages={SETTINGS: ["launch"]})
        ev = run_collect(self._cap(clock, logcat=fx("logcat_java_epoch.txt")), ctx, clock)
        settings = [e for e in ev["events"] if e["package"] == SETTINGS]
        assert settings[0]["time_src"] == "logcat" and settings[0]["decisive"] is True


# ---------------------------------------------------------------------------
# B16 dropbox 逐条打印
# ---------------------------------------------------------------------------

class TestB16PrintSelection:
    def test_only_window_entry_printed(self):
        clock = FakeClock()
        ctx = make_ctx(clock, packages={SETTINGS: ["launch"]})
        cap = FakeCapture(clock, listing=fx("dropbox_list_many_today.txt"),
                          prints={("2026-10-21 12:00:41", "data_app_anr"):
                                  fx("dropbox_print_many_today.txt")})
        ev = run_collect(cap, ctx, clock)
        assert cap.cmds("print") == [
            "dumpsys dropbox --print '2026-10-21 12:00:41' data_app_anr | head -c 262144"]
        [e] = ev["events"]
        assert e["subject"].startswith("Input dispatching timed out")
        assert e["time_src"] == "body" and e["time"] == START + 36 and e["decisive"] is True

    def test_seven_entries_print_five(self):
        clock = FakeClock()
        ctx = make_ctx(clock, packages={SETTINGS: ["launch"]})
        rows = [("2026-10-21 12:00:50", "system_server_crash", "Process: system_server/PID: 1500"),
                ("2026-10-21 12:00:21", "data_app_crash", f"Process: {SETTINGS}/PID: 1")]
        rows += [(f"2026-10-21 12:00:3{i}", "data_app_crash", f"Process: com.o{i}.app/PID: 2")
                 for i in range(5)]
        cap = FakeCapture(clock, listing=listing(*rows))
        ev = run_collect(cap, ctx, clock)
        printed = [PRINT_RE.search(c).group(1)[11:] for c in cap.cmds("print")]
        assert printed == ["12:00:50", "12:00:21", "12:00:34", "12:00:33", "12:00:32"]
        assert "print_capped" in ev["notes"] and ev["event_count"] == 7

    def test_arg_rejected(self):
        entries = [{"head": "2026-10-21 12:00:41' ; rm -rf /", "tag": "data_app_crash", "epoch": 1},
                   {"head": "2026-10-21 12:00:41", "tag": "unknown_tag", "epoch": 1}]
        selected, capped, rejected = ce.select_print_entries(entries, {})
        assert selected == [] and capped == [] and len(rejected) == 2
        assert not ce.valid_print_args("2026-10-21", "data_app_crash")


# ---------------------------------------------------------------------------
# B17 原因文案
# ---------------------------------------------------------------------------

LONG_PKG = "com.transsion.example.verylongmodulename1"


def _ev(**kw):
    base = {"type": "crash", "package": LONG_PKG, "process": LONG_PKG, "decisive": True,
            "time_iso": "2026-10-21T12:00:41+08:00", "source": ["dropbox:data_app_crash"],
            "matched": LONG_PKG,
            "summary": "java.lang.IllegalStateException: " + "very long message " * 10}
    base.update(kw)
    return base


class TestB17Explanation:
    def test_head_kept_segments_dropped_first(self):
        tps = {LONG_PKG: ["launch", "foreground"]}
        events = [_ev(), _ev(package="com.b.c", process="com.b.c", matched="com.b.c")]
        text = ce.build_explanation(events, 120, tps)
        assert text.startswith(f"CRASH_DETECTED: crash {LONG_PKG}: java.lang.IllegalStateException")
        assert len(text) <= 120 and text.endswith("…")
        assert " ; " not in text and "依据" not in text and "来源" not in text and " @" not in text
        short = ce.build_explanation(
            [_ev(package="com.a.b", process="com.a.b", matched="com.a.b",
                 summary="java.lang.IllegalStateException: x")],
            200, {"com.a.b": ["launch", "foreground"]})
        assert short.endswith("@12:00:41 | 来源 dropbox:data_app_crash | 依据 launch/foreground")

    def test_anr_native_and_overlong_head(self):
        anr = ce.build_explanation([_ev(type="anr", package="com.a.b", subject="Input timed out\nmore")])
        assert anr.startswith("CRASH_DETECTED: anr com.a.b: ANR: Input timed out")
        nat = ce.build_explanation([_ev(type="native_crash", package="com.a.b",
                                        summary="signal 11 (SIGSEGV), code 1", abort=None)])
        assert nat.startswith("CRASH_DETECTED: native_crash com.a.b: signal 11 (SIGSEGV)")
        pkg = "com." + "x" * 130
        head = ce.build_explanation([_ev(package=pkg)])
        assert head == f"CRASH_DETECTED: crash {pkg}: java.lang.IllegalStateException"
