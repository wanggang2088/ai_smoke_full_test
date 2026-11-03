"""DeviceReadinessChecker — 执行前设备就绪【只读】预检（需求 15）。

关键边界（务必遵守）：本模块只做**只读**的门禁检查，**绝不执行任何设备恢复动作**。
唤醒、亮屏、无密码解锁、跳过 OOBE、回桌面、常亮等恢复动作全部由**刷机插件**负责，
本模块不做。因此：

  * 需求 15.2（执行唤醒）/ 15.3（尝试无密码解锁）/ 15.4（执行回桌面动作）中的
    "执行恢复动作"部分**不实现**；改为：只采集状态并判定，检测到未就绪就按分类快速失败。
  * 15.4 的回桌面判定仅"只读校验前台是否为桌面窗口"（不发回桌面命令），前台非桌面→判未就绪。

容忍开关（默认已开 DEVICE_NOT_HOME；不破坏上述只读约束）
--------------------------------------------------------
允许"只告警不拦截"的分类集合，命中时**不跳过用例、只打 WARNING**。

**默认值 = ``DEVICE_NOT_HOME``**（见 ``_DEFAULT_TOLERATE``），即开箱即用、无需配置任何
环境变量。理由：``_HOME_HINTS`` 只能枚举已知桌面包名，自研 OS 的桌面包名不在其中就会被
误判"前台非桌面"，而**每条冒烟用例首步都自带 ``@adb:home`` 会自行回桌面**，框架再拦一道
纯属误杀（真实现象：整个套件被判 DEVICE_NOT_HOME 后全部 SKIPPED）。

``AUTOGLM_READINESS_TOLERATE`` 环境变量可覆盖默认值（逗号分隔）：

  * 未设置 → 用默认值 ``DEVICE_NOT_HOME``
  * ``NONE`` / ``OFF`` / ``STRICT`` / 空串 → 严格拦截（关掉容忍）
  * ``ALL`` / ``*`` → 全部可容忍分类
  * 其它 → 显式列出的分类，如 ``DEVICE_NOT_HOME,DEVICE_LOCKED``

命中容忍时：分类与原因**如实记录**（``classification`` 不变、``tolerated=True``），
仅 ``ready`` 置 True 让用例继续执行，并打 WARNING 日志，报告仍可追溯。
本模块依旧不执行任何恢复动作。

在首个 PhoneAgent 调用前，通过 adb 采集并记录：``sys.boot_completed``、屏幕交互状态、
亮屏状态、Keyguard 状态、``device_provisioned``、``user_setup_complete``、当前前台
Activity、当前前台 Window，随后判定分类并快速失败（不做恢复）。
"""

from __future__ import annotations

import logging
import os
import re
import subprocess
import time
from dataclasses import dataclass, field
from typing import Any, Callable

logger = logging.getLogger(__name__)

# 容忍分类的环境变量名：逗号分隔的分类列表，命中者"只告警不拦截"。
ENV_READINESS_TOLERATE = "AUTOGLM_READINESS_TOLERATE"

# ---- 就绪判定分类 ----
DEVICE_READY = "DEVICE_READY"          # 已达 Device_Ready：亮屏可交互、未锁屏、已过 OOBE、前台为桌面
DEVICE_LOCKED = "DEVICE_LOCKED"        # Keyguard 锁定
DEVICE_OOBE = "DEVICE_OOBE"            # 用户初始化未完成（device_provisioned / user_setup_complete）
DEVICE_BLACK_SCREEN = "DEVICE_BLACK_SCREEN"  # 未亮屏 / 不可交互 / 截图诊断 True_Black_Screen
DEVICE_NOT_HOME = "DEVICE_NOT_HOME"    # 前台窗口不是桌面（回桌面只读校验未通过）
# 窗口/输入子系统卡死：无焦点窗口 + WM 仍持有 sleep token + 电源侧已 Awake（见 detect_frozen）。
# 刻意**不**放进 _TOLERABLE_CLASSIFICATIONS：卡死设备上跑用例只会全部白跑，ALL 也不容忍它。
DEVICE_FROZEN = "DEVICE_FROZEN"

# 卡死判定命中后隔多久再读一次确认（秒）。窗口切换瞬间 mCurrentFocus 也可能短暂为 null，
# 只读一次会把正常设备误判成卡死；卡死是持续态，隔一会儿再看仍成立才算。
_FROZEN_CONFIRM_DELAY_SEC = 1.5

# 常见桌面（Launcher）包名/窗口关键字，用于只读校验前台是否为桌面窗口。
_HOME_HINTS = (
    "launcher",            # com.android.launcher3 / 各 OEM launcher 通用
    "xoslauncher",         # 传音 XOS
    "hioslauncher",        # 传音 HIOS
    "itellauncher",        # 传音 itel
    "trebuchet",           # AOSP/LineageOS
    "nexuslauncher",       # Pixel
    "com.miui.home",       # MIUI
    "com.sec.android.app.launcher",  # 三星
)

# adb 命令默认超时（秒）——单条只读采集命令应很快返回。
_ADB_CMD_TIMEOUT = 10

# 允许被容忍（只告警不拦截）的分类白名单：DEVICE_READY 本身无需容忍，故不含。
_TOLERABLE_CLASSIFICATIONS = frozenset(
    {DEVICE_LOCKED, DEVICE_OOBE, DEVICE_BLACK_SCREEN, DEVICE_NOT_HOME}
)

# 框架默认容忍集合：开箱即用容忍 DEVICE_NOT_HOME（自研 OS 桌面包名无法枚举，
# 且用例首步自带 @adb:home 会自行回桌面，框架再拦一道属误杀）。
# 需要恢复严格拦截时设 AUTOGLM_READINESS_TOLERATE=NONE。
_DEFAULT_TOLERATE = frozenset({DEVICE_NOT_HOME})

# 显式关闭容忍的取值（环境变量用）：等价于严格拦截。
_TOLERATE_OFF_TOKENS = frozenset({"NONE", "OFF", "STRICT", "FALSE", "0"})


def parse_tolerate(spec: str | None) -> frozenset[str]:
    """解析容忍分类配置串为分类集合。

    * 逗号/分号/空白分隔均可；大小写不敏感（统一大写）。
    * 空值 / None → 空集合（严格拦截）。注意：这是"显式给了空"的语义；
      "完全没配"走 ``_DEFAULT_TOLERATE``，由调用方（``__init__``）区分。
    * ``NONE`` / ``OFF`` / ``STRICT`` / ``FALSE`` / ``0`` → 空集合（关掉容忍）。
    * ``ALL`` / ``*`` → 全部可容忍分类。
    * 无法识别的分类项忽略并打 WARNING（避免拼错静默失效）。
    """
    if not spec or not spec.strip():
        return frozenset()
    tokens = [t.strip().upper() for t in spec.replace(";", ",").replace(" ", ",").split(",")]
    tokens = [t for t in tokens if t]
    # 关闭优先于其它取值：写了 NONE 就是要严格拦截，避免与残留配置混淆后误放行。
    if any(t in _TOLERATE_OFF_TOKENS for t in tokens):
        return frozenset()
    if any(t in ("ALL", "*") for t in tokens):
        return frozenset(_TOLERABLE_CLASSIFICATIONS)
    known, unknown = set(), []
    for tok in tokens:
        if tok in _TOLERABLE_CLASSIFICATIONS:
            known.add(tok)
        else:
            unknown.append(tok)
    if unknown:
        logger.warning(
            "%s 含无法识别的分类，已忽略: %s（可选值: %s / ALL）",
            ENV_READINESS_TOLERATE, ", ".join(unknown),
            ", ".join(sorted(_TOLERABLE_CLASSIFICATIONS)),
        )
    return frozenset(known)


@dataclass
class DeviceReadinessResult:
    """设备就绪只读预检结果。

    记录每项原始采集值、最终分类和总耗时。因为本模块不做任何恢复动作，
    故不记录"恢复动作 / 恢复后采集值"（它们不存在）。
    """
    ready: bool                                  # 是否放行执行（含"未就绪但已容忍"）
    classification: str                          # DEVICE_READY / DEVICE_LOCKED / ...
    tolerated: bool = False                      # 分类未就绪但被容忍放行（只告警不拦截）
    # ---- 原始采集值 ----
    boot_completed: str | None = None            # sys.boot_completed 原始值（"1" 表示已完成）
    screen_on: bool | None = None                # 是否亮屏
    interactive: bool | None = None              # 屏幕是否可交互（Awake）
    keyguard_locked: bool | None = None          # Keyguard 是否锁定
    device_provisioned: str | None = None        # global device_provisioned 原始值
    user_setup_complete: str | None = None       # secure user_setup_complete 原始值
    foreground_activity: str | None = None       # 当前前台 Activity
    foreground_window: str | None = None         # 当前前台 Window
    is_home_foreground: bool | None = None        # 前台是否为桌面窗口（只读判定）
    screenshot_diagnosis: str | None = None      # 若做了截图诊断，记录其分类
    duration: float = 0.0                        # 预检总耗时（秒）
    raw: dict[str, Any] = field(default_factory=dict)  # 原始命令输出留档

    def to_dict(self) -> dict[str, Any]:
        return {
            "ready": self.ready,
            "classification": self.classification,
            "tolerated": self.tolerated,
            "boot_completed": self.boot_completed,
            "screen_on": self.screen_on,
            "interactive": self.interactive,
            "keyguard_locked": self.keyguard_locked,
            "device_provisioned": self.device_provisioned,
            "user_setup_complete": self.user_setup_complete,
            "foreground_activity": self.foreground_activity,
            "foreground_window": self.foreground_window,
            "is_home_foreground": self.is_home_foreground,
            "screenshot_diagnosis": self.screenshot_diagnosis,
            "duration": self.duration,
            "raw": dict(self.raw),
        }


class DeviceReadinessChecker:
    """设备就绪只读预检器（需求 15）。

    Parameters
    ----------
    device_id:
        ADB 设备序列号；None 时使用默认设备。
    adb_runner:
        可注入的 adb 执行函数 ``adb_runner(args: list[str]) -> str``（返回 stdout）。
        缺省用内置 subprocess 实现。便于单测 mock，不依赖真机。
    screenshot_diagnostics:
        可选的截图诊断器（ScreenshotDiagnostics）；提供时结合 ``capture_png`` 做
        True_Black_Screen 判定。
    capture_png:
        可选的截图函数 ``capture_png() -> bytes``（返回 PNG 字节）；与
        ``screenshot_diagnostics`` 搭配用于黑屏诊断。二者缺一则跳过截图诊断，
        仅按亮屏/交互状态判黑屏。
    tolerate:
        可选的容忍分类集合/配置串（"只告警不拦截"）。None 时从环境变量
        ``AUTOGLM_READINESS_TOLERATE`` 读取；环境变量也未设置则用框架默认值
        ``_DEFAULT_TOLERATE``（= ``{DEVICE_NOT_HOME}``，开箱即用）。
        传空串 ``""`` 或 ``"NONE"`` 表示显式严格拦截。
    """

    def __init__(
        self,
        device_id: str | None = None,
        adb_runner: Callable[[list[str]], str] | None = None,
        screenshot_diagnostics: Any | None = None,
        capture_png: Callable[[], bytes] | None = None,
        tolerate: str | set[str] | frozenset[str] | None = None,
    ) -> None:
        self.device_id = device_id
        self._adb_runner = adb_runner or self._default_adb_runner
        self._diag = screenshot_diagnostics
        self._capture_png = capture_png
        if tolerate is None:
            env_spec = os.environ.get(ENV_READINESS_TOLERATE)
            # 区分"没配"(用框架默认) 与"配了空/NONE"(显式严格拦截)。
            self._tolerate = (
                frozenset(_DEFAULT_TOLERATE) if env_spec is None
                else parse_tolerate(env_spec)
            )
        elif isinstance(tolerate, str):
            self._tolerate = parse_tolerate(tolerate)
        else:
            self._tolerate = parse_tolerate(",".join(tolerate))

    # ------------------------------------------------------------------
    # 采集 + 判定
    # ------------------------------------------------------------------

    def check(self) -> DeviceReadinessResult:
        """采集设备状态并判定就绪分类（只读，不做恢复）。"""
        start = time.time()
        raw: dict[str, Any] = {}

        boot_completed = self._safe("getprop_boot", lambda: self._getprop("sys.boot_completed"), raw)
        power_dump = self._safe("dumpsys_power", lambda: self._adb(["shell", "dumpsys", "power"]), raw)
        # 亮屏状态必须**同时**看 dumpsys display（实测 2026-09-23 run 3bb0a65e）：
        # CO9m-17.0.0.036 的 dumpsys power 里 `Display Power:` 后面跟的是对象地址
        # （`PowerManagerService$2@7f23629`）而不是 `state=ON`，也没有 mScreenOn /
        # mInteractive —— 于是 _parse_screen_on 恒返回 None，黑屏判定失去了最关键的一路
        # 输入：screenshot_diagnostics 拿 screen_on=None 算出 device_awake=False，
        # 把所有近黑帧都定性成 True_Black_Screen 且**跳过重拍**（那轮 61 张全黑图
        # recaptured 全是 false）。亮屏状态只在 dumpsys display 的 mScreenState= 里。
        display_dump = self._safe(
            "dumpsys_display", lambda: self._adb(["shell", "dumpsys", "display"]), raw
        )
        window_dump = self._safe("dumpsys_window", lambda: self._adb(["shell", "dumpsys", "window"]), raw)
        activity_dump = self._safe(
            "dumpsys_activity",
            lambda: self._adb(["shell", "dumpsys", "activity", "activities"]),
            raw,
        )
        device_provisioned = self._safe(
            "device_provisioned",
            lambda: self._adb(["shell", "settings", "get", "global", "device_provisioned"]),
            raw,
        )
        user_setup_complete = self._safe(
            "user_setup_complete",
            lambda: self._adb(["shell", "settings", "get", "secure", "user_setup_complete"]),
            raw,
        )

        screen_on = _parse_screen_on(power_dump, display_dump)
        interactive = _parse_interactive(power_dump)
        keyguard_locked = _parse_keyguard_locked(window_dump)
        foreground_activity = _parse_foreground_activity(activity_dump)
        foreground_window = _parse_foreground_window(window_dump)
        is_home = _is_home(foreground_activity) or _is_home(foreground_window)

        # 卡死判定（LK7KDEVA17000029 实测）：mCurrentFocus=null 时 _parse_foreground_window
        # 会回退到 mFocusedApp（launcher），于是卡死设备被判 DEVICE_READY、连跑两轮白跑 34 条。
        # 回退本身保留（窗口切换瞬间焦点也会短暂为空），这里另用三条件识别卡死，
        # 命中后隔 _FROZEN_CONFIRM_DELAY_SEC 再读一次，两次都成立才判 DEVICE_FROZEN。
        frozen = detect_frozen(window_dump, power_dump, activity_dump)
        if frozen["frozen"]:
            time.sleep(_FROZEN_CONFIRM_DELAY_SEC)
            window_again = self._safe(
                "dumpsys_window_confirm",
                lambda: self._adb(["shell", "dumpsys", "window"]),
                raw,
            )
            power_again = self._safe(
                "dumpsys_power_confirm",
                lambda: self._adb(["shell", "dumpsys", "power"]),
                raw,
            )
            frozen = detect_frozen(window_again, power_again, activity_dump)
            frozen["confirmed"] = frozen["frozen"]
        raw["frozen_signals"] = frozen

        # 截图黑屏诊断（可选）：仅在提供了 diagnostics + capture_png 时进行。
        screenshot_diagnosis: str | None = None
        if self._diag is not None and self._capture_png is not None:
            screenshot_diagnosis = self._safe_diag(screen_on, interactive)
            raw["screenshot_diagnosis"] = screenshot_diagnosis

        result = DeviceReadinessResult(
            ready=False,
            classification=DEVICE_READY,
            boot_completed=_clean(boot_completed),
            screen_on=screen_on,
            interactive=interactive,
            keyguard_locked=keyguard_locked,
            device_provisioned=_clean(device_provisioned),
            user_setup_complete=_clean(user_setup_complete),
            foreground_activity=foreground_activity,
            foreground_window=foreground_window,
            is_home_foreground=is_home,
            screenshot_diagnosis=screenshot_diagnosis,
            raw=raw,
        )

        # ---- 判定分类（只读快速失败，无恢复动作）----
        # 顺序：Keyguard 锁定(15.5) → OOBE 未完成(15.6) → 卡死 → 黑屏(15.7) → 前台非桌面(15.8)。
        black = (
            screen_on is False
            or interactive is False
            or screenshot_diagnosis == "True_Black_Screen"
        )
        if keyguard_locked:
            result.classification = DEVICE_LOCKED
        elif _is_oobe(device_provisioned, user_setup_complete):
            result.classification = DEVICE_OOBE
        elif frozen["frozen"]:
            result.classification = DEVICE_FROZEN
        elif black:
            result.classification = DEVICE_BLACK_SCREEN
        elif is_home is False:
            result.classification = DEVICE_NOT_HOME
        else:
            result.classification = DEVICE_READY
            result.ready = True

        # ---- 容忍放行：分类如实保留，仅 ready 置 True（只告警不拦截）----
        if not result.ready and result.classification in self._tolerate:
            result.ready = True
            result.tolerated = True

        result.duration = time.time() - start
        logger.info(
            "设备就绪只读预检: %s (screen_on=%s interactive=%s keyguard=%s "
            "provisioned=%s setup=%s home=%s) 耗时=%.2fs",
            result.classification, screen_on, interactive, keyguard_locked,
            result.device_provisioned, result.user_setup_complete, is_home, result.duration,
        )
        if result.tolerated:
            logger.warning(
                "设备就绪预检未通过（%s），但已按 %s 配置容忍放行：只告警不拦截，"
                "继续执行用例（用例自带回桌面等归位步骤）",
                result.classification, ENV_READINESS_TOLERATE,
            )
        return result

    # ------------------------------------------------------------------
    # 内部辅助
    # ------------------------------------------------------------------

    def _safe(self, key: str, fn: Callable[[], str], raw: dict[str, Any]) -> str:
        """执行单项采集，异常降级为空串并留档（逐项独立降级，不中断整体预检）。"""
        try:
            out = fn()
        except Exception as exc:  # noqa: BLE001 - 逐项降级
            logger.warning("设备状态采集失败 [%s]: %s", key, exc)
            raw[key] = f"<error: {exc}>"
            return ""
        raw[key] = out
        return out

    def _safe_diag(self, screen_on: bool | None, interactive: bool | None) -> str | None:
        """调用截图诊断器判定黑屏（异常降级为 None，不影响其它判定）。"""
        try:
            png = self._capture_png()  # type: ignore[misc]
            diag = self._diag.analyze(  # type: ignore[union-attr]
                png, screen_on=screen_on, interactive=interactive
            )
            return getattr(diag, "classification", None)
        except Exception as exc:  # noqa: BLE001 - 诊断失败不阻断预检
            logger.warning("就绪预检截图诊断失败: %s", exc)
            return None

    def _getprop(self, prop: str) -> str:
        return self._adb(["shell", "getprop", prop])

    def _adb(self, args: list[str]) -> str:
        return self._adb_runner(args)

    def _default_adb_runner(self, args: list[str]) -> str:
        cmd = ["adb"]
        if self.device_id:
            cmd.extend(["-s", self.device_id])
        cmd.extend(args)
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            # 显式 utf-8：text=True 默认按系统 locale 解码，中文 Windows 上是 GBK，
            # adb 输出含非 GBK 字节时会抛 UnicodeDecodeError（堆栈在读取线程里，难排查）
            encoding="utf-8",
            errors="replace",
            timeout=_ADB_CMD_TIMEOUT,
            check=True,
        )
        return (proc.stdout or "").strip()


# ---------------------------------------------------------------------------
# 纯函数解析器（无副作用，便于单测）
# ---------------------------------------------------------------------------

def _clean(text: str | None) -> str | None:
    if text is None:
        return None
    t = text.strip()
    return t or None


def _parse_screen_on(power_dump: str, display_dump: str = "") -> bool | None:
    """从 dumpsys power / dumpsys display 解析亮屏状态。解析不到返回 None。

    **必须同时看 dumpsys display**（实测 run 3bb0a65e，CO9m-17.0.0.036）：
    该 ROM 的 dumpsys power 里 ``Display Power:`` 后面是对象地址而非 ``state=ON``，
    且不含 ``mScreenOn`` / ``mInteractive``，只翻 power 会恒返回 None。
    恒 None 的代价不是"少一个字段"：``screenshot_diagnostics`` 用
    ``(screen_on is True) and (interactive is True)`` 判设备是否醒着，None 会让
    所有近黑帧都被定性成 True_Black_Screen 并**跳过重拍**，黑屏因此永远得不到恢复。

    ``mScreenState`` 取值是 ON / OFF / DOZE / DOZE_SUSPEND / UNKNOWN；
    只有 ON 算亮屏 —— DOZE（AOD）下 screencap 同样是近黑的，不能当亮屏。
    """
    import re

    # 优先 dumpsys display 的 mScreenState：这是唯一在各 ROM 上都稳定存在的字段
    if display_dump:
        m = re.search(r"mscreenstate=(\w+)", display_dump.lower())
        if m:
            return m.group(1) == "on"
    if not power_dump:
        return None
    low = power_dump.lower()
    # 次选 "Display Power: state=ON/OFF"（AOSP 原生格式）
    m = re.search(r"display power:\s*state=(\w+)", low)
    if m:
        return m.group(1) == "on"
    # 再次选 mScreenOn=true/false（老版本）
    m = re.search(r"mscreenon=(true|false)", low)
    if m:
        return m.group(1) == "true"
    # 兜底：power dump 里也可能带 mScreenState（部分厂商把 display 段并进来了）
    m = re.search(r"mscreenstate=(\w+)", low)
    if m:
        return m.group(1) == "on"
    return None


def _parse_interactive(power_dump: str) -> bool | None:
    """从 dumpsys power 解析屏幕是否可交互（Awake）。解析不到返回 None。"""
    if not power_dump:
        return None
    low = power_dump.lower()
    import re
    m = re.search(r"mwakefulness=(\w+)", low)
    if m:
        return m.group(1) == "awake"
    m = re.search(r"minteractive=(true|false)", low)
    if m:
        return m.group(1) == "true"
    return None


def _parse_keyguard_locked(window_dump: str) -> bool | None:
    """从 dumpsys window 解析 Keyguard 是否锁定。解析不到返回 None。"""
    if not window_dump:
        return None
    low = window_dump.lower()
    import re
    for pat in (
        r"mshowinglockscreen=(true|false)",
        r"keyguardshowing=(true|false)",
        r"isstatusbarkeyguard=(true|false)",
        r"mkeyguardshowing=(true|false)",
    ):
        m = re.search(pat, low)
        if m:
            return m.group(1) == "true"
    return None


def _parse_foreground_activity(activity_dump: str) -> str | None:
    """从 dumpsys activity activities 解析当前前台 Activity。"""
    if not activity_dump:
        return None
    import re
    for pat in (r"mResumedActivity[^\n]*\{[^}]*\s+([^\s}]+/[^\s}]+)",
                r"ResumedActivity[^\n]*\s+([^\s}]+/[^\s}]+)",
                r"topResumedActivity[^\n]*\s+([^\s}]+/[^\s}]+)"):
        m = re.search(pat, activity_dump)
        if m:
            return m.group(1).strip()
    return None


def _parse_foreground_window(window_dump: str) -> str | None:
    """从 dumpsys window 解析当前前台/焦点 Window。"""
    if not window_dump:
        return None
    import re
    for pat in (r"mCurrentFocus=Window\{[^}]*\s+([^\s}]+)\}",
                r"mCurrentFocus=[^\n]*\s+([^\s}]+/[^\s}]+)",
                r"mFocusedWindow=Window\{[^}]*\s+([^\s}]+)\}",
                r"mFocusedApp=[^\n]*\s+([^\s}]+/[^\s}]+)"):
        m = re.search(pat, window_dump)
        if m:
            return m.group(1).strip()
    return None


_CURRENT_FOCUS_RE = re.compile(r"mCurrentFocus=(\S+)")
_SLEEP_ENTRIES_RE = re.compile(r"mAllSleepTokens=\[([^\]]*)\]")
_WAKEFULNESS_RE = re.compile(r"mWakefulness=([A-Za-z]+)")


def detect_frozen(
    window_dump: str, power_dump: str, activity_dump: str = ""
) -> dict[str, Any]:
    """判定窗口/输入子系统是否卡死（纯函数，只读解析 dumpsys 全量输出）。

    实测特征（TECNO LK7k 044，LK7KDEVA17000029）：锁屏 10s 超时灭屏与归位的
    WAKEUP + ``wm dismiss-keyguard`` 撞在同一秒，SystemUI 留下 ``AodShowing=true``，
    WM 一直持有 ``"keyguard"`` sleep token。此时 ``input keyevent 82`` 卡到超时，
    只有重启能恢复。三个条件**同时**成立才判卡死：

      1. ``mCurrentFocus=null`` —— 无焦点窗口（**不**用 mFocusedApp 兜底）；
      2. ``mAllSleepTokens=[...]`` 非空 —— WM 认为显示仍在睡眠；
      3. ``mWakefulness=Awake`` —— 电源侧却已唤醒。

    与健康状态的区别（X6878 实测）：锁屏中 token 非空但焦点是 NotificationShade；
    灭屏中 token 非空但 ``mWakefulness=Asleep``；正常前台 token 为空。
    窗口切换瞬间焦点可能短暂为 null，但 token 为空，不命中。

    任一字段解析不到都按"不成立"处理：拿不到证据就不下卡死结论。
    返回字段名刻意避开 ``token``（诊断产物按键名脱敏，含 token 的键会被替换掉）。
    """
    window_dump = window_dump or ""
    m = _CURRENT_FOCUS_RE.search(window_dump)
    focus = m.group(1) if m else None
    m = _SLEEP_ENTRIES_RE.search(window_dump) or _SLEEP_ENTRIES_RE.search(activity_dump or "")
    sleep_entries = m.group(1).strip() if m else None
    m = _WAKEFULNESS_RE.search(power_dump or "")
    wakefulness = m.group(1) if m else None

    focus_null = focus is not None and focus.lower() == "null"
    sleep_held = bool(sleep_entries)
    awake = (wakefulness or "").lower() == "awake"
    return {
        "frozen": focus_null and sleep_held and awake,
        "current_focus": focus,
        "sleep_entries": sleep_entries,
        "wakefulness": wakefulness,
    }


def _is_home(name: str | None) -> bool | None:
    """只读判定给定 Activity/Window 名是否为桌面窗口。name 为 None 时返回 None。"""
    if name is None:
        return None
    low = name.lower()
    return any(h in low for h in _HOME_HINTS)


def _is_oobe(device_provisioned: str | None, user_setup_complete: str | None) -> bool:
    """判定是否处于 OOBE（用户初始化未完成）。

    device_provisioned != 1 或 user_setup_complete != 1 视为 OOBE 未完成。
    值为 None（采集失败）时保守地**不**判 OOBE，避免误拦（交由其它分类兜底）。
    """
    prov = _clean(device_provisioned)
    setup = _clean(user_setup_complete)
    if prov is not None and prov != "1":
        return True
    if setup is not None and setup != "1":
        return True
    return False
