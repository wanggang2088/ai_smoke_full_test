"""TestRunner — 测试执行引擎

调度用例执行，管理 PhoneAgent 生命周期，收集结果。
"""

from __future__ import annotations

import itertools
import logging
import math
import os
import re
import subprocess
import threading
import time
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any, Protocol

from autoglm_test.assertion import AssertionChecker
from autoglm_test import agent_hooks
from autoglm_test import assertion as _assertion_mod
from autoglm_test import cmd_assertion
from autoglm_test import crash_evidence
from autoglm_test import luma_assertion
from autoglm_test.exceptions import (
    AssertionCheckError,
    DeviceConnectionError,
    ManualInterventionRequired,
    StepTimeoutError,
)
from autoglm_test.filter import filter_cases
from autoglm_test.loader import TestCaseLoader
from autoglm_test.metrics import MIN_BUSINESS_CONFIDENCE
from autoglm_test.models import (
    AssertResult,
    CaseResult,
    CaseStatus,
    RunnerConfig,
    StepResult,
    StepStatus,
    SuiteResult,
    TestCase,
    TestStep,
    TestSuite,
)
from autoglm_test.screenshot import ScreenshotManager
from autoglm_test.screen_record import RecordRetention, ScreenRecordManager
from autoglm_test.agent_telemetry import (
    AgentTelemetry,
    STEP_TIMEOUT_THREAD_ALIVE,
    STEP_TIMEOUT_THREAD_STOPPED,
)
from autoglm_test.api_probe import APIProbe
from autoglm_test.device_readiness import (
    DEVICE_BLACK_SCREEN,
    DEVICE_FROZEN,
    DEVICE_LOCKED,
    DEVICE_NOT_HOME,
    DEVICE_OOBE,
    DeviceReadinessChecker,
    detect_frozen,
)
from autoglm_test.diagnostic_artifact import DiagnosticArtifact, write_artifact
from autoglm_test.screenshot_diagnostics import ScreenshotDiagnostics
from autoglm_test.spd_feature import (
    SPD_QUERY_ERROR_PREFIX,
    SpdFeatureGate,
    SpdGateStatus,
)

logger = logging.getLogger(__name__)


class _ScreenshotUnavailableError(Exception):
    """视觉兜底后截图与重拍都失败：没有新图可判，步骤应判 ERROR 而不是拿旧图判定。"""

    def __init__(self, message: str, shots: list[str]):
        super().__init__(message)
        self.shots = shots


# ---------------------------------------------------------------------------
# 非交互回调（传给 PhoneAgent，替掉 phone_agent 默认的 input() 阻塞）
#
# phone_agent 默认实现见 Open-AutoGLM/phone_agent/actions/handler.py：
#   _default_takeover     → input("...Press Enter after completing manual operation...")
#   _default_confirmation → input("Sensitive operation: ...Confirm? (Y/N): ")
# 这两个在**无人值守**的自动化里是致命的：设备一旦触发（未登录账号、验证码、
# 敏感操作），进程就停在等键盘输入，直到有人发现。实测门禁跑批里出现过
# 「检测到您未登录系统，需要登录账号以继续任务」+ 卡死。
# ---------------------------------------------------------------------------


def noninteractive_takeover(message: str) -> None:
    """人工接管请求 → 直接抛异常终止该步，不等键盘。

    归因上是**环境未就绪**（设备没登录/需验证码），不是被测代码的问题。
    抛异常让这一步判失败、继续跑下一条用例，而不是挂住整台设备。
    """
    raise ManualInterventionRequired(
        f"模型请求人工接管（自动化已拒绝，不阻塞等待）: {message}；"
        "多为设备环境未就绪（未登录账号 / 需验证码 / 需授权），请先准备好设备环境"
    )


def noninteractive_confirmation(message: str) -> bool:
    """敏感操作确认 → 一律拒绝（返回 False），不等键盘。

    默认拒绝而非默认同意：冒烟用例不该依赖"确认执行敏感操作"才能过；
    真需要这类操作的用例应显式用 `@adb:` 直通指令表达，而不是让模型
    在自动化跑批里替我们点"同意"。
    """
    logger.warning(
        "模型请求敏感操作确认，自动化下一律拒绝（不阻塞等待）: %s", message
    )
    return False


def _log_assert(action: str, assert_result: AssertResult | None, *, skipped: bool = False) -> None:
    """把单步断言判定打印到 stdout，便于 _run.log 直接看到裁判结论。

    断言裁判改用独立的视觉判定 client（glm-4v-plus 等），其输出不再经 Open-AutoGLM
    的 verbose 打印到控制台，导致 _run.log 看不到判定。这里主动打印一行精简结论
    （PASS/FAIL/SKIP-幂等 + 置信度 + 断言 + 简短解释），run_launcher.ps1 重定向即写入 _run.log。
    """
    if assert_result is None:
        return
    if skipped:
        tag = "SKIP-幂等"
    else:
        tag = "PASS" if assert_result.passed else "FAIL"
    expl = (assert_result.explanation or "").replace("\n", " ").strip()
    if len(expl) > 120:
        expl = expl[:120] + "…"
    print(
        f"📋 断言[{tag}] conf={assert_result.confidence:.1f} | "
        f"{action[:30]} → {assert_result.assertion} ｜ {expl}"
    )


class AgentResult:
    """PhoneAgent 执行结果协议。"""

    def __init__(self, steps: int = 0) -> None:
        self.steps = steps


@dataclass
class DeviceFingerprint:
    """执行端设备指纹（方案 B 选分支用，仅取选分支需要的最小字段）。

    与 record_case.py 的 EnvironmentFingerprint 字段语义对齐（brand_os / chip），
    缺省一律 "unknown"，保证任意未知设备也能参与打分（恒可降级出非空步骤序列）。
    """
    brand_os: str = "unknown"   # XOS / HIOS / unknown
    chip: str = "unknown"       # MTK / 高通 / 展锐 / unknown


def select_branch(case: TestCase, fingerprint: DeviceFingerprint | Any) -> list[TestStep]:
    """按设备指纹从用例的平台分支中选取应执行的步骤序列（方案 B 核心）。

    打分规则（见 design.md「runner.py 扩展」）::

        brand_os 命中     -> +2
        chip 命中 / any   -> +1

    降级顺序：**精确(brand_os+chip) > 仅 brand_os > default_branch > 顶层 steps**。

    向后兼容（硬约束）：无 ``platform_branches`` 的单平台用例，对任意指纹恒返回
    顶层 ``case.steps``，与既有行为完全一致。

    恒返回**非空**步骤序列（只要用例本身顶层 steps 非空），不因平台缺失报 ERROR。

    Args:
        case: 测试用例（可能含 platform_branches / default_branch）。
        fingerprint: 当前设备指纹（含 brand_os / chip 属性）。

    Returns:
        应执行的 TestStep 列表。
    """
    branch = select_platform_branch(case, fingerprint)
    return (branch.steps or case.steps) if branch is not None else case.steps


def select_platform_branch(case: TestCase, fingerprint: DeviceFingerprint | Any):
    """Return the selected branch object, preserving legacy scoring and ties."""
    branches = getattr(case, "platform_branches", None) or []
    if not branches:
        return None

    fp_brand_os = getattr(fingerprint, "brand_os", "unknown")
    fp_chip = getattr(fingerprint, "chip", "unknown")

    scored: list[tuple[int, Any]] = []
    for branch in branches:
        match = getattr(branch, "match", None) or {}
        score = 0
        if match.get("brand_os") == fp_brand_os:
            score += 2
        if match.get("chip") in (fp_chip, "any", None):
            score += 1
        scored.append((score, branch))

    best_score, best = max(scored, key=lambda s: s[0])

    if best_score == 0:
        # 无任何匹配 → 降级到 default_branch，再兜底顶层 steps
        default_label = getattr(case, "default_branch", None)
        if default_label is not None:
            for branch in branches:
                if getattr(branch, "label", None) == default_label:
                    return branch
        return None

    return best



# ---------------------------------------------------------------------------
# ADB 直通快捷指令（@adb:xxx）
#
# 在 action 字段以 "@adb:" 开头时，runner 会绕开 PhoneAgent，
# 直接通过 adb shell input keyevent 完成操作，避免一次多模态推理开销。
# 首批支持 home/back，后续可扩展。
# ---------------------------------------------------------------------------
ADB_SHORTCUT_PREFIX = "@adb:"
CASE_REF_PREFIX = "@case:"

# ${SECRETS.namespace.field} 变量替换正则
_SECRETS_RE = re.compile(r"\$\{SECRETS\.([^.\}\s]+)\.([^\}\s]+)\}")

# keyevent 类直通：@adb:home / @adb:back / @adb:recent / @adb:volume_up / @adb:volume_down / @adb:volume_mute
# 物理按键（音量键）不是触摸事件，record_case 的 getevent 状态机抓不到，必须用 @adb 直通
# 由 runner 绕开录制与大模型直接 input keyevent 执行（project-rules §6）。
#
# @adb:recent —— 进最近任务（多任务）界面。
#   为什么必须直通：手势导航下进多任务要「从屏幕底部上滑**并停顿**」，
#   AI 视觉 Agent 的 swipe 抓不住"停顿"这个时序特征，实测两条用例都卡到超时
#   （373s / 293s，最后判 error），而截图显示始终停在桌面、压根没进多任务。
#   KEYCODE_APP_SWITCH 是系统级的 recent 键事件，与导航模式（手势/三键）无关，
#   确定性地打开多任务界面。
# @adb:wakeup —— 唤醒屏幕。**刻意用 KEYCODE_WAKEUP(224) 而不是 KEYCODE_POWER(26)**：
#   POWER 是开关语义，屏幕本来亮着时按它会把屏幕**关掉**，正好制造出想避免的黑屏；
#   WAKEUP 是幂等的"唤醒"，已亮屏时无副作用。用例里凡需确保亮屏一律用它。
#   实测背景见 TestRunner._wake_and_unlock 的 docstring（一条 AOD 用例熄屏后
#   连带 4 条用例黑屏/超时）。
_ADB_KEYEVENT_MAP = {
    "home": "KEYCODE_HOME",
    "back": "KEYCODE_BACK",
    "recent": "KEYCODE_APP_SWITCH",
    "wakeup": "KEYCODE_WAKEUP",
    "volume_up": "KEYCODE_VOLUME_UP",
    "volume_down": "KEYCODE_VOLUME_DOWN",
    "volume_mute": "KEYCODE_VOLUME_MUTE",
}

# settings 类直通：屏幕旋转、打开系统设置页等物理操作用 adb 命令代替人工
# 每个指令对应一组按顺序执行的 `adb [-s serial] shell ...` 参数列表。
# 旋转前先关闭自动旋转(accelerometer_rotation 0),再设置 user_rotation。
#   user_rotation: 0=竖屏 1=横屏(逆时针90) 2=反向竖屏 3=横屏(顺时针90)
# sound_settings: 用 `am start -a android.settings.SOUND_SETTINGS` 直通打开
#   持久的系统「声音设置」页面。音量键弹出的迷你音量面板 3~5s 自动消失,
#   撑不到下一步 AI 动作,故凡需在音量界面做后续操作的用例,改用本指令打开
#   持久声音设置页再操作(project-rules §6)。
# @adb:dismiss_popups —— 清掉刷机开机后的引导/教程弹窗。
#
# 背景：整机刷机 + 跳 OOBE 后，Launcher 等应用仍会弹首次使用引导（实测见过
# "How can I move icons in bulk?" + Skip/Next 的教程弹窗）。这类弹窗盖在桌面上，
# 会让后续所有步骤点空、断言判否 —— 属于典型的环境噪声导致的假失败。
#
# 关闭按钮文案按**优先级**匹配（越靠前越优先）：
#   1. 明确的"跳过/关闭"语义 —— 一定是关闭弹窗
#   2. "知道了/好的" —— 确认型关闭
#   3. "以后再说/暂不" —— 延后型关闭
# **刻意不含 "Next" / "下一步" / "继续"**：那是翻页而非关闭，点了会走进更多引导页。
# 也刻意不含 "允许/Allow"：权限弹窗不该被自动点掉（可能授出不该给的权限）。
# **刻意不含 "Allow" / "允许"**：那是运行时权限弹窗，自动点会授出不该给的权限。
# 但**条款同意类要收**（见 _MODAL_DISMISS_TEXTS_STRICT 的说明）：
# 它是"接受使用条款"而不是"授出系统权限"，不点则该功能完全不可用。
_POPUP_DISMISS_TEXTS = (
    # 跳过类（最安全，明确表示不看引导）
    "skip", "跳过", "跳過",
    # 关闭类。**刻意排在条款同意之前**：同一个条款弹窗上若同时有 × 和
    # "Agree And Continue"（实测 Emoji Keyboard 就是），优先点 × ——
    # 关闭弹窗不代表"用户接受了条款"，语义上比自动点同意保守得多。
    # 只有在没有关闭入口、不同意就没法继续时才退到下面的同意按钮。
    "close", "关闭", "關閉", "×", "✕",
    # 条款同意类（完整短语，不是裸 agree —— 见 _MODAL_DISMISS_TEXTS_STRICT）
    "agree and continue", "agree & continue", "agree and proceed",
    "同意并继续", "同意並繼續", "同意并使用", "同意并开始",
    # 确认知晓类
    "got it", "gotit", "知道了", "我知道了", "好的", "明白了", "ok", "确定", "確定",
    # 延后类
    "以后再说", "稍后", "暂不", "暫不", "not now", "later", "no thanks", "不用了",
    # 完成类（引导最后一页）
    "done", "finish", "完成", "开始使用", "開始使用", "start",
)

# 用例**执行途中**清理弹窗时用的收窄词表（归位时仍用全量 _POPUP_DISMISS_TEXTS）。
#
# 为什么必须分两级（2026-09-24 run cb1a5099 暴露的时机问题）：
# `SF-202608-784341-01`（下滑弹出输入法）失败的原因不是弹窗文案没收录，而是
# **归位时弹窗还不存在**。归位发生在 18:26:03（设备在桌面），而 Emoji Keyboard 的
# "Terms and Conditions" 弹窗是 18:27:10 下滑唤起输入法时才弹出来的 ——
# 输入法首次启动才弹条款，归位阶段压根没唤起过它。
# 于是需要在断言判否后补一次清理，那就得在**业务界面上**扫控件。
#
# 而全量表在业务界面上不安全：它含 `ok` / `start` / `done` / `好的` / `完成`
# 这类极常见的短词，全局搜索页、设置页里满屏都是可能命中的正常按钮
# （同类误触已踩过一次：`"ok" in "facebook"` 把桌面的 Facebook 图标当成弹窗按钮点开，
#  见 _label_matches_dismiss_keyword 的 docstring）。
# 本表只保留**语义上只可能出现在模态弹窗里**的词：跳过 / 关闭 / 条款同意 / 知晓 / 延后。
_MODAL_DISMISS_TEXTS_STRICT = (
    "skip", "跳过", "跳過",
    "close", "关闭", "關閉", "×", "✕",
    "agree and continue", "agree & continue", "agree and proceed",
    "同意并继续", "同意並繼續", "同意并使用", "同意并开始",
    "got it", "gotit", "知道了", "我知道了",
    "not now", "later", "以后再说", "稍后", "no thanks",
)
# 单次清理最多点几个弹窗（教程弹窗会连环出现，但也要防死循环）
_POPUP_MAX_ROUNDS = 3
# 两类 uiautomator dump 用**不同**的设备临时文件名，互不干扰，也便于测试精确区分
# "这次 dump 是为了找桌面空白点" 还是 "为了找弹窗关闭按钮"。
_POPUP_DUMP_REMOTE = "/sdcard/_popup_dump.xml"
_EDIT_MODE_DUMP_REMOTE = "/sdcard/_edit_mode_dump.xml"

_ADB_DISMISS_POPUP_KEYS = {"dismiss_popups", "dismiss_popup", "clear_popups"}

# 用例前归位时**不强杀**的前台应用（按包名子串匹配，全小写比对）。
#
# 背景（2026-09-23 run 3bb0a65e，Launcher 套件连废 5 条用例）：
# `SF-202608-310477-01`（a-z 抽屉搜索）在视觉兜底阶段误点启动了 Mobile Legends，
# 之后 5 分钟、5 条用例的截图全是游戏画面（带 GameSpace 性能浮层）。
# 期间归位反复发 `@adb:home` 都没能退出 —— 全屏游戏常用 immersive + 拦截 HOME 键，
# 光按 home 是按不掉的。用例 270809/826163/622605/310478 的 `@adb:edit_mode`
# 全在游戏界面上执行，裁判理由是"底部显示对话气泡 Follow my move. Let's set off!"。
#
# 所以归位要能 `am force-stop` 掉前台的残留应用。白名单只保留**杀了会破坏归位本身**的：
#   - launcher/桌面：杀了就没有桌面可归
#   - systemui：状态栏/导航栏会短暂消失，后续手势与截图都受影响
#   - android / 空包名：系统本身，不是"某个 app 占着前台"
#   - 输入法：杀了会影响后续所有 @adb:text 与文字输入用例
# **Settings 刻意不在白名单里**：归位时停在设置页是上一条用例的残留
# （实测 SF-202608-606686-01 就因为起点是 Settings 而判否），该清掉；
# 下一条用例需要它时会自己 `am start`。
_HOME_RESET_KEEP_ALIVE_HINTS = (
    "launcher",
    "systemui",
    "inputmethod",
    "adbkeyboard",
    "keyboard",
    "ime",
)

# 用例前归位时清理「最近任务」里的后台应用（`_clear_recent_apps`）。
#
# 背景（16306705AR100136 / Infinix X6878 实测）：只杀前台应用不够。上一条用例的
# teardown 已 `@adb:home` 回桌面后，前台是 launcher，`_force_stop_foreground_app`
# 什么都不杀；但 `dumpsys activity recents` 里还挂着 12 个后台 task，其中 Settings
# 停在 `Settings$DisplaySettingsActivity`。下一条用例点图标或 `am start` 时系统把
# 旧 task 拉回前台，落到的是**上一条用例留下的子页面**而不是首页 —— 用例里因此
# 手写了十几处 `am force-stop com.android.settings`（见 TranSettings/case.yaml 文件头
# 注释 A、framework_base/notification/cases_dnd.yaml）。
#
# 包名取 Task 块的 `mActivityComponent=pkg/cls` 或 `Visible recent tasks` 段的
# `realActivity={pkg/cls}`（实测本机型两段都有、realActivity 不在 Task 块内），
# **不取** Task 行的 `A=uid:affinity`：
# affinity 不一定是包名（实测 `com.android.settings.root`、
# `com.transsion.camera.app.CameraActivity`），拿它去 force-stop 是空操作。
_RECENT_TASK_LINE_RE = re.compile(r"^\s*\*\s*Recent #\d+:\s*Task\{")
_RECENT_TASK_INFO_LINE_RE = re.compile(r"^\s*\*\s*RecentTaskInfo #\d+:")
_RECENT_REAL_ACTIVITY_RE = re.compile(r"realActivity=\{([A-Za-z][\w.]*)/")
_RECENT_COMPONENT_RE = re.compile(r"^\s*mActivityComponent=([A-Za-z][\w.]*)/")
# 合法包名（防御：拼进单条 shell 命令前再校验一次，不合法的直接丢弃）
_PACKAGE_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*(\.[A-Za-z0-9_]+)+$")
# 清理 recents 时额外排除的包（全小写精确比对）。ADBKeyboard 已被
# `_HOME_RESET_KEEP_ALIVE_HINTS` 的子串覆盖，这里显式再列一次，防止白名单日后被收窄时漏掉。
_RECENTS_CLEAR_EXCLUDE_PACKAGES = frozenset({"com.android.adbkeyboard", "android"})
# 多个包合并成一次 `adb shell "am force-stop a; am force-stop b; ..."`，
# 单次总超时上限（秒）。实测 12 个包约 1~2s，留足余量但不让归位卡太久。
_RECENTS_CLEAR_TIMEOUT_SEC = 20
# 单次最多清理的包数（防御异常输出把命令行撑爆）
_RECENTS_CLEAR_MAX_PACKAGES = 40

# mCurrentFocus 指向通知栏/快捷设置面板时的窗口名（没有包名，force-stop 无从下手）。
#
# 实测这是 keyguard 显示中的典型表现：run 3bb0a65e 里 app-recent 的 15 条用例
# 全部死在 setup，`am start` 之后 `mCurrentFocus=Window{c7b00b1 u0 NotificationShade}`
# —— 焦点被它占着，目标 Activity 的焦点断言永远不成立。归位时用
# `cmd statusbar collapse` 收起即可。
_NOTIFICATION_SHADE_WINDOW_HINTS = ("notificationshade", "statusbar", "shadewindow")

# 「截图黑屏且唤醒解锁后仍黑」的步骤错误消息前缀。
#
# 这是**跨包契约**：插件 fangzhou_smoke_plugin.failure_classifier 靠它把该步归成
# platform_failure/black_screen（owner=lab），改动必须两边同步，否则黑屏会退回
# REASON_FRAMEWORK_ERROR 兜底、责任人指向模块研发 —— 而这明明是设备环境问题。
BLACK_SCREEN_UNRECOVERED_PREFIX = "BLACK_SCREEN_UNRECOVERED:"

# 坐标落点校验（replay_anchor）用的 dump 落地路径。与弹窗清理分开用不同文件名，
# 避免两者在同一步里交叉覆盖读到半截 XML。
_ANCHOR_DUMP_REMOTE = "/sdcard/_anchor_dump.xml"

# 自愈的最大位移（占屏幕对角线的比例）。超出就**不自愈**、退回用例原坐标。
#
# 为什么必须有这个上限：自愈的前提是"用例坐标大体可信、只是有小幅漂移"。当命中的
# 控件离用例坐标很远时，更可能是匹配到了同名的**无关控件**，此时跳过去点是比不自愈
# 更糟的结果 —— 真机踩过：桌面编辑态那一步 dump 恰好拿到了非编辑态的控件树，
# `text=Settings` 只命中桌面的 Settings **应用图标**（y≈955），于是从编辑栏入口
# (999,2472) 一路自愈到 (1021,955)，直接点开了系统设置 app，把整条用例带偏、
# 触发整例重试。退回原坐标最差也只是回到"没有锚点校验"的老行为，不会更差。
#
# 0.20 的依据（1208x2644 实测，对角线 2907px）：
#   风格行平移导致的正常自愈位移 151px = 5.2%  → 远低于阈值，照常自愈
#   上述误命中的位移           1517px = 52%   → 远高于阈值，拒绝自愈
_ANCHOR_HEAL_MAX_DIST_RATIO = 0.20

_ADB_SHELL_SEQUENCES = {
    "rotate_portrait": [
        ["settings", "put", "system", "accelerometer_rotation", "0"],
        ["settings", "put", "system", "user_rotation", "0"],
    ],
    "rotate_landscape": [
        ["settings", "put", "system", "accelerometer_rotation", "0"],
        ["settings", "put", "system", "user_rotation", "1"],
    ],
    "rotate_auto": [  # 恢复自动旋转
        ["settings", "put", "system", "accelerometer_rotation", "1"],
    ],
    "sound_settings": [  # 打开持久的系统「声音设置」页
        ["am", "start", "-a", "android.settings.SOUND_SETTINGS"],
    ],
    "settings": [  # 打开系统「设置」主页（绕开 AI Launch 应用名中英文不匹配）
        ["am", "start", "-a", "android.settings.SETTINGS"],
    ],
}

# 整机类直通：@adb:reboot（重启也是物理操作，用 adb 代替）
# 仅下发重启命令并等待设备回到 device 状态,不阻塞过久。
_ADB_REBOOT_KEYS = {"reboot"}

# 桌面编辑模式：@adb:edit_mode
# 长按桌面空白处进入编辑模式。AI 视觉 Agent 常把长按落在图标上(弹应用菜单),
# 或归一化中心点恰好压住图标行,导致进不了编辑模式。此处改为 adb 直通。
#
# 落点策略(从优到劣,自动降级):
#   1) 自动识别空白点(默认开启): 先 `uiautomator dump` 拿到当前界面所有控件
#      bounds,在候选网格里挑一个"不被任何控件覆盖、且离最近控件边缘最远"的点长按。
#      纯 adb、确定性强,能自动避开顶部"智能建议/AI Suggestions"卡片等组件。
#   2) 固定比例落点: dump 失败或没找到空白点时,回退到 (x 居中, y≈18%)。
#
# 可用环境变量覆盖(无需改代码):
#   AUTOGLM_EDIT_MODE_AUTO_BLANK   设为 0/false/no 关闭自动识别,直接用固定比例(默认开启)
#   AUTOGLM_EDIT_MODE_X_RATIO      固定/回退落点 x 占屏宽比例(默认 0.5)
#   AUTOGLM_EDIT_MODE_Y_RATIO      固定/回退落点 y 占屏高比例(默认 0.18)
#   AUTOGLM_EDIT_MODE_LONGPRESS_MS 长按时长毫秒(默认 800)
_ADB_EDIT_MODE_KEYS = {"edit_mode"}

# 就绪预检未通过时**可自动恢复**的分类（见 TestRunner._recover_device_readiness）。
# 这三类都是"设备健康、只是状态不对"，`_reset_to_home()`（唤醒解锁 + 回桌面 +
# 清弹窗）即可救回。
#
# DEVICE_OOBE 不在这里，但**有条件地**单独处理，见
# `_RECOVERABLE_READINESS_CLASSIFICATIONS` 下方的 `_is_stale_oobe_state`：
# 真·未走完 OOBE 的新机确实得靠刷机/跳 OOBE 流程，adb 层恢复不了；
# 但"已激活的设备被用例把 flag 改回 0"是另一回事，那种能且必须救。
_RECOVERABLE_READINESS_CLASSIFICATIONS = frozenset(
    {DEVICE_LOCKED, DEVICE_BLACK_SCREEN, DEVICE_NOT_HOME}
)

# DEVICE_OOBE 的**回写恢复**命令：把用户初始化标记复位成"已完成"。
#
# **为什么需要**（实测，2026-09-21 整机 daily 冒烟 CO9MDAYA17000004）：
# `app-oobe` 的用例为了测开机向导，setup 里显式把设备推回 OOBE：
#     settings put global device_provisioned 0
#     settings put secure user_setup_complete 0
#     settings put global setup_wizard_has_run 0
#     setprop persist.sys.oobe 1
# 而它的 teardown 只有 @adb:back / @adb:home，**从不回写这些 flag**
# （用例失败/超时时 teardown 更是压根执行不到）。后果：该套件跑完后，
# 同一轮里**剩余 34 个套件的预检全判 DEVICE_OOBE → 整套 SKIPPED**，
# 319 条用例只跑了 33 条、286 条被连带跳过，而平台侧还显示 PASS。
# 一个模块的未清理副作用不该有让整轮冒烟归零的能力。
#
# 命令与上面那几条一一对应（逆操作）。`persist.sys.oobe` 用 setprop 复位，
# 它是 persist 属性、不复位会跨重启一直生效。
_ADB_OOBE_RESTORE_COMMANDS = (
    ["shell", "settings", "put", "global", "device_provisioned", "1"],
    ["shell", "settings", "put", "secure", "user_setup_complete", "1"],
    ["shell", "settings", "put", "global", "setup_wizard_has_run", "1"],
    ["shell", "setprop", "persist.sys.oobe", "0"],
)


# 整套跳过时写进 CaseResult.skip_reason 的原因前缀/文案。
#
# **为什么必须写**：这三条路径原先构造 CaseResult 时都不带 skip_reason，报告里只剩
# "跳过"两个字，上层插件的 failure_classifier 也只能给出 "用例被跳过"。
# 实测 2026-09-21 整机冒烟 286 条被连带跳过时，靠报告查不出任何原因，
# 只能去翻 diagnostic_artifact.json 里的 device_readiness 字段才定位到。
#
# 前缀 `DEVICE_NOT_READY:` 供上层做归因判定（环境问题 → 未有效验证），
# 不要改动前缀字符串本身 —— 插件侧按它前缀匹配。
_SKIP_REASON_DEVICE_NOT_READY_PREFIX = "DEVICE_NOT_READY:"
_SKIP_REASON_DEVICE_LOST = "DEVICE_NOT_READY: 设备执行中掉线且重连失败，剩余用例未执行"
_SKIP_REASON_SUITE_SETUP_FAILED = "DEVICE_NOT_READY: 套件 setup 失败，本套件用例未执行"
# 套件级适用性门（suite.precondition）不成立 → 整套不适用于当前设备。
# **刻意不带 `DEVICE_NOT_READY:` 前缀**：设备本身是好的，只是这套用例不该在它上面跑，
# 归成环境问题会计入"未有效验证"、把真正的设备故障淹掉（见 models.TestSuite.precondition）。
# 文案与 case 级 `_run_precondition` 保持同一套说法，便于报告里对照。
_SKIP_REASON_SUITE_PRECONDITION_PREFIX = "套件前置条件不满足"
_SKIP_REASON_RUN_STOPPED = "执行被主动停止，剩余用例未执行"


# ---------------------------------------------------------------------------
# 设备卡死止损（freeze guard）
#
# 实测（TECNO LK7k 044，2026-10 电源套件 515470 → 515471）：用例停在锁屏，下一条归位的
# WAKEUP + `wm dismiss-keyguard` 与锁屏 10s 超时灭屏撞在同一秒，SystemUI 留下
# AodShowing=true、WM 一直持有 "keyguard" sleep token。之后画面是黑屏 + 状态栏，
# `input keyevent 82` 卡到超时，只有重启能恢复；同套件后续 10 条全部失败（含 1 条误拦入库）。
# 判定见 device_readiness.detect_frozen；每条用例归位后读一次 `dumpsys window displays`
# （X6878 实测约 0.26s），只有焦点为空且 sleep token 非空时才再读 dumpsys power。
# ---------------------------------------------------------------------------
_FREEZE_GUARD_ENV = "AUTOGLM_FREEZE_GUARD"
_FREEZE_GUARD_REBOOT_ENV = "AUTOGLM_FREEZE_GUARD_REBOOT"
_FREEZE_PROBE_TIMEOUT_SEC = 8
# 首次命中后隔多久复读确认：窗口切换瞬间焦点也会短暂为空，卡死是持续态。
_FREEZE_CONFIRM_DELAY_SEC = 2.0
# 现场采集：(文件名, adb 参数)。每条都单独限时、失败只记录不抛；
# /data/anr 非 root 通常无权限，失败输出本身就是证据（说明拿不到 ANR trace）。
_FREEZE_EVIDENCE_COMMANDS: tuple[tuple[str, list[str]], ...] = (
    ("dumpsys_window.txt", ["shell", "dumpsys window; true"]),
    ("dumpsys_activity_activities.txt", ["shell", "dumpsys activity activities; true"]),
    ("dumpsys_power.txt", ["shell", "dumpsys power; true"]),
    ("dumpsys_input.txt", ["shell", "dumpsys input; true"]),
    ("logcat_events.txt", ["logcat", "-b", "events", "-d"]),
    ("logcat_crash.txt", ["logcat", "-b", "crash", "-d"]),
    ("ls_data_anr.txt", ["shell", "ls -l /data/anr 2>&1; true"]),
)
_FREEZE_EVIDENCE_CMD_TIMEOUT_SEC = 20
_FREEZE_REBOOT_TIMEOUT_SEC = 180
_SKIP_REASON_DEVICE_FROZEN = (
    "DEVICE_NOT_READY: 设备卡死（keyguard sleep token 泄漏，无焦点窗口），"
    "{detail}，本套件剩余用例未执行"
)
# 恢复动作之后探测「读不到」（adb 不可见 / dumpsys 无响应）不能再写成"仍卡死"：
# X6766 实测 reboot 后手机约 50s 进桌面，但 USB 16 分钟未重新枚举，旧文案却写
# "重启后未恢复"，让人以为是系统卡死、去查 ROM，实际要做的是拔插 USB。
_SKIP_REASON_FREEZE_REBOOT_ADB_LOST = (
    "DEVICE_NOT_READY: 卡死后整机重启，设备未重新连上 adb（USB 未回连），本套件剩余用例未执行"
)
_SKIP_REASON_FREEZE_UNRESPONSIVE = (
    "DEVICE_NOT_READY: 设备卡死后做 sleep-wake，设备无响应（读不到窗口状态，可能掉线），"
    "未启用重启，本套件剩余用例未执行"
)
# 事件 recovery_result 取值（写进 diagnostic_artifact extra.freeze_guard；字段名避开 token，会被脱敏）
_FREEZE_RESULT_SLEEP_WAKE = "recovered_sleep_wake"
_FREEZE_RESULT_REBOOT = "recovered_reboot"
_FREEZE_RESULT_REBOOT_ADB_LOST = "reboot_adb_lost"
_FREEZE_RESULT_STILL_FROZEN_AFTER_REBOOT = "still_frozen_after_reboot"
_FREEZE_RESULT_STILL_FROZEN_NO_REBOOT = "still_frozen_no_reboot"
_FREEZE_RESULT_UNRESPONSIVE_NO_REBOOT = "unresponsive_no_reboot"


class DeviceFrozenError(Exception):
    """归位后检测到设备卡死且恢复失败：当前用例与本套件剩余用例不再执行。

    只在 runner 内部流转（run_case → run_suite），run_suite 把它转成带
    `DEVICE_NOT_READY:` 前缀的 SKIPPED，插件按前缀归 platform_failure。
    """

    def __init__(self, skip_reason: str) -> None:
        super().__init__(skip_reason)
        self.skip_reason = skip_reason


def _freeze_skip_reason(event: dict[str, Any]) -> str:
    """按恢复结论（event["recovery_result"]）给出停跑文案，都带 DEVICE_NOT_READY: 前缀。"""
    result = event.get("recovery_result")
    if result == _FREEZE_RESULT_REBOOT_ADB_LOST:
        return _SKIP_REASON_FREEZE_REBOOT_ADB_LOST
    if result == _FREEZE_RESULT_UNRESPONSIVE_NO_REBOOT:
        return _SKIP_REASON_FREEZE_UNRESPONSIVE
    if result == _FREEZE_RESULT_STILL_FROZEN_AFTER_REBOOT:
        return _SKIP_REASON_DEVICE_FROZEN.format(detail="sleep-wake + 重启后仍卡死")
    return _SKIP_REASON_DEVICE_FROZEN.format(detail="sleep-wake 后未恢复（未启用重启）")


# 本进程内**曾观察到已激活**（device_provisioned=1 且 user_setup_complete=1）的设备序列号。
#
# 这是区分"真·新机"与"被用例改坏"的**最可靠证据**：同一轮冒烟里先看到设备已激活、
# 后面又变成未激活，只可能是执行过程中被写回去的 —— 真新机不可能反向变化。
#
# **为什么必须是进程级而不是 TestRunner 实例级**：插件对**每个套件新建一个 TestRunner**
# （见 plugin.py 的套件循环里 build_runner），实例级状态跨不过套件边界，
# 而这个判定恰恰需要"上一个套件时设备还是好的"这个跨套件事实。
# 按 serial 归集，避免同机多设备并行时互相串。
_PROVISIONED_OBSERVED: set = set()


def _note_provisioned_state(device_id: Any, result: Any) -> None:
    """记录"这台设备本轮曾被观察到已激活"。无 serial 或字段缺失时什么都不做。"""
    serial = str(device_id or "").strip()
    if not serial:
        return
    provisioned = str(getattr(result, "device_provisioned", "") or "").strip()
    user_setup = str(getattr(result, "user_setup_complete", "") or "").strip()
    if provisioned == "1" and user_setup == "1":
        _PROVISIONED_OBSERVED.add(serial)


def _is_stale_oobe_state(result: Any, device_id: Any = None) -> bool:
    """判断 DEVICE_OOBE 是否属于"已激活设备被改坏 flag"（可回写恢复）。

    两种 DEVICE_OOBE 必须分开，否则要么救不了、要么把真新机搞得更糟：

    | 场景 | 现象 | 该怎么办 |
    |------|------|---------|
    | **真·未走完 OOBE**（刚刷机） | 从未观察到已激活，前台也不是桌面 | **不碰**，交刷机/跳 OOBE 流程 |
    | **flag 被用例改坏** | 本轮曾见它已激活，或已开机完成且停在桌面 | 回写 flag 即可救回 |

    满足 `boot_completed=1` 后，下面**任一**条成立即判定为"被改坏"：

    1. **本轮曾观察到该设备已激活**（`_PROVISIONED_OBSERVED`）—— 最强证据，
       已激活不可能自己变回未激活；
    2. 前台是**桌面** —— 正常 OOBE 态到不了桌面。

    **为什么不能只看第 2 条**（2026-09-23 实测踩到）：设备被 `app-oobe` 改坏后
    前台停在 `com.transsion.personalization/.homepage.PersonalizationHome`，
    既不是桌面也不是向导页，`is_home_foreground=False` → 只看前台就判不出来，
    自愈不触发、后续 34 个套件照旧整套跳过。而同一轮里 `OOBE` 套件自己的预检
    明明是 `DEVICE_READY (provisioned=1 setup=1)` —— 那个事实才是可靠依据。

    证据都不足时保守返回 False：宁可不动手，也不能把真新机的初始化流程跳过去。
    """
    if getattr(result, "classification", "") != DEVICE_OOBE:
        return False
    if str(getattr(result, "boot_completed", "") or "").strip() != "1":
        return False
    serial = str(device_id or "").strip()
    if serial and serial in _PROVISIONED_OBSERVED:
        return True
    return getattr(result, "is_home_foreground", None) is True

# 手势导航「底部上滑回桌面」：@adb:swipe_up_home
# 为什么必须 adb 直通：手势导航的上滑必须从屏幕**最下沿**起手(实测起点须落在屏高
# 99% 以内),AI 视觉 Agent 把"屏幕底部"理解成偏上的位置时滑动完全无效;更糟的是
# Agent 发现滑不动会**自作主张改用 Back 键**代替,然后报告"任务完成"——断言"已回到
# 桌面"照样 PASS,但上滑手势一次都没被验证(假绿)。
#
# 为什么用 adb 仍算真验手势：`input swipe` 在驱动层注入真实触摸事件序列,
# SystemUI 的手势识别器与真手指走同一条判定路径,不是绕过手势、而是稳定地触发它。
#
# 可用环境变量覆盖(无需改代码):
#   AUTOGLM_SWIPE_UP_HOME_START_Y_RATIO  起点 y 占屏高比例(默认 0.995,须紧贴下沿)
#   AUTOGLM_SWIPE_UP_HOME_END_Y_RATIO    终点 y 占屏高比例(默认 0.45)
#   AUTOGLM_SWIPE_UP_HOME_DURATION_MS    滑动时长毫秒(默认 200)
_ADB_SWIPE_UP_HOME_KEYS = {"swipe_up_home", "gesture_home", "swipe_home"}
# 起点纵向位置占屏高比例：必须紧贴屏幕最下沿,否则系统不识别为导航手势
_SWIPE_UP_HOME_START_Y_RATIO = 0.995
# 终点纵向位置占屏高比例：滑到屏幕中部即可触发回桌面
_SWIPE_UP_HOME_END_Y_RATIO = 0.45
# 滑动时长(毫秒)：过慢会被识别成"上滑进多任务",200ms 实测稳定回桌面
_SWIPE_UP_HOME_DURATION_MS = 200
# 手势动画+Launcher 重绘的稳定等待(秒)
_SWIPE_UP_HOME_SETTLE_SEC = 1.5

# 文本输入：@adb:text <内容>
# 向**当前已聚焦**的输入框注入文本。前一步需先点开/聚焦输入框(可用 replay_ratio 锁坐标)。
#
# 为什么需要直通：搜索类步骤交给 AI 视觉 Agent 时,它要先认出输入框、再决定 Type 内容,
# 一次交互至少烧掉一轮推理(实测 4~8s);而"往聚焦框里打一串固定文字"是完全确定的操作,
# 没有任何需要视觉判断的地方。Launcher 小部件面板搜索、应用搜索等场景都用得上。
#
# 三个刻意的限制(都是为了避免**静默失败** —— 打不进去但不报错,最难排查):
#   1) 只收 ASCII：Android 原生 `input text` 走的是 KeyCharacterMap,打不了中文等
#      多字节字符(会静默输入空串)。需要中文请装 ADBKeyboard 或退回 AI 自然语言步骤。
#   2) 拒绝单引号：内容会用单引号包给设备端 shell,内含单引号会破坏引号配对。
#   3) 空格转 `%s`：`input text` 的既定约定(AOSP Input.java 把 %s 还原成空格);
#      不转的话 adb 拼命令时空格会把内容截断成多个参数,只有第一段被输入。
_ADB_TEXT_KEYS = {"text", "input_text", "type"}
# 输入后等输入法/结果列表刷新的稳定时间(毫秒)。搜索框联动结果列表需要一点时间,
# 立刻截图会拍到还没刷新的旧列表。用毫秒+_env_int 而非秒+_env_float：
# _env_float 只接受 (0,1) 开区间,拿它兜 1.5s 这类值会让环境变量覆盖被静默拒掉。
# 可用 AUTOGLM_INPUT_TEXT_SETTLE_MS 覆盖。
_INPUT_TEXT_SETTLE_MS = 1500

# 冷启动应用：@adb:launch <package> / @adb:launch action=<intent.action>
#
# 为什么需要直通：
#   1) "在桌面点击设置图标"交给 AI 时偶发找错应用（同名/相似图标），概率低但会让整条用例跑偏；
#   2) 应用若还在后台，点图标会回到上一条用例留下的子页面而非首页 —— 这里先 force-stop
#      再启动，保证每次都是冷启动落在入口页；
#   3) `action=` 形式让研发不必知道包名（如 android.settings.SOUND_SETTINGS），
#      包名由设备侧 `cmd package resolve-activity` 解析。
# 启动后轮询 mCurrentFocus 直到焦点属于目标包，不成立则该步 ERROR —— 不让"启动了个
# 寂寞"静默流到断言里才暴露。
_ADB_LAUNCH_KEYS = {"launch"}
# 焦点轮询间隔（秒）
_LAUNCH_FOCUS_POLL_SEC = 0.5
# 焦点落到目标包后的稳定等待（毫秒）：冷启动有闪屏/首帧重绘，立刻截图会拍到半成品
# （cases_dnd.yaml 里 `am start -W ...; sleep 3` 就是同一个教训）。
# 用毫秒+_env_int，理由同 _INPUT_TEXT_SETTLE_MS。可用 AUTOGLM_LAUNCH_SETTLE_MS 覆盖。
_LAUNCH_SETTLE_MS = 1500
# intent action 合法字符（拼进 shell 前校验，防注入）
_INTENT_ACTION_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*(\.[A-Za-z0-9_]+)+$")
# resolve-activity --brief 输出的组件行：pkg/cls（cls 可能是 .Short 或带 $ 的内部类）
_COMPONENT_RE = re.compile(r"^([A-Za-z][\w.]*)/([\w.$]+)$")

# 长按时长(毫秒),需明显大于系统长按阈值(通常 ~400ms)
_EDIT_MODE_LONGPRESS_MS = 800
# 固定/回退落点的纵向位置占屏幕高度比例(顶部空白带,避开应用图标)
_EDIT_MODE_Y_RATIO = 0.18
# 固定/回退落点的横向位置占屏幕宽度比例(居中)
_EDIT_MODE_X_RATIO = 0.5
# 自动找空白点的搜索范围(占屏比例): 避开顶部状态栏与底部 dock/手势条
_EDIT_MODE_SEARCH_X_RATIOS = (0.5, 0.3, 0.7, 0.4, 0.6, 0.2, 0.8)
_EDIT_MODE_SEARCH_Y_RATIOS = (
    0.30, 0.35, 0.40, 0.45, 0.50, 0.55, 0.60, 0.65,
    0.26, 0.22, 0.18, 0.15,
)
# 候选空白点离最近控件边缘的最小间距(像素),小于此值视为太贴边、不安全
_EDIT_MODE_MIN_CLEARANCE = 40
# 解析 bounds 时,面积超过全屏该比例的控件视为容器,不计入遮挡
_EDIT_MODE_CONTAINER_AREA_RATIO = 0.6


def _env_float(name: str, default: float) -> float:
    """读取环境变量并解析为 (0,1) 区间的比例值。非法/越界时回退默认。"""
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        val = float(raw)
    except (TypeError, ValueError):
        logger.warning("环境变量 %s=%r 非法(非数字)，回退默认 %s", name, raw, default)
        return default
    if not 0.0 < val < 1.0:
        logger.warning("环境变量 %s=%r 越界(应在 0~1 开区间)，回退默认 %s", name, raw, default)
        return default
    return val


def _env_int(name: str, default: int) -> int:
    """读取环境变量并解析为正整数。非法/非正时回退默认。"""
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        val = int(raw)
    except (TypeError, ValueError):
        logger.warning("环境变量 %s=%r 非法(非整数)，回退默认 %s", name, raw, default)
        return default
    if val <= 0:
        logger.warning("环境变量 %s=%r 越界(应为正整数)，回退默认 %s", name, raw, default)
        return default
    return val


def _timeout_step_count(exc: BaseException) -> int | None:
    """取步骤超时异常诊断里的 Agent 已执行轮数；无诊断/非整数返回 None。"""
    diag = getattr(exc, "diagnostic", None)
    if not isinstance(diag, dict):
        return None
    sc = diag.get("step_count")
    if isinstance(sc, bool) or not isinstance(sc, int):
        return None
    return sc


# 用例级重试原因（写入 CaseResult.retry_records[].retry_reason）
RETRY_REASON_PROGRESSED_TIMEOUT = "progressed_step_timeout"   # Agent 有进展但没收敛
RETRY_REASON_STALLED_TIMEOUT = "stalled_step_timeout"         # 疑似卡在模型（step_count<=1/未知）
RETRY_REASON_CASE_TIMEOUT = "case_timeout"                    # 用例总超时


def _describe_black_screen_failure(diagnosis: dict[str, Any]) -> str:
    """拼「黑屏未恢复」的步骤错误消息。

    把判定依据一起写进去（亮度、亮屏/可交互状态、连续相同帧数）：只说"黑屏"的话，
    看报告的人分不清是**屏幕真灭了**（screen_on=False，八成是 screen_off_timeout
    被改小）、还是**亮着但 screencap 抓不到画面**（screen_on=True，那是截图链路
    或 HWC 的问题）—— 这两者的处理方式完全不同。
    """
    screen_on = diagnosis.get("screen_on")
    interactive = diagnosis.get("interactive")
    if screen_on is False:
        cause = "屏幕已熄灭（唤醒未生效）"
    elif screen_on is True:
        cause = "屏幕亮着但截图仍全黑（疑似截图链路/合成层问题）"
    else:
        cause = "屏幕状态未知"
    return (
        f"{BLACK_SCREEN_UNRECOVERED_PREFIX} 截图全黑且唤醒解锁后重拍仍全黑，{cause}；"
        f"本步未取得有效验证（avg_luma={diagnosis.get('avg_luma')}, "
        f"screen_on={screen_on}, interactive={interactive}, "
        f"连续相同帧={diagnosis.get('consecutive_identical_frames')}）"
    )


def _env_bool(name: str, default: bool) -> bool:
    """读取环境变量并解析为布尔。空/未设置回退默认；0/false/no/off 为 False。"""
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() not in ("0", "false", "no", "off")


_HOOK_SESSION_WARNED: set[str] = set()
_HOOK_ONCE_LOCK = threading.Lock()
_JUDGE_IS_AGENT_LOGGED: list[bool] = [False]


def _warn_hook_session_failure(exc: Exception) -> None:
    """Agent 旁路会话创建失败：进程内按异常类型去重告警一次。"""
    key = type(exc).__name__
    with _HOOK_ONCE_LOCK:
        if key in _HOOK_SESSION_WARNED:
            return
        _HOOK_SESSION_WARNED.add(key)
    logger.warning("Agent 旁路会话创建失败，本步按未启用 Tap Guard/早停执行: %s: %s", key, exc)


def _instance_attr(obj: Any, name: str) -> Any:
    """只读实例 __dict__ 中的属性（不触发 MagicMock 自动生成子属性）。"""
    try:
        return vars(obj).get(name)
    except TypeError:
        return None


def _note_judge_is_agent_model_once() -> None:
    with _HOOK_ONCE_LOCK:
        if _JUDGE_IS_AGENT_LOGGED[0]:
            return
        _JUDGE_IS_AGENT_LOGGED[0] = True
    logger.info("断言裁判与执行模型为同一 client，不做视觉早停探测（避免挤占执行模型配额）")


# mCurrentFocus 行里的包名，形如:
#   mCurrentFocus=Window{56df3a4 u0 com.transsion.launcher3/com.android...QuickstepLauncher}
_FOCUS_PACKAGE_RE = re.compile(r"mCurrentFocus=Window\{[^}]*?\s([A-Za-z][\w.]*)/")

# 超小模式（Mini Mode）残留检测与复位。
#
# 真机实测（Infinix X6878，20261123）：超小模式**不改显示密度**——`wm density` 在标准/超小
# 下输出完全一致（Physical 480、无 Override）；它只在 Settings 里把
# `system display_density_mode` 置 2，并让白名单应用按 240dpi / sw805dp 起（Settings 变双栏）。
# 因此 `wm density reset` 复位不了。该键只是持久化标记：运行中改它不会触发系统重算，
# 只有 Settings「显示大小」页的切换（TranWindowManager.switchMode）或「标记=1 + 重启」能让模式真正恢复。
_DISPLAY_MODE_NAMESPACE = "system"
_DISPLAY_MODE_KEY = "display_density_mode"
_DISPLAY_MODE_MINI = "2"
_DISPLAY_MODE_STANDARD = "1"
# 页面文案只有中英文（用户确认不会出现其它语言）；按整句相等匹配，避免「标准模式下，……」
# 这类摘要文案里含"标准模式"被误点。
_DISPLAY_SIZE_LABELS = ("display size", "显示大小")
_STANDARD_MODE_LABELS = ("standard mode", "标准模式")
_DISPLAY_RESET_DUMP_REMOTE = "/sdcard/_display_reset_dump.xml"
# 找"显示大小"/"标准模式"入口的最多轮数（每轮：dump → 命中就点，否则上滑一屏）
_DISPLAY_RESET_MAX_ROUNDS = 5
_ADB_RESET_DISPLAY_KEYS = {"reset_display", "reset_display_mode", "reset_mini_mode"}


def _is_keep_alive_package(package: str) -> bool:
    """归位时不能杀的包（桌面/SystemUI/输入法），见 _HOME_RESET_KEEP_ALIVE_HINTS。"""
    low = (package or "").lower()
    return any(hint in low for hint in _HOME_RESET_KEEP_ALIVE_HINTS)


def _parse_recent_task_packages(text: str) -> list[str]:
    """从 `dumpsys activity recents` 输出解析后台 task 的包名（保序去重）。

    两种块都认（16306705AR100136 / Android 实测两段都有，旧版本只有前一段）：
      1. `* Recent #N: Task{...}` 块：取 `mActivityComponent=pkg/cls`，
         或（旧格式）块内的 `realActivity={pkg/cls}`；Task 行带 `type=home` 的整块跳过。
      2. `Visible recent tasks` 段的 `* RecentTaskInfo #N:` 块：取 `realActivity={pkg/cls}`，
         块内 `activityType=home` 的跳过。
    每块只取第一个命中。**不读 Task 行的 `A=uid:affinity`** —— affinity 不一定是包名
    （实测 `com.android.settings.root`）。
    """
    candidates: list[tuple[str, bool]] = []  # (包名, 是否 home 块)
    in_block = False
    block_pkg = ""
    block_home = False

    def flush() -> None:
        if in_block and block_pkg:
            candidates.append((block_pkg, block_home))

    for line in (text or "").splitlines():
        if _RECENT_TASK_LINE_RE.match(line) or _RECENT_TASK_INFO_LINE_RE.match(line):
            flush()
            in_block = True
            block_pkg = ""
            block_home = "type=home" in line
            continue
        if "Visible recent tasks" in line:
            flush()
            in_block, block_pkg, block_home = False, "", False
            continue
        if not in_block:
            continue
        if "activityType=home" in line:
            block_home = True
        if block_pkg:
            continue
        match = _RECENT_COMPONENT_RE.search(line) or _RECENT_REAL_ACTIVITY_RE.search(line)
        if match:
            block_pkg = match.group(1)
    flush()

    packages: list[str] = []
    for pkg, is_home in candidates:
        if not is_home and pkg not in packages:
            packages.append(pkg)
    return packages


class PhoneAgent(Protocol):
    """PhoneAgent 协议 — 任何提供 run/reset 方法的对象均可使用。"""

    def run(self, action: str) -> AgentResult: ...

    def reset(self) -> None: ...


class TestRunner:
    __test__ = False
    """测试执行引擎，协调用例加载、执行和报告。"""

    def __init__(
        self,
        config: RunnerConfig,
        agent: Any | None = None,
        assertion_checker: AssertionChecker | None = None,
        screenshot_manager: ScreenshotManager | None = None,
        screen_record_manager: ScreenRecordManager | None = None,
        device_readiness_checker: DeviceReadinessChecker | None = None,
        api_probe: APIProbe | None = None,
        screenshot_diagnostics: ScreenshotDiagnostics | None = None,
        telemetry: AgentTelemetry | None = None,
        artifact_syncer: Any | None = None,
        spd_feature_gate: SpdFeatureGate | None = None,
    ) -> None:
        self.config = config
        self.agent = agent
        self.assertion_checker = assertion_checker
        # @luma: 相对比较的基准来源；每条用例开始时清空，避免跨用例串基准
        self.luma_tracker = luma_assertion.LumaTracker()
        self.screenshot_manager = screenshot_manager or ScreenshotManager(
            output_dir=config.output_dir,
            device_id=config.device_id,
        )
        self.screen_record_manager = screen_record_manager or ScreenRecordManager(
            output_dir=config.output_dir,
            device_id=config.device_id,
            retention=RecordRetention(config.record_retention),
            enabled=(config.record_retention != "none"),
        )
        # ---- 诊断能力（全部 opt-in；未启用/未注入时行为与既有完全一致）----
        # 设备就绪只读预检（需求 15）
        self.device_readiness_checker = device_readiness_checker
        if self.device_readiness_checker is None and config.device_readiness_check:
            self.device_readiness_checker = DeviceReadinessChecker(device_id=config.device_id)
        # 模型 API 预检（需求 17）
        self.api_probe = api_probe
        if self.api_probe is None and config.api_probe_enabled:
            self.api_probe = APIProbe(
                api_key=config.api_key,
                base_url=config.api_base_url,
                model_name=config.api_model_name,
            )
        # 截图质量诊断（需求 16）
        self.screenshot_diagnostics = screenshot_diagnostics
        if self.screenshot_diagnostics is None and config.screenshot_diagnostics_enabled:
            # 注入「唤醒解锁后重拍」回调：诊断器判近黑时会调它。
            # 不注入的话 _maybe_recapture 直接 return，黑屏永远得不到恢复
            # （run 3bb0a65e 就是这样，61 张全黑图 recaptured 全是 false）。
            self.screenshot_diagnostics = ScreenshotDiagnostics(
                recapture=self._recapture_after_wake
            )
        # 最近一次黑屏恢复截图（供步骤把它的路径也记进 screenshots）。
        # 每步开始前清空，避免上一步的恢复图被误记到本步。
        self._last_recovery_shot: Any | None = None
        # PhoneAgent 可观测性遥测（需求 17.10-17.12, 18）
        self.telemetry = telemetry or AgentTelemetry()
        # 诊断产物 NAS 同步回调（需求 19.6，可选）
        self.artifact_syncer = artifact_syncer
        # SPD 门控延迟创建：没有用例声明 required_spd_features 时不读设备、不读配置、
        # 不访问 SPD。注入 fake gate 可让单测完全脱离网络。
        self.spd_feature_gate = spd_feature_gate
        # API 预检结果（缓存一次，供 artifact + 首步门禁复用）
        self._api_probe_result: Any | None = None
        # 首个自然语言步骤是否已做过 API 预检
        self._api_probed = False
        # API 预检失败后是否阻断后续自然语言步骤
        self._api_blocked = False
        # 设备就绪预检结果（供 artifact）
        self._device_readiness_result: Any | None = None
        # 本套件内的设备卡死事件（供 artifact.extra["freeze_guard"]），run_suite 开头清空
        self._freeze_guard_events: list[dict[str, Any]] = []
        # @case: 用例注册表 {case_id: TestCase}，由 run_suite 加载后填充
        self._case_registry: dict[str, TestCase] = {}
        self._case_registry_ambiguous: set[str] = set()
        self._case_registry_by_index: dict[int, TestCase] = {}
        self._case_instance_meta: dict[int, tuple[str, int | None]] = {}
        # ${SECRETS.x.y} 变量字典，延迟加载
        self._secrets: dict[str, Any] | None = None
        # 当前套件所在目录（用于查找 credentials.yaml）
        self._suite_dir: str = ""
        # ---- Agent 执行旁路（Tap Guard / Early Stop）与失败现场证据 ----
        # 当前步骤的 Agent 旁路会话（_execute_step 包装层保存/恢复，@case: 嵌套安全）
        self._agent_hook_session: agent_hooks.AgentHookSession | None = None
        # 当前用例的 crash/ANR 证据上下文与结果（FEAT-002 填充；None 时相关登记空转）
        self._crash_ctx: Any | None = None
        self._crash_evidence: dict[str, Any] | None = None
        # 设备端临时文件序号（Tap Guard dump / 早停探测截图共用，只含数字）
        self._hook_seq = itertools.count(1)

    # ---------------------------------------------------------------------------
    # 凭证变量替换
    # ---------------------------------------------------------------------------

    def _load_secrets(self) -> dict[str, Any]:
        """加载 .secrets/credentials.yaml，按 accounts 命名空间展平。

        查找顺序（取第一个存在的）：
          1. 套件文件同目录的 .secrets/credentials.yaml
          2. 向上逐级查找，直到文件系统根目录
        """
        import yaml  # 本地导入，避免无 yaml 时影响基础路径

        search_dir = self._suite_dir or os.getcwd()
        candidate = search_dir
        for _ in range(20):  # 最多向上 20 级
            path = os.path.join(candidate, ".secrets", "credentials.yaml")
            if os.path.isfile(path):
                with open(path, encoding="utf-8") as f:
                    data = yaml.safe_load(f) or {}
                accounts: dict = data.get("accounts", {})
                logger.info("已加载凭证文件: %s", path)
                return accounts
            parent = os.path.dirname(candidate)
            if parent == candidate:
                break
            candidate = parent
        logger.warning("未找到 .secrets/credentials.yaml，${SECRETS.*} 变量将保持原样")
        return {}

    def _resolve_text(self, text: str) -> str:
        """把 text 中的 ${SECRETS.namespace.field} 替换为凭证实际值。"""
        if "${SECRETS." not in text:
            return text
        if self._secrets is None:
            self._secrets = self._load_secrets()

        def _sub(m: re.Match) -> str:
            ns, field = m.group(1), m.group(2)
            val = (self._secrets or {}).get(ns, {}).get(field)
            if val is None:
                logger.warning("凭证变量未找到: ${SECRETS.%s.%s}", ns, field)
                return m.group(0)
            return str(val)

        return _SECRETS_RE.sub(_sub, text)

    def _resolve_step(self, step: TestStep) -> TestStep:
        """返回 action/assertion 已替换凭证变量的步骤副本（不修改原对象）。"""
        new_action = self._resolve_text(step.action)
        new_assertion = self._resolve_text(step.assertion) if step.assertion else step.assertion
        if new_action is step.action and new_assertion is step.assertion:
            return step
        return replace(step, action=new_action, assertion=new_assertion)

    # ---------------------------------------------------------------------------
    # @case: 子用例内联执行
    # ---------------------------------------------------------------------------

    def _run_case_ref(self, action: str, timeout: int) -> list[StepResult]:
        """内联执行 @case:<case_id> 引用的子用例 steps（不执行其 setup/teardown）。

        返回各步骤结果列表；任一步骤 FAILED/ERROR 时终止后续步骤。
        """
        case_id = action[len(CASE_REF_PREFIX):].strip()
        if case_id in self._case_registry_ambiguous:
            raise ValueError(
                f"@case: 引用的用例 {case_id!r} 存在重复 ID，引用有歧义；"
                "请改为唯一 ID 后再执行。"
            )
        sub_case = self._case_registry.get(case_id)
        if sub_case is None:
            raise ValueError(
                f"@case: 引用的用例 {case_id!r} 未在当前套件中找到，"
                f"请确认 cases.yaml 已包含该用例 id。"
            )
        results: list[StepResult] = []
        for step in sub_case.steps:
            step = self._resolve_step(step)
            result = self._execute_step(step, exec_mode=sub_case.exec_mode)
            results.append(result)
            if result.status in (StepStatus.FAILED, StepStatus.ERROR):
                break
        return results

    # Maximum number of ADB reconnection attempts
    MAX_RECONNECT_ATTEMPTS = 3

    def _reconnect_device(self) -> bool:
        """Attempt to re-establish ADB device connection.

        Tries up to MAX_RECONNECT_ATTEMPTS times using ``adb reconnect``
        (or ``adb connect <device_id>`` when a device id is configured).

        Returns:
            True if reconnection succeeds, False otherwise.
        """
        for attempt in range(1, self.MAX_RECONNECT_ATTEMPTS + 1):
            logger.info(
                "ADB 重连尝试 %d/%d", attempt, self.MAX_RECONNECT_ATTEMPTS
            )
            try:
                if self.config.device_id:
                    cmd = ["adb", "-s", self.config.device_id, "reconnect"]
                else:
                    cmd = ["adb", "reconnect"]

                subprocess.run(
                    cmd,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=30,
                )

                # Verify the device is back by running a simple command
                verify_cmd = ["adb"]
                if self.config.device_id:
                    verify_cmd.extend(["-s", self.config.device_id])
                verify_cmd.extend(["shell", "echo", "ok"])

                verify = subprocess.run(
                    verify_cmd,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=10,
                )
                if verify.returncode == 0:
                    logger.info("ADB 重连成功 (尝试 %d)", attempt)
                    return True

            except Exception as exc:
                logger.warning("ADB 重连尝试 %d 失败: %s", attempt, exc)

            # Brief pause before next attempt
            time.sleep(1)

        logger.error("ADB 重连失败，已达最大尝试次数 %d", self.MAX_RECONNECT_ATTEMPTS)
        return False

    def _execute_step(
        self, step: TestStep, exec_mode: str = "agent", idempotent: bool = False,
    ) -> StepResult:
        """执行单个测试步骤（薄包装，实际流程见 ``_execute_step_impl``）。

        包装层负责 Agent 旁路会话的生命周期：保存/恢复上一个会话（@case: 递归嵌套安全），
        impl 返回后把会话结果写回 ``StepResult.tap_guard_blocked / early_stopped`` 与
        ``metadata["tap_guard" / "early_stop"]``（与既有 metadata 合并），并打会话汇总日志。
        存量测试以实例属性替换 ``runner._execute_step``，所以保留原名。
        """
        prev_session = getattr(self, "_agent_hook_session", None)
        self._agent_hook_session = None
        try:
            result = self._execute_step_impl(step, exec_mode, idempotent)
            session = self._agent_hook_session
            if session is not None and result is not None:
                self._apply_agent_hook_session(result, session)
            # Crash 证据：步末前台采样登记被测包（ctx 为 None 时即返回，套件级步骤不采样）
            if getattr(self, "_crash_ctx", None) is not None and result is not None:
                self._sample_foreground_for_evidence(result)
            return result
        finally:
            self._agent_hook_session = prev_session

    def _apply_agent_hook_session(
        self, result: StepResult, session: agent_hooks.AgentHookSession
    ) -> None:
        """把会话计数写回 StepResult；任何异常只告警，不影响步骤结论。"""
        try:
            meta = agent_hooks.session_to_metadata(session)
            result.tap_guard_blocked = int(session.tg_blk)
            result.early_stopped = bool(session.es_hit)
            if meta:
                result.metadata = {**(result.metadata or {}), **meta}
            agent_hooks.log_session_summary(session, meta)
        except Exception as exc:  # noqa: BLE001
            logger.warning("写回 Agent 旁路结果失败（不影响步骤结论）: %s", exc)

    def _execute_step_impl(
        self, step: TestStep, exec_mode: str = "agent", idempotent: bool = False,
    ) -> StepResult:
        """执行单个测试步骤。

        流程:
            0. （幂等开启时）动作前先判目标态是否已成立，成立则跳过 action
            1. screenshot_before（如配置）
            2. 调用 PhoneAgent 执行 action
            3. screenshot_after（如配置）
            4. 如有 assertion，调用 AssertionChecker
            5. 构建并返回 StepResult

        Args:
            step: 要执行的测试步骤。
            exec_mode: 执行模式。"agent"（默认）走 PhoneAgent.run 自治多步；
                "replay" 走逐步回放——每步只让 agent 看当前屏执行一个原子动作
                （PhoneAgent.step），不自行多步/不提前 finish，用于录制反推用例。
            idempotent: 幂等回放开关。True 时在执行 action 前先用 step.assertion 判断
                "目标态是否已成立"，已成立则跳过 action（返回 SKIPPED），不成立才正常
                执行。用于解决残留态/重复执行时 toggle 开关被反向翻转等问题。缺省 False
                时行为与既有完全一致。

        Returns:
            StepResult 包含步骤状态、耗时、截图和断言结果。
        """
        # Contract metadata is optional; legacy steps retain inferred behavior.
        from autoglm_test.step_contract import StepContract, contract_prompt, validate_contract
        contract = validate_contract(
            step.action, step.assertion,
            action_type=getattr(step, "action_type", None),
            action_params=getattr(step, "action_params", None),
            assertion_type=getattr(step, "assertion_type", None),
            assertion_params=getattr(step, "assertion_params", None),
            replay_ratio=getattr(step, "replay_ratio", None), replay_swipe=getattr(step, "replay_swipe", None),
        )
        step = replace(step, action_type=contract.action_type, action_params=contract.action_params,
                       assertion_type=contract.assertion_type, assertion_params=contract.assertion_params)
        prompt_action = step.action + contract_prompt(contract)

        # @case: 子用例内联展开（直接返回，不走后续 agent/adb 分支）
        if step.action.startswith(CASE_REF_PREFIX):
            sub_results = self._run_case_ref(step.action, step.timeout)
            if not sub_results:
                return StepResult(
                    step=step, status=StepStatus.PASSED, duration=0.0,
                    agent_steps=0, assert_result=None, error_message=None, screenshots=[],
                )
            last = sub_results[-1]
            return StepResult(
                step=step, status=last.status,
                duration=sum(r.duration for r in sub_results),
                agent_steps=sum(r.agent_steps for r in sub_results),
                assert_result=last.assert_result,
                error_message=last.error_message,
                screenshots=[s for r in sub_results for s in r.screenshots],
            )

        # Agent 旁路会话（Tap Guard / Early Stop）：创建失败一律 fail-open，按未启用执行。
        try:
            self._agent_hook_session = self._create_agent_hook_session(step, contract, exec_mode)
        except Exception as exc:  # noqa: BLE001
            self._agent_hook_session = None
            _warn_hook_session_failure(exc)

        screenshots: list[str] = []
        assert_result: AssertResult | None = None
        agent_steps = 0
        error_message: str | None = None
        status = StepStatus.PASSED
        screenshot_diagnosis: dict[str, Any] | None = None
        step_diagnostic: dict[str, Any] | None = None
        metadata: dict[str, Any] | None = None
        executor = {
            "adb": "adb",
            "tap": "adb_replay",
            "swipe": "adb_replay",
            "text": "adb",
            "observe": "observe",
            "case_ref": "case_ref",
            "agent": "phone_agent",
        }.get(contract.action_type, contract.action_type)
        judge = {
            "none": None,
            "cmd": "adb",
            "luma": "luma",
            "visual": "assertion_checker",
        }.get(contract.assertion_type, contract.assertion_type)
        fallback_used = False

        start_time = time.time()

        try:
            # 0. 幂等前置短路：动作前先看目标态是否已成立，成立则跳过 action（标 SKIPPED）。
            #    生效条件：案级幂等(idempotent) 或 步级幂等(step.idempotent) 任一开启，
            #    且该步有 assertion、且配置了 assertion_checker。步级开关用于只给 toggle
            #    开关类步骤开幂等、不波及导航/选择步（避免误判已达成而跳过真实操作）。
            #    命令断言（@adb:...）不需要 assertion_checker，也能做幂等前置。
            step_idempotent = idempotent or getattr(step, "idempotent", False)
            if step_idempotent and step.assertion and (
                self.assertion_checker or cmd_assertion.is_cmd_assertion(step.assertion)
            ):
                pre_result, pre_shot = self._precheck_idempotent(step)
                if pre_result is not None:
                    _log_assert(step.action, pre_result, skipped=True)
                    duration = time.time() - start_time
                    return StepResult(
                        step=step,
                        status=StepStatus.SKIPPED,
                        duration=duration,
                        agent_steps=0,
                        assert_result=pre_result,
                        error_message=None,
                        screenshots=[pre_shot] if pre_shot else [],
                    )
            # 1. 执行前截图
            if step.screenshot_before and self.screenshot_manager:
                try:
                    shot = self.screenshot_manager.capture(f"before_{step.action[:20]}")
                    screenshots.append(shot.path)
                except Exception as exc:
                    logger.warning("执行前截图失败: %s", exc)

            # 2. 调用 PhoneAgent（带超时控制）
            #    若 action 以 @adb: 开头，走 ADB 直通，跳过多模态推理
            #    否则若该步带 replay_ratio（小目标 tap），走「坐标优先」直接 adb tap
            used_replay_tap = False
            replay_ratio = getattr(step, "replay_ratio", None)
            replay_swipe = getattr(step, "replay_swipe", None)
            is_natural_language = contract.action_type == "agent"
            # 需求 17：首个自然语言步骤执行前做模型 API 预检；未就绪则本步及后续
            #          自然语言步骤按分类快速失败（ERROR），@adb/坐标步不受影响。
            if is_natural_language and self.api_probe is not None:
                probe_error = self._ensure_api_probed()
                if probe_error is not None:
                    duration = time.time() - start_time
                    return StepResult(
                        step=step,
                        status=StepStatus.ERROR,
                        duration=duration,
                        agent_steps=0,
                        assert_result=None,
                        error_message=probe_error,
                        screenshots=screenshots,
                        diagnostic={"api_probe": self._api_probe_result.to_dict()}
                        if self._api_probe_result is not None
                        else None,
                    )
            if contract.action_type == "adb":
                agent_steps = self._run_adb_shortcut(step.action, step.timeout)
            elif contract.action_type == "tap":
                ratio = [contract.action_params["x"], contract.action_params["y"]]
                self._run_replay_tap(ratio, step.timeout, step.action, getattr(step, "replay_anchor", None))
                used_replay_tap = True
                agent_steps = 0
            elif contract.action_type == "swipe":
                params = contract.action_params
                replay = [params["x1"], params["y1"], params["x2"], params["y2"]]
                if "duration_ms" in params:
                    replay.append(params["duration_ms"])
                self._run_replay_swipe(replay, step.timeout, step.action, getattr(step, "replay_anchor", None))
                used_replay_tap = True
                agent_steps = 0
            elif contract.action_type == "text":
                self._input_text(contract.action_params["text"], max(5, step.timeout), step.action)
                agent_steps = 0
            elif contract.action_type == "observe":
                agent_steps = 0
            elif contract.action_type == "agent" and exec_mode == "replay":
                agent_result = self._retry_on_timeout(self._run_agent_single_step, prompt_action, step.timeout)
                agent_steps = agent_result.steps
            elif contract.action_type == "agent":
                agent_result = self._retry_on_timeout(self._run_agent_with_timeout, prompt_action, step.timeout)
                agent_steps = agent_result.steps
            else:
                raise ValueError(f"不支持的 canonical action_type: {contract.action_type}")

            # 3. 检查步数超限
            max_steps = self._get_max_steps()
            if max_steps is not None and agent_steps > max_steps:
                status = StepStatus.ERROR
                error_message = "操作步数超限"

            # 4. 执行后截图
            # after_shot_error 非 None = 本步执行后截图没拿到；视觉断言据此拒用旧图。
            after_shot_error: Exception | None = None
            if step.screenshot_after and self.screenshot_manager:
                try:
                    self._last_recovery_shot = None
                    try:
                        shot = self.screenshot_manager.capture(f"after_{step.action[:20]}")
                    except Exception as exc:
                        after_shot_error = exc
                        raise
                    screenshots.append(shot.path)
                    # 需求 16：对执行后截图做质量诊断（黑屏/链路异常/连续相同帧）。
                    #
                    # **只有视觉断言才允许黑屏恢复**（实测 run 26635f85 的教训）：
                    # 恢复动作会发 WAKEUP 把屏幕点亮，而 framework-power 这类用例
                    # 恰恰**以灭屏为验证目标** —— `input keyevent 26` 灭屏成功后，
                    # 诊断判 TRUE_BLACK_SCREEN → 唤醒重拍 → 屏幕又亮 →
                    # 后面读 mWakefulness/mScreenState 的断言判否。
                    # 报告上是"灭屏那步 passed、下一步却说屏幕亮着"，自相矛盾极难查；
                    # 而且它是**竞态**：断言 within 轮询若抢在恢复前读到 Asleep 就过，
                    # 所以同一条用例能连续 20 次通过、某次全挂（见 NAS case_stats）。
                    #
                    # 判据用"断言要不要看图"而不是"动作像不像灭屏"：
                    #   visual → 裁判要看图，黑图会被一本正经判否，必须救；
                    #   cmd    → 读 adb 值，压根不看图，救了纯属副作用；
                    #   luma   → 读的是区域亮度，唤醒会直接篡改被测量的对象；
                    #   none   → 没有断言，没人看这张图。
                    # 失败的那条用例里灭屏步正是 assertion_type=none（断言在后续步骤），
                    # 所以不能只豁免 cmd。
                    allow_black_recovery = contract.assertion_type == "visual"
                    if self.screenshot_diagnostics is not None:
                        screenshot_diagnosis = self._diagnose_shot(
                            shot, allow_recovery=allow_black_recovery
                        )
                        # 诊断判近黑时会回调 _recapture_after_wake（唤醒解锁 + 重拍），
                        # 恢复图也记进 screenshots，报告里才看得出发生过恢复。
                        if self._last_recovery_shot is not None:
                            screenshots.append(self._last_recovery_shot.path)
                            self._last_recovery_shot = None
                        # 黑屏恢复失败 → 判 ERROR，不把黑图交给视觉裁判。
                        #
                        # 为什么必须在这里拦（run 3bb0a65e 的核心教训）：裁判看黑图会
                        # 一本正经地答"当前屏幕为纯黑色，无搜索输入框"并给 confidence=1.0，
                        # 插件 failure_classifier 见 FAILED + 高置信度就判 business_failed
                        # → 拦住研发 MR。那一轮 40 条非通过用例里 33 条是这种假失败。
                        # 记 ERROR 则归 platform_failure：不拦门禁、计入"未有效验证"，
                        # 由有效验证率告警推动修环境 —— 这才是这类问题的正确出口。
                        if (
                            status == StepStatus.PASSED
                            and screenshot_diagnosis
                            and screenshot_diagnosis.get("needs_manual_analysis")
                        ):
                            status = StepStatus.ERROR
                            error_message = _describe_black_screen_failure(
                                screenshot_diagnosis
                            )
                            logger.warning(
                                "黑屏恢复失败，步骤判 ERROR（platform_failure）: %s",
                                error_message,
                            )
                except Exception as exc:
                    logger.warning("执行后截图失败: %s", exc)

            # 5.0 命令断言（assertion 以 @adb: 开头）：读一个 adb 值就地比较，
            #     不看截图、不调大模型。判定不成立记 FAILED（业务失败，可拦门禁），
            #     而不是像"把 test 塞进 shell"那样退出码非零 → ERROR → 被归平台问题。
            if (
                step.assertion
                and status == StepStatus.PASSED
                and contract.assertion_type == "cmd"
            ):
                assert_result = self._run_cmd_assertion(step)
                if not assert_result.passed:
                    status = StepStatus.FAILED

            # 4.6 亮度断言（@luma:）：区域平均亮度的确定性比较，同样不调大模型。
            #     专治"变暗/变亮"这类**相对**判据 —— 视觉裁判每次只看一张截图，
            #     没有前一张做参照，只能按绝对观感答"这图挺亮的"，造成假失败。
            elif (
                step.assertion
                and status == StepStatus.PASSED
                and contract.assertion_type == "luma"
            ):
                assert_result = self._run_luma_assertion(step)
                if not assert_result.passed:
                    status = StepStatus.FAILED

            # 5. 断言校验（仅在操作成功且有 assertion 时）
            elif (
                step.assertion
                and status == StepStatus.PASSED
                and contract.assertion_type == "visual"
                and self.assertion_checker
            ):
                # 执行后截图没拿到时，get_latest() 是上一步 / setup 的旧图，裁判会对着
                # 旧画面高置信度判否 → business_failed 假拦门禁（run 5c35d12e 实测）。
                # 先重拍一次；仍失败就判 ERROR（归 platform_failure），不拿旧图判定。
                if after_shot_error is not None:
                    try:
                        shot = self.screenshot_manager.capture(  # type: ignore[union-attr]
                            f"after_retry_{step.action[:20]}"
                        )
                        screenshots.append(shot.path)
                        after_shot_error = None
                    except Exception as exc:  # noqa: BLE001
                        status = StepStatus.ERROR
                        error_message = (
                            f"执行后截图失败，无法进行视觉断言: {after_shot_error}"
                            f"（重拍仍失败: {exc}）"
                        )
                        logger.warning("%s", error_message)
            # 5.1 视觉断言判定（重拍失败已判 ERROR，此处不再进入）
            if (
                step.assertion
                and status == StepStatus.PASSED
                and contract.assertion_type == "visual"
                and self.assertion_checker
            ):
                latest = (
                    self.screenshot_manager.get_latest()
                    if self.screenshot_manager
                    else None
                )
                screenshot_b64 = latest.base64_content if latest else ""
                try:
                    assert_result = self.assertion_checker.check(
                        screenshot_b64, step.assertion
                    )
                    if not assert_result.passed:
                        status = StepStatus.FAILED
                except AssertionCheckError as exc:
                    # 断言结果无法解析（如 autoglm-phone 陷入复读循环、输出被截断、
                    # 既无 JSON 也无 passed 字段）属于「模型输出格式问题」，不是被测功能
                    # 失败。冒烟诉求是「先跑通」，不能因一条断言解析失败就让整条用例 ERROR
                    # 中断后续步骤。这里降级放行：保持 status=PASSED 继续执行，但记录一个
                    # confidence=0.0、显式标注「需人工复核」的断言结果，供报告下钻识别。
                    logger.warning(
                        "断言结果无法解析，降级放行（需人工复核）: %s | assertion=%s",
                        exc,
                        step.assertion,
                    )
                    assert_result = AssertResult(
                        passed=True,
                        assertion=step.assertion,
                        explanation=(
                            "⚠️ 断言结果无法解析（模型未返回可识别的判定），"
                            f"已降级放行，需人工复核。原始错误: {exc}"
                        ),
                        confidence=0.0,
                    )

            # 5.5 坐标优先 + 视觉兜底：首帧判否可能只是目标态尚未渲染完成。
            #     动作兜底前只读复检一次，明确通过就停止，避免 Agent 破坏已完成的目标态。
            #     首次通过不增加请求；无法确认则仍走原动作兜底，不放宽判据。
            if (
                used_replay_tap
                and step.assertion
                and self.assertion_checker
                and assert_result is not None
                and not assert_result.passed
            ):
                recheck = None
                if contract.assertion_type == "visual":
                    recheck, recheck_shots, recheck_info = self._recheck_before_vision_fallback(step)
                    screenshots.extend(recheck_shots)
                    metadata = {"pre_fallback_recheck": recheck_info}
                if recheck is not None:
                    assert_result = recheck
                    status = StepStatus.PASSED
                    # 只读复检不是动作兜底，fallback_used 保持 False。
                else:
                    try:
                        fb_result, fb_shots = self._run_vision_fallback(step, exec_mode)
                        screenshots.extend(fb_shots)
                        if fb_result is not None:
                            assert_result = fb_result
                            status = (
                                StepStatus.PASSED
                                if fb_result.passed
                                else StepStatus.FAILED
                            )
                            fallback_used = True
                    except StepTimeoutError:
                        logger.warning("视觉兜底执行超时，保持坐标点击的失败结论: %s", step.action[:40])
                    except _ScreenshotUnavailableError as exc:
                        screenshots.extend(exc.shots)
                        status = StepStatus.ERROR
                        error_message = str(exc)
                        fallback_used = True
                        logger.warning("%s", error_message)

            # 5.6 弹窗遮挡复检：视觉断言判否 → 先看是不是被模态弹窗盖住了，
            #     清掉了就重新截图重判一次；没清掉则保持原结论、不产生额外 AI 调用。
            if (
                step.assertion
                and status != StepStatus.ERROR
                and contract.assertion_type == "visual"
                and self.assertion_checker
                and assert_result is not None
                and not assert_result.passed
            ):
                recheck, recheck_shots = self._recheck_after_dismissing_modal(step)
                screenshots.extend(recheck_shots)
                if recheck is not None:
                    assert_result = recheck
                    status = (
                        StepStatus.PASSED if recheck.passed else StepStatus.FAILED
                    )

        except StepTimeoutError as exc:
            status = StepStatus.ERROR
            # Agent 超时的通用文案保持"步骤执行超时"（归因口径不变）；@adb / 命令断言等
            # 其它超时保留原始报错（含命令摘要），否则报告里看不出是哪条 adb 命令卡住。
            raw_msg = str(exc).strip()
            if raw_msg.startswith(("@adb", "命令断言")):
                error_message = raw_msg
            else:
                error_message = "步骤执行超时"
            # 需求 18：附带超时诊断（阻塞阶段/清理结果/线程存活分类）供报告下钻。
            timeout_diag = getattr(exc, "diagnostic", None)
            if timeout_diag is not None:
                step_diagnostic = timeout_diag
                # 回填 Agent 已走轮数：插件分类器按 agent_steps<=0 判 model_timeout，
                # 有进展的超时（step_count>0）才会归到 step_timeout。
                sc = _timeout_step_count(exc)
                if sc is not None and sc > 0:
                    agent_steps = sc
        except DeviceConnectionError:
            # 需求 12.1: ADB 断连需要传播到上层处理
            raise
        except Exception as exc:
            status = StepStatus.ERROR
            error_message = str(exc)

        duration = time.time() - start_time

        _log_assert(step.action, assert_result)
        return StepResult(
            step=step,
            status=status,
            duration=duration,
            agent_steps=agent_steps,
            assert_result=assert_result,
            error_message=error_message,
            screenshots=screenshots,
            screenshot_diagnosis=screenshot_diagnosis,
            diagnostic=step_diagnostic,
            metadata=metadata,
            action_kind=contract.action_type,
            assertion_kind=contract.assertion_type,
            executor=executor,
            judge=judge,
            fallback_used=fallback_used,
        )

    def _retry_on_timeout(self, runner_fn, action: str, timeout: int) -> AgentResult:
        """执行 agent 步骤；超时则退避重试（治「模型调用卡死」）。

        为什么要在**步骤级**重试：线上实测 60% 的失败是 `agent_steps=0` + 精准撞满超时，
        也就是卡在首次模型调用上。原先只有 case 级重试，且立即把整条用例重跑、无退避 ——
        模型侧还堵着，二次必然再等满一个超时（实测总耗时 124s/133s/179s 全部白等）。
        这里只重跑失败的那一步，并在重试前退避，给模型侧留恢复时间。

        重试前先探活：模型 API 已经不可用时立刻放弃，不再白等一个完整 timeout。
        探活不通属执行链路问题，由上层归因 platform_failure（不拦门禁）。

        注意：超时的 daemon 线程无法强杀，卡住的 HTTP 调用会继续跑完。退避同时也是给
        这条僵尸调用让路，避免立刻并发下一次请求、加剧拥塞。
        """
        retries = max(0, int(getattr(self.config, "step_timeout_retries", 0) or 0))
        backoff = float(getattr(self.config, "step_retry_backoff", 5.0) or 5.0)
        cap = float(getattr(self.config, "step_retry_backoff_cap", 30.0) or 30.0)
        min_steps = int(getattr(self.config, "progressed_timeout_min_steps", 2) or 0)

        last_exc: StepTimeoutError | None = None
        for attempt in range(retries + 1):
            try:
                return runner_fn(action, timeout)
            except StepTimeoutError as exc:
                last_exc = exc
                if attempt >= retries:
                    raise
                # Agent 已走过 >= min_steps 轮：模型在正常响应、只是没收敛，原地重跑同一步
                # 只会再耗满一次预算。直接按超时失败，交给用例级重试（干净起点 + 放宽预算）。
                step_count = _timeout_step_count(exc)
                if min_steps > 0 and step_count is not None and step_count >= min_steps:
                    logger.warning(
                        "步骤超时但 Agent 已执行 %d 轮（>= %d，有进展未收敛），不做步骤级重试: %s",
                        step_count, min_steps, action[:40],
                    )
                    raise
                # 探活：API 已挂就别再白等一个 timeout（快速失败优于硬等）
                probe_error = self._probe_before_retry()
                if probe_error is not None:
                    logger.warning(
                        "步骤超时后探活未通过，放弃重试（快速失败）: %s | %s",
                        action[:40], probe_error,
                    )
                    raise
                wait = min(backoff * (2 ** attempt), cap)
                logger.warning(
                    "步骤执行超时（第 %d/%d 次重试），%.1fs 后重试: %s",
                    attempt + 1, retries, wait, action[:40],
                )
                time.sleep(wait)
                # 重置 agent：不清历史会把上一次的 step_count/上下文带进重试
                try:
                    self.agent.reset()
                except Exception as reset_exc:  # noqa: BLE001 - reset 失败不应掩盖超时
                    logger.warning("重试前 agent.reset() 失败: %s", reset_exc)
        # 理论不可达（循环内要么 return 要么 raise）
        raise last_exc  # type: ignore[misc]

    def _probe_before_retry(self) -> str | None:
        """重试前探活模型 API；就绪返回 None，否则返回原因。

        未启用 api_probe 时返回 None（视为"未知即放行"），保持与既有行为一致 ——
        没有探活能力时不该因此拒绝重试。
        """
        if self.api_probe is None:
            return None
        try:
            result = self.api_probe.probe()
        except Exception as exc:  # noqa: BLE001 - 探活自身异常不应崩溃执行
            return f"探活异常（{type(exc).__name__}）"
        if not getattr(result, "ready", False):
            return f"探活未通过（{getattr(result, 'classification', 'API_NOT_READY')}）"
        return None

    def _ensure_api_probed(self) -> str | None:
        """首个自然语言步骤前做一次模型 API 预检（需求 17）。

        预检只做一次并缓存结果。未就绪（config 缺失/DNS/连接/TLS/鉴权/限流/服务端）
        时返回错误信息，供上层将本步及后续自然语言步骤按分类快速失败；就绪返回 None。
        预检失败会置 _api_blocked，使后续自然语言步骤直接快速失败、不再重复探测。
        """
        if self._api_blocked:
            result = self._api_probe_result
            cls = getattr(result, "classification", "API_NOT_READY")
            return f"模型 API 预检未通过（{cls}），跳过自然语言步骤"
        if self._api_probed:
            return None
        self._api_probed = True
        try:
            result = self.api_probe.probe()
        except Exception as exc:  # noqa: BLE001 - 预检自身异常不应崩溃执行
            logger.warning("模型 API 预检异常: %s", type(exc).__name__)
            self._api_blocked = True
            self._api_probe_result = None
            return f"模型 API 预检异常（{type(exc).__name__}）"
        self._api_probe_result = result
        if not getattr(result, "ready", False):
            self._api_blocked = True
            return f"模型 API 预检未通过（{result.classification}），跳过自然语言步骤"
        return None

    def _diagnose_shot(
        self, shot: Any, *, allow_recovery: bool = True
    ) -> dict[str, Any] | None:
        """对一张截图做质量诊断（需求 16）。异常降级为 None，绝不影响步骤成败。

        **不再把套件开场的 readiness 快照当实时状态**（原实现的 bug）：
        那份 screen_on/interactive 是 `check()` 那一刻的值，一个套件所有截图共用它。
        套件跑 30 分钟，开场的亮屏状态对第 20 分钟的截图没有参考价值 —— run 3bb0a65e
        里 interactive 恒为 True、screen_on 恒为 None，恰好把"执行途中息屏"盖掉。
        改成传 `device_state` 惰性回调：只有判定近黑时才实时读一次 dumpsys。

        `allow_recovery=False` 时近黑不做唤醒重拍（见 ScreenshotDiagnostics.analyze）。
        调用方按"本步断言要不要看图"传值：黑屏恢复的**唯一目的**是别让视觉裁判看黑图，
        断言不看图时那次唤醒纯属副作用，还会破坏灭屏类用例要验的状态。
        """
        try:
            import base64

            png = base64.b64decode(shot.base64_content) if shot.base64_content else b""
            diag = self.screenshot_diagnostics.analyze(
                png,
                device_state=self._read_device_screen_state,
                allow_recovery=allow_recovery,
            )
            return diag.to_dict()
        except Exception as exc:  # noqa: BLE001
            logger.warning("截图质量诊断失败: %s", type(exc).__name__)
            return None

    def _read_device_screen_state(self) -> tuple[bool | None, bool | None]:
        """实时读 (screen_on, interactive)。读不到的那一路返回 None。

        只在截图判定近黑时被调用（见 ScreenshotDiagnostics.analyze 的 device_state），
        所以这里可以用重量级 dump 换准确度。

        亮屏走 `dumpsys display` 的 mScreenState、可交互走 `dumpsys power` 的
        mWakefulness —— 实测本项目设备的 dumpsys power 里**没有**任何亮屏字段
        （`Display Power:` 后面是对象地址），只翻 power 会恒返回未知。
        只有 mScreenState=ON 算亮屏：DOZE（AOD）下 screencap 同样近黑。
        """
        screen_on: bool | None = None
        interactive: bool | None = None
        try:
            out = self._adb_run(
                ["shell", "dumpsys display | grep -m 1 mScreenState; true"],
                15, "@adb:check_screen(黑屏诊断)",
            )
            m = re.search(r"mScreenState=(\w+)", out or "")
            if m:
                screen_on = m.group(1).upper() == "ON"
        except Exception as exc:  # noqa: BLE001 — 读不到就按未知，不猜
            logger.debug("读取 mScreenState 失败: %s", type(exc).__name__)
        try:
            out = self._adb_run(
                ["shell", "dumpsys power | grep -m 1 mWakefulness=; true"],
                15, "@adb:check_wakefulness(黑屏诊断)",
            )
            m = re.search(r"mWakefulness=(\w+)", out or "")
            if m:
                interactive = m.group(1).lower() == "awake"
        except Exception as exc:  # noqa: BLE001
            logger.debug("读取 mWakefulness 失败: %s", type(exc).__name__)
        return screen_on, interactive

    def _recapture_after_wake(self) -> bytes:
        """黑屏恢复：先唤醒解锁，再重拍一张，返回新截图的 PNG 字节。

        由 ScreenshotDiagnostics 在判定近黑时回调。做三件事：

        1. **唤醒解锁**（`_wake_and_unlock`）—— 这是恢复动作的核心。原先诊断器只是
           "再抓一张"，可是屏幕灭着的时候再抓一百张也还是黑的。用例执行途中息屏
           （screen_off_timeout=15s vs AI 单步 30~150s）必须靠 WAKEUP 才能救回来。
        2. **走 screenshot_manager.capture() 而不是自己调 screencap** —— capture()
           会更新 manager 的 `_latest`，于是后续视觉断言（步骤 5 用 `get_latest()`）
           自动拿到恢复后的新图。自己抓的话断言还是看那张黑图，恢复就白做了。
        3. 把新截图存进 `_last_recovery_shot`，让步骤把它的路径也记进 screenshots，
           报告里能看到"黑屏 → 恢复后"这一对，不然下钻只有一张黑图、看不出发生过恢复。

        异常一律上抛给 `_maybe_recapture`（它已 try 住并只记日志）：恢复失败时
        诊断保持"近黑未恢复"，由步骤判 ERROR，比静默返回空字节更清楚。
        """
        self._wake_and_unlock()
        if self.screenshot_manager is None:
            return b""
        shot = self.screenshot_manager.capture("black_screen_recovery")
        self._last_recovery_shot = shot
        import base64

        return base64.b64decode(shot.base64_content) if shot.base64_content else b""

    def _recheck_after_dismissing_modal(
        self, step: TestStep
    ) -> tuple[AssertResult | None, list[str]]:
        """视觉断言判否后，清掉模态弹窗再重判一次。

        Returns:
            (复检断言结果, 新增截图路径)。没清掉任何弹窗时返回 (None, [])，
            调用方保持原失败结论。

        为什么需要这道复检（2026-09-24 run cb1a5099 的实测失败）
        ------------------------------------------------------
        `SF-202608-784341-01`（下滑弹出输入法）：下滑进入全局搜索页后输入法被唤起，
        Emoji Keyboard **首次启动弹出 "Terms and Conditions" 条款弹窗**
        （按钮 `Agree And Continue` + 右上角 ×），整个盖在键盘区域上。
        视觉裁判如实回答"屏幕下半部分显示离线提示信息，无软键盘区域及字母按键"，
        confidence=0.90 → 判 FAILED → 归 business_failed 拦门禁。
        而被测的输入法功能本身没有问题，只是被一个首启弹窗挡住了。

        为什么不能靠 `_reset_to_home` 的弹窗清理解决：**时机对不上**。
        归位发生在用例开始前（实测 18:26:03，设备在桌面），而条款弹窗是
        18:27:10 唤起输入法时才出现的 —— 输入法没被唤起过就不会弹条款。
        归位再怎么清也清不到一个还不存在的弹窗。

        设计取舍
        --------
        1. **只在断言已经判否时触发**：通过的用例零开销，不改变既有行为。
        2. **只有真清掉了弹窗（dismissed > 0）才重判**：没弹窗就直接返回，
           不产生第二次 AI 调用。断言判否本来就要记失败，多花一次调用的场景
           仅限"确实有弹窗被清掉"，代价可接受且有明确收益。
        3. **用收窄词表** `_MODAL_DISMISS_TEXTS_STRICT` 而不是全量表：
           此刻屏幕是业务界面而非干净桌面，全量表里的 `ok`/`start`/`done`
           会误命中正常业务按钮（同类误触见 `_label_matches_dismiss_keyword`）。
        4. **只做一轮**：`_dismiss_popups` 内部已能连点多个弹窗；再套一层重试
           会让一个失败步骤的耗时不可控（该用例单步已经花了 72s）。

        异常一律吞掉并返回 (None, [])：复检是补救手段，
        它自己失败不该改变原本的失败结论，更不该把步骤带崩。
        """
        if self.screenshot_manager is None:
            return None, []
        shots: list[str] = []
        try:
            dismissed = self._dismiss_popups(
                15, "@adb:dismiss_popups(断言判否后复检)",
                texts=_MODAL_DISMISS_TEXTS_STRICT,
            )
        except Exception as exc:  # noqa: BLE001 — 清理失败保持原结论
            logger.warning("断言判否后清弹窗失败: %s", exc)
            return None, []
        if dismissed <= 0:
            # 没有可清的弹窗 → 原失败结论是可信的，不浪费一次 AI 调用
            return None, []

        logger.info(
            "断言判否后清掉 %d 个模态弹窗，重新截图复检: %s",
            dismissed, step.action[:40],
        )
        try:
            shot = self.screenshot_manager.capture("after_dismiss_modal")
            shots.append(shot.path)
            result = self.assertion_checker.check(  # type: ignore[union-attr]
                shot.base64_content or "", step.assertion or ""
            )
        except Exception as exc:  # noqa: BLE001 — 含 AssertionCheckError
            logger.warning("清弹窗后复检断言失败，保持原结论: %s", exc)
            return None, shots
        # 把"发生过弹窗清理"写进结论：否则报告里看到的是一次莫名其妙的通过，
        # 看不出中间挡过一个首启弹窗、也就不会有人去消除这个环境噪声。
        explanation = (
            f"[清掉 {dismissed} 个模态弹窗后复检] {result.explanation or ''}"
        )
        return (
            AssertResult(
                passed=result.passed,
                assertion=result.assertion or step.assertion or "",
                explanation=explanation,
                confidence=result.confidence,
            ),
            shots,
        )

    def _precheck_idempotent(
        self, step: TestStep
    ) -> tuple[AssertResult | None, str | None]:
        """幂等前置检查：动作执行前，判断 step.assertion 描述的目标态是否已成立。

        录制反推用例的 assertion 描述的是"这一步做完后的目标状态"。在执行 action 前
        先截当前屏跑一次断言：
          - 已成立  → 返回 (AssertResult, 截图路径)，由上层跳过 action 标 SKIPPED；
          - 未成立  → 返回 (None, 截图路径)，由上层正常执行 action；
          - 解析失败（AssertionCheckError，如模型复读/截断）→ 按"无法确认已达成"保守处理，
            返回 (None, ...)，正常执行 action（绝不因前置检查失败而误跳过真实操作）。

        Returns:
            (pre_result, screenshot_path)。pre_result 非 None 表示目标态已成立、应跳过。
        """
        # 命令断言：直接读值判断目标态，不截图、不调模型。
        # 强制 within=0（单次读）—— 前置检查问的是"现在是否已成立"，不是"等它成立"；
        # 若照常轮询，每个尚未达成的步骤都要白等一个窗口。
        if cmd_assertion.is_cmd_assertion(step.assertion):
            try:
                result = self._run_cmd_assertion(step, within_override=0.0)
            except Exception as exc:  # noqa: BLE001 - 前置检查失败按"未达成"处理，照常执行 action
                logger.info(
                    "幂等前置命令断言执行失败，按未达成处理、正常执行 action: %s | %s",
                    exc, step.action[:40],
                )
                return None, None
            if result.passed:
                logger.info("幂等前置命中（命令断言）：目标态已成立，跳过动作: %s", step.action[:40])
                result.explanation = (
                    f"[幂等跳过] 执行前目标态已成立，跳过该动作。{result.explanation or ''}"
                ).strip()
                return result, None
            return None, None

        shot_path: str | None = None
        if self.screenshot_manager:
            try:
                shot = self.screenshot_manager.capture(f"precheck_{step.action[:20]}")
                shot_path = shot.path
            except Exception as exc:
                # 没拿到新图时 latest 是旧画面，拿它判"已达成"会误跳过真实操作。
                logger.warning("幂等前置截图失败，按未达成处理、正常执行 action: %s", exc)
                return None, None

        latest = (
            self.screenshot_manager.get_latest() if self.screenshot_manager else None
        )
        screenshot_b64 = latest.base64_content if latest else ""

        try:
            result = self.assertion_checker.check(screenshot_b64, step.assertion)
        except AssertionCheckError as exc:
            # 前置断言无法解析 → 保守按"未达成"处理，照常执行 action，避免误跳过真实操作。
            logger.info(
                "幂等前置断言无法解析，按未达成处理、正常执行 action: %s | %s",
                exc,
                step.action[:40],
            )
            return None, shot_path

        if result.passed:
            logger.info("幂等前置命中：目标态已成立，跳过动作: %s", step.action[:40])
            # 补充 explanation，便于报告区分"幂等跳过"与普通通过。
            result.explanation = (
                f"[幂等跳过] 执行前目标态已成立，跳过该动作。{result.explanation or ''}"
            ).strip()
            return result, shot_path

        return None, shot_path

    def _run_replay_tap(
        self,
        replay_ratio: list[float],
        timeout: int,
        action: str,
        replay_anchor: str | None = None,
    ) -> None:
        """坐标优先回放：把归一化比例坐标 ``[rx, ry]`` 还原为当前设备像素并 adb tap。

        分辨率无关：回放时读当前设备 ``wm size`` 还原像素，换分辨率自动缩放、用例
        不用改。比例越界自动 clamp 到屏内 ``[0,w) × [0,h)``。专治"选第N个小目标"
        （色块/形状/缩略图）——执行端 agent 估小目标坐标极不稳，比例坐标一次必中。

        带 ``replay_anchor`` 时先做落点校验：比例点不在锚点控件内就自愈到控件中心，
        锚点不存在直接抛错（详见 TestStep.replay_anchor 的注释）。
        """
        try:
            rx, ry = float(replay_ratio[0]), float(replay_ratio[1])
        except (TypeError, ValueError, IndexError) as exc:
            raise ValueError(f"非法 replay_ratio: {replay_ratio!r}") from exc

        adb_timeout = max(5, timeout)
        width, height = self._get_screen_size(adb_timeout, action)
        x = int(round(min(max(rx, 0.0), 1.0) * width))
        y = int(round(min(max(ry, 0.0), 1.0) * height))
        x = max(0, min(width - 1, x))
        y = max(0, min(height - 1, y))

        bounds = (
            self._resolve_anchor(replay_anchor, adb_timeout, action, hint=(x, y))
            if replay_anchor else None
        )
        if bounds is not None:
            ax1, ay1, ax2, ay2 = bounds
            if ax1 <= x <= ax2 and ay1 <= y <= ay2:
                logger.info(
                    "replay 落点校验通过: anchor=%s (%d,%d) ∈ [%d,%d][%d,%d]",
                    replay_anchor, x, y, ax1, ay1, ax2, ay2,
                )
            else:
                cx, cy = (ax1 + ax2) // 2, (ay1 + ay2) // 2
                if self._heal_within_limit((x, y), (cx, cy), width, height):
                    logger.warning(
                        "replay 落点校验未通过，已自愈到锚点中心: anchor=%s "
                        "用例坐标=(%d,%d) 不在控件 [%d,%d][%d,%d] 内 → 改点 (%d,%d) | %s",
                        replay_anchor, x, y, ax1, ay1, ax2, ay2, cx, cy, action[:40],
                    )
                    x, y = cx, cy
                else:
                    logger.warning(
                        "replay 落点校验未通过，但锚点离用例坐标过远（疑似匹配到同名的"
                        "无关控件），**拒绝自愈、沿用用例坐标**: anchor=%s "
                        "用例坐标=(%d,%d) 控件中心=(%d,%d) 控件 [%d,%d][%d,%d] | %s",
                        replay_anchor, x, y, cx, cy, ax1, ay1, ax2, ay2, action[:40],
                    )

        logger.info(
            "replay 坐标点击: ratio=(%.4f,%.4f) → (%d,%d) @ %dx%d | %s",
            rx, ry, x, y, width, height, action[:40],
        )
        self._adb_run(
            ["shell", "input", "tap", str(x), str(y)], adb_timeout, action
        )
        # 等点击后界面响应稳定，再交后续断言截图
        time.sleep(0.8)

    def _resolve_anchor(
        self,
        anchor: str,
        timeout: int,
        action: str,
        hint: tuple[int, int] | None = None,
    ) -> tuple[int, int, int, int] | None:
        """dump 控件树，返回锚点控件的 bounds ``(x1, y1, x2, y2)``；定位不到返回 None。

        ``anchor`` 形如 ``text=Classic`` / ``id=seekBar``：
          · ``text=`` 先精确匹配 text，未命中再精确匹配 content-desc（图标按钮常只有后者）。
            **不做模糊包含匹配** —— "Classic" 用包含会同时命中 "Classic Mode"，
            选错控件比找不到更难查。
          · ``id=`` 匹配 resource-id 的 ``/`` 后缀，用例不必写全包名前缀
            （前缀随 applicationId 变，写全会在换品牌包名时失效）。
          · **``|`` 分隔多个候选文案**（如 ``text=Drak|Dark``）：任一精确命中即可。
            用于同一控件在不同 OS 上文案不同的情形 —— 实测 Icon Style 的深色风格
            在 xos 上写作 ``Drak``（厂商笔误）、hios(LK7k) 上是 ``Dark``；
            单值锚点在另一机型必然落空、退回 ratio 后点空（该行 yr 相差 80px，
            正好落到下方分隔线上）。同类还有 Customise / Customize 的本地化差异。
            仍是**精确**匹配，不放宽成包含匹配。

        **找不到（或 dump 失败）一律返回 None，不抛错**：锚点的定位是「坐标优先 +
        视觉兜底」链路上的一次**改进尝试**，不该成为新的失败来源。抛错会让该步直接
        ERROR、**跳过视觉兜底**，等于把框架最重要的容错能力关掉了。返回 None 后调用方
        沿用用例原坐标继续执行，最差退回"没有锚点校验"的老行为，再由断言判定 →
        判否时照常走 AI 视觉兜底。
        """
        kind, _, value = anchor.partition("=")
        kind = kind.strip().lower()
        value = value.strip()
        try:
            xml = self._adb_run(
                [
                    "shell",
                    f"uiautomator dump {_ANCHOR_DUMP_REMOTE} >/dev/null 2>&1; "
                    f"cat {_ANCHOR_DUMP_REMOTE}; rm -f {_ANCHOR_DUMP_REMOTE}",
                ],
                timeout, action,
            )
        except Exception as exc:  # noqa: BLE001 - 校验失败不该改变用例结论
            logger.warning(
                "锚点校验 dump 控件树失败，跳过校验、沿用用例坐标（anchor=%s）: %s",
                anchor, exc,
            )
            return None

        cands = self._find_anchor_candidates(xml, kind, value)
        if not cands:
            logger.warning(
                "锚点控件未找到，跳过校验、沿用用例坐标: anchor=%s | %s。"
                "（可能当前不在预期界面，或该控件文案/resource-id 在本机型上有差异；"
                "后续由断言判定，判否会走 AI 视觉兜底）",
                anchor, action[:40],
            )
            return None
        return self._pick_anchor(cands, hint)

    @staticmethod
    def _find_anchor_candidates(
        xml: str, kind: str, value: str
    ) -> list[tuple[int, int, int, int]]:
        """在 uiautomator XML 里按 text / content-desc / resource-id 后缀找**所有**候选 bounds。

        返回全部候选而不是第一个：同一文案在一屏上出现多次是常态，取第一个会选错。
        实测例子——桌面编辑态下 `text=Settings` 同时命中「桌面的 Settings 应用图标」
        （y≈0.36）和「底部编辑栏的 Settings 入口」（y≈0.935）；取第一个会点开设置 app，
        比不加校验更糟。由调用方结合用例坐标挑最近的那个。

        ``text`` 类：text 精确命中优先，一个都没有才退回 content-desc（图标按钮常只有
        后者）。两类不混在一起排序，避免 content-desc 的巧合命中挤掉真正的文本控件。

        ``value`` 支持 ``|`` 分隔的多个候选（``Drak|Dark``），任一精确命中即算；
        用于跨 OS 文案差异。仍是精确匹配，不退化成包含匹配。
        """
        values = {v.strip() for v in value.split("|") if v.strip()} or {value}
        text_hits: list[tuple[int, int, int, int]] = []
        desc_hits: list[tuple[int, int, int, int]] = []
        id_hits: list[tuple[int, int, int, int]] = []
        for m in re.finditer(r"<node\b[^>]*/?>", xml or ""):
            tag = m.group(0)
            b = re.search(
                r'\bbounds="\[(-?\d+),(-?\d+)\]\[(-?\d+),(-?\d+)\]"', tag
            )
            if not b:
                continue
            bounds = (int(b.group(1)), int(b.group(2)),
                      int(b.group(3)), int(b.group(4)))
            if kind == "id":
                rid_m = re.search(r'\bresource-id="([^"]*)"', tag)
                rid = rid_m.group(1) if rid_m else ""
                if rid and rid.rsplit("/", 1)[-1] in values:
                    id_hits.append(bounds)
                continue
            t_m = re.search(r'\btext="([^"]*)"', tag)
            if t_m and t_m.group(1) in values:
                text_hits.append(bounds)
                continue
            d_m = re.search(r'\bcontent-desc="([^"]*)"', tag)
            if d_m and d_m.group(1) in values:
                desc_hits.append(bounds)
        if kind == "id":
            return id_hits
        return text_hits or desc_hits

    @staticmethod
    def _heal_within_limit(
        src: tuple[int, int], dst: tuple[int, int], width: int, height: int
    ) -> bool:
        """自愈位移是否在允许范围内（占屏幕对角线 <= _ANCHOR_HEAL_MAX_DIST_RATIO）。

        见 _ANCHOR_HEAL_MAX_DIST_RATIO 的注释：位移过大更可能是匹配到同名的无关控件，
        跳过去点比不自愈更糟。
        """
        diag = (width ** 2 + height ** 2) ** 0.5
        if diag <= 0:
            return False
        dist = ((dst[0] - src[0]) ** 2 + (dst[1] - src[1]) ** 2) ** 0.5
        return dist <= diag * _ANCHOR_HEAL_MAX_DIST_RATIO

    @staticmethod
    def _pick_anchor(
        cands: list[tuple[int, int, int, int]], hint: tuple[int, int] | None
    ) -> tuple[int, int, int, int]:
        """从候选里挑一个：优先「包含用例坐标」的，否则取中心离用例坐标最近的。

        这条规则决定了 replay_anchor 的语义是「**坐标说大概在哪、锚点说是什么**」，
        而不是「锚点无条件覆盖坐标」。好处是同名控件不会让落点跨半个屏幕跳到无关处，
        列表平移这类小幅漂移又能被就近纠正。

        没有 hint（理论上不会发生，防御性分支）时取第一个候选。
        """
        if hint is None:
            return cands[0]
        hx, hy = hint
        for x1, y1, x2, y2 in cands:
            if x1 <= hx <= x2 and y1 <= hy <= y2:
                return (x1, y1, x2, y2)

        def _dist(b: tuple[int, int, int, int]) -> float:
            cx, cy = (b[0] + b[2]) / 2, (b[1] + b[3]) / 2
            return (cx - hx) ** 2 + (cy - hy) ** 2

        return min(cands, key=_dist)

    def _run_replay_swipe(
        self,
        replay_swipe: list[float],
        timeout: int,
        action: str,
        replay_anchor: str | None = None,
    ) -> None:
        """坐标优先滑动回放：把归一化比例坐标 ``[rx1,ry1,rx2,ry2(,dur)]`` 还原为像素并 adb swipe。

        分辨率无关：回放时读当前设备 ``wm size`` 还原像素，换分辨率自动缩放。专治
        "从屏幕边缘触发侧边栏/手势导航"等 swipe 操作——agent 无法精确复现录制时的
        起始点（尤其是从边缘 px 出发）。断言未过由调用方走视觉兜底。
        duration_ms 缺省 300ms，可通过第五个元素覆盖。
        """
        try:
            rx1, ry1 = float(replay_swipe[0]), float(replay_swipe[1])
            rx2, ry2 = float(replay_swipe[2]), float(replay_swipe[3])
            duration_ms = int(replay_swipe[4]) if len(replay_swipe) >= 5 else 300
        except (TypeError, ValueError, IndexError) as exc:
            raise ValueError(f"非法 replay_swipe: {replay_swipe!r}") from exc

        adb_timeout = max(5, timeout)
        width, height = self._get_screen_size(adb_timeout, action)

        def _px(r: float, dim: int) -> int:
            return max(0, min(dim - 1, int(round(min(max(r, 0.0), 1.0) * dim))))

        x1, y1 = _px(rx1, width), _px(ry1, height)
        x2, y2 = _px(rx2, width), _px(ry2, height)

        bounds = (
            self._resolve_anchor(
                replay_anchor, adb_timeout, action,
                hint=((x1 + x2) // 2, (y1 + y2) // 2),
            )
            if replay_anchor else None
        )
        if bounds is not None:
            ax1, ay1, ax2, ay2 = bounds
            # y 取锚点控件中心：滑块的横向范围是边距撑满的（比例稳），
            # 纵向位置才随整页布局（宽高比/DPI/是否有刘海）漂移。
            cy = (ay1 + ay2) // 2
            mid_x, mid_y = (x1 + x2) // 2, (y1 + y2) // 2
            if not self._heal_within_limit((mid_x, mid_y), (mid_x, cy), width, height):
                # 与 tap 同一条安全规则：位移过大说明大概率匹配到了同名无关控件，
                # 沿用用例原坐标（最差退回"没有锚点校验"的老行为），不跳过去。
                logger.warning(
                    "replay 滑动锚点离用例坐标过远（疑似匹配到无关控件），"
                    "**拒绝校正、沿用用例坐标**: anchor=%s 控件 [%d,%d][%d,%d] "
                    "用例 y=%d 控件中心 y=%d | %s",
                    replay_anchor, ax1, ay1, ax2, ay2, mid_y, cy, action[:40],
                )
            else:
                # x 夹进控件横向范围，避免"拖到端点"被算成屏幕边缘而触发系统侧滑手势
                nx1 = max(ax1, min(ax2, x1))
                nx2 = max(ax1, min(ax2, x2))
                if (nx1, cy, nx2, cy) != (x1, y1, x2, y2):
                    logger.info(
                        "replay 滑动按锚点校正: anchor=%s [%d,%d][%d,%d] | "
                        "(%d,%d)→(%d,%d) 改为 (%d,%d)→(%d,%d) | %s",
                        replay_anchor, ax1, ay1, ax2, ay2,
                        x1, y1, x2, y2, nx1, cy, nx2, cy, action[:40],
                    )
                x1, y1, x2, y2 = nx1, cy, nx2, cy

        logger.info(
            "replay 坐标滑动: ratio=(%.4f,%.4f)→(%.4f,%.4f) dur=%dms"
            " → (%d,%d)→(%d,%d) @ %dx%d | %s",
            rx1, ry1, rx2, ry2, duration_ms,
            x1, y1, x2, y2, width, height, action[:40],
        )
        self._adb_run(
            ["shell", "input", "swipe",
             str(x1), str(y1), str(x2), str(y2), str(duration_ms)],
            adb_timeout, action,
        )
        # 等滑动后界面响应稳定，再交后续断言截图
        time.sleep(0.8)

    def _recheck_before_vision_fallback(
        self, step: TestStep
    ) -> tuple[AssertResult | None, list[str], dict[str, Any]]:
        """动作兜底前只读复检一次；仅返回明确有效的通过结果。

        不点击、不清弹窗、不调用带恢复动作的截图诊断。截图或裁判不可用、
        低置信度及降级结果都不能覆盖原失败结论，由调用方继续原兜底。
        """
        shots: list[str] = []
        info: dict[str, Any] = {"status": "unavailable"}
        if self.screenshot_manager is None or self.assertion_checker is None:
            info["reason"] = "missing_dependency"
            logger.info("动作兜底前只读复检不可用，继续原兜底: %s", step.action[:40])
            return None, shots, info

        logger.info("坐标断言未过，动作兜底前重新截图只读复检一次: %s", step.action[:40])
        try:
            # 必须用这次新截图，不能在采图失败后拿旧 latest 冒充复检。
            shot = self.screenshot_manager.capture(f"pre_fallback_{step.action[:20]}")
            shots.append(shot.path)
            info["screenshot_path"] = shot.path
            if not shot.base64_content:
                info["reason"] = "empty_screenshot"
                logger.warning("动作兜底前复检截图为空，继续原兜底: %s", step.action[:40])
                return None, shots, info
            result = self.assertion_checker.check(shot.base64_content, step.assertion)
            confidence = float(result.confidence)
            # confidence=0.0 是降级放行标记；NaN/无穷及越界值同样不能确认目标态。
            if not 0.0 <= confidence <= 1.0:
                info.update(status="inconclusive", reason="invalid_confidence")
                logger.warning("动作兜底前复检置信度无效，继续原兜底: %s", step.action[:40])
                return None, shots, info
            info.update(passed=result.passed, confidence=confidence)
            if result.passed is True and confidence >= MIN_BUSINESS_CONFIDENCE:
                info["status"] = "passed"
                logger.info("动作兜底前只读复检通过，目标态已满足，未执行动作兜底: %s", step.action[:40])
                return replace(
                    result,
                    screenshot_path=shot.path,
                    explanation=f"[动作兜底前只读复检通过，未执行动作] {result.explanation or ''}",
                ), shots, info
            info["status"] = "failed" if result.passed is False else "inconclusive"
            logger.info(
                "动作兜底前只读复检未明确通过（passed=%s, confidence=%.2f），继续原兜底: %s",
                result.passed, confidence, step.action[:40],
            )
        except Exception as exc:
            info.update(status="unavailable", reason="recheck_error")
            logger.warning("动作兜底前只读复检失败，继续原兜底: %s", exc)
        return None, shots, info

    def _run_vision_fallback(
        self, step: TestStep, exec_mode: str
    ) -> tuple[AssertResult | None, list[str]]:
        """坐标回放断言未过的视觉兜底：重新让 agent 视觉执行该步 action 一次并复检断言。

        「坐标优先 + 视觉兜底」的兜底分支：常态（同机/同系列）坐标已点准、不进入此处；
        仅当 replay 坐标点击后断言未过（异形设备比例飘了）才补一次视觉。执行模式与该
        用例一致（replay→单步原语 / agent→自治）。

        Returns:
            ``(assert_result, [新增截图路径])``。断言解析失败（模型复读/截断）时返回
            ``(None, shots)``，由上层保持坐标点击后的失败结论（绝不因兜底解析失败误判通过）。
        """
        shots: list[str] = []
        logger.info("replay 坐标断言未过，退回视觉兜底补点一次: %s", step.action[:40])

        # 1) 重新执行 action（与该用例 exec_mode 一致）
        from autoglm_test.step_contract import StepContract, contract_prompt
        prompt = step.action + contract_prompt(StepContract("agent", {}, "none", {}))
        if exec_mode == "replay":
            self._run_agent_single_step(prompt, step.timeout)
        else:
            self._run_agent_with_timeout(prompt, step.timeout)

        # 2) 兜底后截图
        shot_error: Exception | None = None
        if step.screenshot_after and self.screenshot_manager:
            try:
                shot = self.screenshot_manager.capture(f"fallback_{step.action[:20]}")
                shots.append(shot.path)
            except Exception as exc:
                logger.warning("视觉兜底后截图失败: %s", exc)
                shot_error = exc

        # 3) 复检断言（命令断言仍用命令复检，不能改用视觉——判据本来就不是画面）
        if cmd_assertion.is_cmd_assertion(step.assertion):
            return self._run_cmd_assertion(step), shots
        # 兜底动作后没拿到新图，latest 是兜底前的画面，不能拿它判定：重拍一次，
        # 仍失败则抛出，由 _execute_step 判 ERROR（platform_failure），不判 FAILED。
        if shot_error is not None:
            try:
                shot = self.screenshot_manager.capture(  # type: ignore[union-attr]
                    f"fallback_retry_{step.action[:20]}"
                )
                shots.append(shot.path)
            except Exception as exc:  # noqa: BLE001
                raise _ScreenshotUnavailableError(
                    f"执行后截图失败，无法进行视觉断言: {shot_error}（重拍仍失败: {exc}）",
                    shots,
                ) from exc
        latest = (
            self.screenshot_manager.get_latest() if self.screenshot_manager else None
        )
        screenshot_b64 = latest.base64_content if latest else ""
        try:
            result = self.assertion_checker.check(screenshot_b64, step.assertion)
        except AssertionCheckError as exc:
            logger.warning("视觉兜底断言无法解析，保持坐标点击结论: %s", exc)
            return None, shots
        return result, shots

    def _run_adb_shortcut(self, action: str, timeout: int) -> int:
        """处理 @adb: 开头的快捷指令，跳过 PhoneAgent。

        支持以下几类:
          - keyevent : @adb:home / @adb:back / @adb:recent / @adb:volume_*
          - shell 序列(屏幕旋转等物理操作): @adb:rotate_landscape / @adb:rotate_portrait / @adb:rotate_auto
          - 整机重启: @adb:reboot
          - 桌面编辑模式: @adb:edit_mode
          - 手势导航上滑回桌面: @adb:swipe_up_home
          - 清引导弹窗: @adb:dismiss_popups
          - 超小模式复位: @adb:reset_display（标记=超小才动，切回标准模式）
          - 文本输入(往已聚焦的输入框打字): @adb:text <内容>
          - 冷启动应用(force-stop + 启动 + 焦点校验): @adb:launch <package> / @adb:launch action=<intent.action>
          - 文件传输: @adb:push <local_path> <remote_path> / @adb:pull <remote_path> <local_path>
          - 自定义 shell: @adb:shell <command>

        **大小写处理**：`raw_key` 仅用于匹配指令关键字（大小写不敏感，方便书写），
        `raw` 保留原始大小写供带参数的指令使用。二者必须分开 —— 早前把 `raw` 整体
        `.lower()` 会连参数一起转小写，导致：
            @adb:shell pm clear com.transsion.XOSLauncher
              → 实际执行 pm clear com.transsion.xoslauncher（包名不存在，静默失败）
            @adb:push D:\\Cases\\Test.apk /sdcard/Test.apk
              → 路径大小写被破坏，Linux 侧设备上直接找不到文件
        Android 包名、类名、文件路径都是大小写敏感的，这类破坏只在运行期暴露、
        且报错信息看不出真因，排查成本极高。

        返回 agent_steps（恒为 0，表示没有走大模型）。未识别的指令会抛出
        ValueError 由上层当普通错误捕获。
        """
        raw = action[len(ADB_SHORTCUT_PREFIX):].strip()
        if not raw:
            raise ValueError(f"无效的 @adb 指令: {action!r}")
        raw_key = raw.lower()      # 只用于无参数指令的关键字匹配

        adb_timeout = max(5, timeout)

        # 1) keyevent 类：@adb:home / @adb:back
        if raw_key in _ADB_KEYEVENT_MAP:
            self._adb_run(
                ["shell", "input", "keyevent", _ADB_KEYEVENT_MAP[raw_key]],
                adb_timeout, action,
            )
            time.sleep(0.5)
            return 0

        # 2) shell 序列类：屏幕旋转等物理操作
        if raw_key in _ADB_SHELL_SEQUENCES:
            for shell_args in _ADB_SHELL_SEQUENCES[raw_key]:
                self._adb_run(["shell", *shell_args], adb_timeout, action)
            # 旋转后等动画+重布局稳定,再交给后续断言截图
            time.sleep(1.5)
            return 0

        # 3) 整机重启类：@adb:reboot
        if raw_key in _ADB_REBOOT_KEYS:
            reboot_timeout = max(180, timeout)
            # 重启清空内存里的 crash buffer（dropbox 落盘保留），证据里提示 logcat 覆盖不全
            self._note_evidence_flag("reboot_in_window")
            self._reboot_and_wait(adb_timeout, reboot_timeout, action)
            return 0

        # 4) 桌面编辑模式类：@adb:edit_mode（长按桌面空白处进入编辑模式）
        if raw_key in _ADB_EDIT_MODE_KEYS:
            self._enter_edit_mode(adb_timeout, action)
            return 0

        # 4.5) 清引导弹窗类：@adb:dismiss_popups（刷机开机后的首次使用教程弹窗）
        if raw_key in _ADB_DISMISS_POPUP_KEYS:
            self._dismiss_popups(adb_timeout, action)
            return 0

        # 4.55) 超小模式复位类：@adb:reset_display（设备停在超小模式时切回标准模式，否则无操作）
        if raw_key in _ADB_RESET_DISPLAY_KEYS:
            self._ensure_standard_display(adb_timeout)
            return 0

        # 4.6) 手势导航上滑回桌面类：@adb:swipe_up_home
        if raw_key in _ADB_SWIPE_UP_HOME_KEYS:
            self._swipe_up_home(adb_timeout, action)
            return 0

        # 4.65) 冷启动应用类：@adb:launch <package> / @adb:launch action=<intent.action>
        # 同 @adb:text：判断用 raw_key 首 token，参数取 raw（包名/action 大小写敏感）。
        if raw_key.split(None, 1)[0] in _ADB_LAUNCH_KEYS:
            parts = raw.split(None, 1)
            arg = parts[1].strip() if len(parts) > 1 else ""
            self._launch_app(arg, timeout, action)
            return 0

        # 4.7) 文本输入类：@adb:text <内容>（往当前聚焦的输入框打字）
        # 用 split 取首个 token 判断，裸写 `@adb:text` 会走到 _input_text 里
        # 报「缺少参数」，而不是掉到末尾报「未支持的指令」误导排查方向。
        if raw_key.split(None, 1)[0] in _ADB_TEXT_KEYS:
            parts = raw.split(None, 1)
            content = parts[1].strip() if len(parts) > 1 else ""
            self._input_text(content, adb_timeout, action)
            return 0

        # 5) 文件传输类：@adb:push <local> <remote> / @adb:pull <remote> <local>
        # 带参数的指令漏写参数：给出「缺参数」而不是「未支持的指令」。
        # raw 已 strip 过，所以 "shell"/"push"/"pull" 后不可能残留空格，
        # 下面 startswith("shell ") 这类判断对裸关键字一律为假 —— 不单独拦的话
        # 会掉到函数末尾报「未支持的 @adb 指令」，而用户明明写的是支持的指令、
        # 只是忘了参数，照着报错去查会完全跑偏。
        if raw_key in ("shell", "push", "pull"):
            raise ValueError(
                f"@adb:{raw_key} 缺少参数: {action!r}（"
                f"用法 @adb:shell <command> / @adb:push <local> <remote> / "
                f"@adb:pull <remote> <local>）"
            )

        # 判断用 raw_key（大小写不敏感），取参数用 raw（保留原始大小写）
        if raw_key.startswith("push "):
            parts = raw[5:].strip().split(None, 1)
            if len(parts) != 2:
                raise ValueError(f"@adb:push 格式错误，应为 '@adb:push <local> <remote>': {action!r}")
            local_path, remote_path = parts
            local_path = self._resolve_local_path(local_path, action)
            self._adb_run(["push", local_path, remote_path], adb_timeout, action)
            return 0

        if raw_key.startswith("pull "):
            parts = raw[5:].strip().split(None, 1)
            if len(parts) != 2:
                raise ValueError(f"@adb:pull 格式错误，应为 '@adb:pull <remote> <local>': {action!r}")
            remote_path, local_path = parts
            # pull 的本地侧是**目标**路径。基准同样要对齐套件目录，否则产物会落到
            # 进程 CWD（Agent 工作区）而不是用例旁边，研发按用例路径去找会找不到。
            local_path = self._resolve_local_path(local_path, action)
            self._adb_run(["pull", remote_path, local_path], adb_timeout, action)
            return 0

        # 6) 自定义 shell 命令类：@adb:shell <command>
        if raw_key.startswith("shell "):
            shell_cmd = raw[6:].strip()
            if not shell_cmd:
                raise ValueError(f"@adb:shell 命令不能为空: {action!r}")
            self._adb_run(["shell", shell_cmd], adb_timeout, action)
            time.sleep(0.5)
            return 0

        raise ValueError(f"未支持的 @adb 指令: {action!r}")

    def _resolve_local_path(self, local_path: str, action: str) -> str:
        """把 @adb:push/pull 的**本地侧**相对路径按套件目录解析成绝对路径。

        为什么必须做这层解析（实测踩过）：原实现把 local_path 原样透传给 adb，
        于是相对路径的基准是**进程 CWD**。用例里写 `smoke/xxx.mp4` 时：
          - 研发的心智模型是"相对我这份 cases.yaml 所在目录"；
          - 实际却相对执行器的工作目录 —— 插件跑在 Agent 的 working_directory 下，
            与用例目录毫无关系，于是报
                adb: error: cannot stat 'smoke/xxx.mp4': No such file or directory
            而文件明明就在用例旁边（`base/smoke/smoke_brightness_sample.mp4` 实测
            84KB 确实存在）。这个错误信息指向"文件缺失"，会把人带到"素材没同步到
            NAS"的错方向上查，实际是路径基准错了。

        基准选 ``self._suite_dir``（run_suite 里设为套件文件所在目录），与
        ``@case:`` 变量替换查 credentials.yaml 的基准一致 —— 同一份用例里
        两种相对路径不该有两套基准。

        **绝对路径原样返回**：用例显式写死绝对路径时不该被改写（少数场景要引用
        机器上的固定素材）。Windows 盘符路径（``D:\\x``）与 POSIX ``/x`` 都算绝对。

        **刻意不校验文件是否存在**：
          - push 的源文件不存在时 adb 自己会报 `cannot stat`，信息已经够用，
            真正缺的是"到底在哪儿找的"—— 那个由本方法解析出绝对路径来回答；
          - pull 的本地侧是尚不存在的**目标**路径，本就不该校验；
          - 提前 stat 还会把"NAS 偶发不可达"误判成"文件缺失"，反而制造噪声。
          - 另外它会打断只关心参数传递的既有测试（用 a.txt 之类占位路径）。

        Args:
            local_path: 用例里写的本地路径，可能是相对或绝对。
            action: 原始 action 文本，仅用于报错时定位是哪一步。

        Returns:
            解析后的路径（相对路径解析为绝对；绝对路径原样返回）。

        Raises:
            ValueError: 路径为空时。
        """
        raw = (local_path or "").strip()
        if not raw:
            raise ValueError(f"@adb 指令的本地路径不能为空: {action!r}")

        # 用 os.path 而非 pathlib：本模块通篇 os.path（含 _suite_dir 的赋值），
        # 混两套 API 只会让人多猜一次。
        if os.path.isabs(raw):
            return raw

        # 套件目录未知（直接调 run_case 而没走 run_suite 的单测/嵌入式调用）时
        # 退回 CWD，与改动前行为一致，不因缺基准而直接失败。
        base = self._suite_dir or os.getcwd()
        resolved = os.path.abspath(os.path.join(base, raw))
        logger.debug("@adb 本地路径解析: %r → %s（基准 %s）", raw, resolved, base)
        return resolved

    def _input_text(self, content: str, timeout: int, action: str) -> None:
        """往当前聚焦的输入框注入文本（`adb shell input text`，不走大模型）。

        调用前必须已有输入框处于聚焦态（前一步点开搜索框等）。本方法不做聚焦，
        也无法判断有没有聚焦 —— 没聚焦时 `input text` 会把字符当按键丢给当前
        窗口，通常什么也不发生，所以**下一步的断言是唯一的兜底**，用例里别省。

        限制与转义规则详见模块顶部 `_ADB_TEXT_KEYS` 处的说明。
        """
        if not content:
            raise ValueError(
                f"@adb:text 缺少参数: {action!r}（用法 @adb:text <要输入的内容>）"
            )
        if not content.isascii():
            raise ValueError(
                f"@adb:text 只支持 ASCII 文本，当前内容含非 ASCII 字符: {content!r}"
                "（Android 原生 input text 打不了中文等多字节字符且不报错，"
                "需要中文请改用 ADBKeyboard，或把这步退回 AI 自然语言步骤）"
            )
        if "'" in content:
            raise ValueError(
                f"@adb:text 内容不能包含单引号: {content!r}"
                "（内容会用单引号包给设备端 shell，内含单引号会破坏引号配对）"
            )

        # 空格转 %s：`input text` 的既定约定，不转会被 adb 拼命令时截断
        payload = content.replace(" ", "%s")
        self._adb_run(
            ["shell", "input", "text", f"'{payload}'"], timeout, action,
        )
        logger.info("@adb:text 已输入 %d 个字符: %r", len(content), content)
        settle_ms = _env_int("AUTOGLM_INPUT_TEXT_SETTLE_MS", _INPUT_TEXT_SETTLE_MS)
        time.sleep(settle_ms / 1000)

    def _launch_app(self, arg: str, timeout: int, action: str) -> None:
        """@adb:launch：force-stop 后冷启动应用，并确认焦点落到目标包。

        两种语法（参数大小写原样保留，包名/action 都是大小写敏感的）：
          - `@adb:launch <package>`：启动桌面入口 Activity
            （resolve-activity LAUNCHER 取组件 → `am start -W -n`；解析不到退回 monkey）
          - `@adb:launch action=<intent.action>`：按 action 直达页面（`am start -W -a`）

        action 形式**解析不到目标包时直接判 ERROR**，不"照样 am start"：
        这条指令的承诺是「冷启动 + 焦点校验」，不知道包名两件事都做不到 ——
        既 force-stop 不了（可能回到旧子页面），也判断不了焦点对不对，
        放行只会让问题拖到断言阶段才以"画面不对"的形式暴露。解析到系统选择器
        （包名 `android`，即多个应用都能处理该 action）同理判 ERROR。
        """
        if not arg:
            raise ValueError(
                f"@adb:launch 缺少参数: {action!r}"
                "（用法 @adb:launch <package> 或 @adb:launch action=<intent.action>）"
            )
        if len(arg.split()) != 1:
            raise ValueError(
                f"@adb:launch 格式错误，只接受一个参数: {action!r}"
                "（用法 @adb:launch <package> 或 @adb:launch action=<intent.action>）"
            )
        adb_timeout = max(5, timeout)
        deadline = time.time() + adb_timeout

        intent_action = ""
        if arg.lower().startswith("action="):
            intent_action = arg[len("action="):]
            if not _INTENT_ACTION_RE.match(intent_action):
                raise ValueError(
                    f"@adb:launch 的 intent action 不合法: {intent_action!r}"
                    "（形如 action=android.settings.SOUND_SETTINGS）"
                )
            component = self._resolve_activity(["-a", intent_action], adb_timeout, action)
            if not component:
                raise RuntimeError(
                    f"@adb:launch 无法解析 intent action {intent_action} 对应的 Activity"
                    "（resolve-activity 无匹配），该设备上可能不存在此页面"
                )
            package = component.split("/", 1)[0]
            if package == "android":
                raise RuntimeError(
                    f"@adb:launch action={intent_action} 匹配到多个应用（系统选择器 {component}），"
                    "无法确定目标包，请改用 @adb:launch <package>"
                )
        else:
            if not _PACKAGE_NAME_RE.match(arg):
                raise ValueError(
                    f"@adb:launch 包名不合法: {arg!r}"
                    "（形如 com.android.settings；按 action 启动请写 action=<intent.action>）"
                )
            package = arg
            component = self._resolve_activity(
                ["-a", "android.intent.action.MAIN",
                 "-c", "android.intent.category.LAUNCHER", package],
                adb_timeout, action,
            )

        # Crash 证据：运行期登记被测包（force-stop 前，启动失败也算被测对象）
        self._note_evidence_package(package, "launch")

        # 冷启动：先杀掉（含后台 task 栈），避免回到上一条用例留下的子页面
        self._adb_run(["shell", "am", "force-stop", package], adb_timeout, action)

        if intent_action:
            out = self._adb_run(
                ["shell", "am", "start", "-W", "-a", intent_action], adb_timeout, action,
            )
        elif component:
            # 组件名可能含 `$`（内部类），adb shell 会把参数拼成一条命令交给设备端 sh，
            # 不加单引号 `$Xxx` 会被展开成空串
            out = self._adb_run(
                ["shell", "am", "start", "-W", "-n", f"'{component}'"], adb_timeout, action,
            )
        else:
            logger.info("@adb:launch %s 未解析到 LAUNCHER 组件，退回 monkey 启动", package)
            try:
                out = self._adb_run(
                    ["shell", "monkey", "-p", package,
                     "-c", "android.intent.category.LAUNCHER", "1"],
                    adb_timeout, action,
                )
            except RuntimeError as exc:
                raise RuntimeError(
                    f"@adb:launch {package} 启动失败：未找到桌面入口 Activity"
                    f"（应用未安装或没有 LAUNCHER 入口）: {exc}"
                ) from exc
            if "monkey aborted" in out or "No activities found" in out:
                raise RuntimeError(
                    f"@adb:launch {package} 启动失败：未找到桌面入口 Activity"
                    f"（应用未安装或没有 LAUNCHER 入口）: {out[-200:]}"
                )
        if "Error" in out:
            raise RuntimeError(f"@adb:launch 启动失败 ({action}): {out[-300:]}")

        self._wait_focus_package(package, deadline, action)
        logger.info("@adb:launch 已冷启动 %s，焦点已落到目标包", package)
        settle_ms = _env_int("AUTOGLM_LAUNCH_SETTLE_MS", _LAUNCH_SETTLE_MS)
        time.sleep(settle_ms / 1000)

    def _resolve_activity(self, intent_args: list[str], timeout: int, action: str) -> str:
        """`cmd package resolve-activity --brief <intent>`，返回 `pkg/cls`，解析不到返回空串。

        输出形如（实测）::

            priority=1 preferredOrder=0 match=0x108000 specificIndex=-1 isDefault=true
            com.android.settings/.Settings$SoundSettingsActivity

        无匹配时是 `No activity found`。取最后一行能匹配组件格式的那行。
        """
        try:
            out = self._adb_run(
                ["shell", "cmd", "package", "resolve-activity", "--brief", *intent_args],
                timeout, action,
            )
        except RuntimeError as exc:
            logger.warning("@adb:launch resolve-activity 失败: %s", exc)
            return ""
        for line in reversed((out or "").splitlines()):
            line = line.strip()
            if _COMPONENT_RE.match(line):
                return line
        return ""

    def _wait_focus_package(self, package: str, deadline: float, action: str) -> None:
        """轮询 mCurrentFocus 直到焦点窗口属于 package；到 deadline 仍不成立抛 RuntimeError。

        至少读一次焦点（命令本身耗时可能已吃掉大部分 timeout）。
        """
        last = ""
        while True:
            try:
                last = self._adb_run(
                    ["shell", "dumpsys window | grep -m 1 mCurrentFocus; true"],
                    10, action,
                ).strip()
            except RuntimeError as exc:
                last = f"<读取焦点失败: {exc}>"
            match = _FOCUS_PACKAGE_RE.search(last)
            if match and match.group(1) == package:
                return
            if time.time() >= deadline:
                break
            time.sleep(_LAUNCH_FOCUS_POLL_SEC)

        low = last.lower()
        hint = ""
        if "keyguard" in low:
            hint = "（焦点被锁屏 keyguard 占用，设备可能未解锁）"
        elif any(h in low for h in _NOTIFICATION_SHADE_WINDOW_HINTS):
            hint = "（焦点被通知栏/快捷设置面板 NotificationShade 占用，可能锁屏未解锁或通知栏展开）"
        actual = match.group(1) if match else (last or "<空>")
        raise RuntimeError(
            f"@adb:launch 启动后焦点未落到目标包: 期望 {package}，实际焦点 {actual}{hint}"
        )

    def _enter_edit_mode(self, timeout: int, action: str) -> None:
        """长按桌面空白处进入编辑模式（动态适配分辨率，自动避开控件）。

        用 `input swipe x y x y duration` 在同一点按住 duration 毫秒模拟长按。
        落点优先用 `uiautomator dump` 识别出的真实空白点（避开顶部智能建议卡片
        等组件）；dump 失败或没找到时回退到固定比例落点（默认 x 居中、y≈18%）。
        落点比例、时长、是否启用自动识别均可用环境变量覆盖
        （详见模块顶部 AUTOGLM_EDIT_MODE_* 说明）。
        """
        width, height = self._get_screen_size(timeout, action)
        longpress_ms = _env_int("AUTOGLM_EDIT_MODE_LONGPRESS_MS", _EDIT_MODE_LONGPRESS_MS)

        x = y = None
        if _env_bool("AUTOGLM_EDIT_MODE_AUTO_BLANK", True):
            point = self._find_blank_point(width, height, timeout, action)
            if point is not None:
                x, y = point
                logger.info("@adb:edit_mode 自动识别空白点: (%d, %d)", x, y)

        if x is None:
            # 回退：固定比例落点（环境变量可覆盖）
            x_ratio = _env_float("AUTOGLM_EDIT_MODE_X_RATIO", _EDIT_MODE_X_RATIO)
            y_ratio = _env_float("AUTOGLM_EDIT_MODE_Y_RATIO", _EDIT_MODE_Y_RATIO)
            x = int(width * x_ratio)
            y = int(height * y_ratio)
            logger.info("@adb:edit_mode 使用固定比例落点: (%d, %d)", x, y)

        self._adb_run(
            [
                "shell", "input", "swipe",
                str(x), str(y), str(x), str(y), str(longpress_ms),
            ],
            timeout, action,
        )
        # 等编辑模式动画稳定,再交给后续步骤/断言
        time.sleep(1.5)

    def _swipe_up_home(self, timeout: int, action: str) -> None:
        """手势导航「从底部上滑回桌面」（分辨率无关，起点紧贴屏幕最下沿）。

        用 `input swipe` 从屏底最下沿滑到屏幕中部。起点 y 必须落在屏高 99% 以上，
        否则系统不把它识别为导航手势、滑动完全无效（实测从屏幕中部滑无任何反应）。
        比例、时长可用环境变量覆盖（详见模块顶部 AUTOGLM_SWIPE_UP_HOME_* 说明）。
        """
        width, height = self._get_screen_size(timeout, action)
        start_y_ratio = _env_float(
            "AUTOGLM_SWIPE_UP_HOME_START_Y_RATIO", _SWIPE_UP_HOME_START_Y_RATIO
        )
        end_y_ratio = _env_float(
            "AUTOGLM_SWIPE_UP_HOME_END_Y_RATIO", _SWIPE_UP_HOME_END_Y_RATIO
        )
        duration_ms = _env_int(
            "AUTOGLM_SWIPE_UP_HOME_DURATION_MS", _SWIPE_UP_HOME_DURATION_MS
        )

        x = width // 2
        # clamp 到屏内最后一行像素，避免 ratio=1.0 时 y 越界
        start_y = min(int(height * start_y_ratio), height - 1)
        end_y = int(height * end_y_ratio)
        logger.info(
            "@adb:swipe_up_home 上滑回桌面: (%d, %d) -> (%d, %d) dur=%dms",
            x, start_y, x, end_y, duration_ms,
        )
        self._adb_run(
            [
                "shell", "input", "swipe",
                str(x), str(start_y), str(x), str(end_y), str(duration_ms),
            ],
            timeout, action,
        )
        # 等手势动画 + Launcher 重绘稳定,再交给后续断言截图
        time.sleep(_SWIPE_UP_HOME_SETTLE_SEC)

    def _find_blank_point(
        self, width: int, height: int, timeout: int, action: str
    ) -> tuple[int, int] | None:
        """通过 uiautomator dump 识别一个安全的桌面空白点。

        返回离所有控件边缘最远的候选网格点 (x, y)；dump/解析失败或所有候选
        都贴近控件时返回 None，由上层回退到固定比例落点。
        """
        rects = self._dump_widget_rects(width, height, timeout, action)
        if not rects:
            return None

        def clearance(px: int, py: int) -> float:
            """该点到最近控件的间距：在控件内返回负数，否则返回到最近边缘的距离。"""
            min_gap = float("inf")
            for (x1, y1, x2, y2) in rects:
                if x1 <= px <= x2 and y1 <= py <= y2:
                    return -1.0  # 落在控件内，直接判定不安全
                # 点到矩形的最短距离
                dx = max(x1 - px, 0, px - x2)
                dy = max(y1 - py, 0, py - y2)
                gap = (dx * dx + dy * dy) ** 0.5
                if gap < min_gap:
                    min_gap = gap
            return min_gap

        best: tuple[float, int, int] | None = None
        for ry in _EDIT_MODE_SEARCH_Y_RATIOS:
            for rx in _EDIT_MODE_SEARCH_X_RATIOS:
                px = int(width * rx)
                py = int(height * ry)
                gap = clearance(px, py)
                if gap < _EDIT_MODE_MIN_CLEARANCE:
                    continue
                if best is None or gap > best[0]:
                    best = (gap, px, py)
        if best is None:
            return None
        return best[1], best[2]

    def _dump_widget_rects(
        self, width: int, height: int, timeout: int, action: str
    ) -> list[tuple[int, int, int, int]]:
        """`uiautomator dump` 当前界面，解析所有控件 bounds 矩形。

        过滤掉面积接近全屏的容器（不算遮挡）。任何异常都吞掉并返回空列表，
        让上层安全回退到固定比例落点。
        """
        try:
            # uiautomator dump 到设备临时文件再 cat 出来：直接 dump 到 /dev/tty
            # 在 adb 非交互模式下拿不到内容，必须落文件再读。用单条 shell 串联，
            # 末尾 rm 清理，避免在设备上留下临时文件。
            remote = _EDIT_MODE_DUMP_REMOTE
            out = self._adb_run(
                [
                    "shell",
                    f"uiautomator dump {remote} >/dev/null 2>&1; "
                    f"cat {remote}; rm -f {remote}",
                ],
                timeout, action,
            )
        except Exception as exc:
            logger.warning("uiautomator dump 失败，回退固定落点: %s", exc)
            return []

        full_area = width * height
        rects: list[tuple[int, int, int, int]] = []
        for m in re.finditer(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]", out):
            x1, y1, x2, y2 = (int(g) for g in m.groups())
            if x2 <= x1 or y2 <= y1:
                continue
            if (x2 - x1) * (y2 - y1) >= full_area * _EDIT_MODE_CONTAINER_AREA_RATIO:
                continue  # 全屏容器不计入遮挡
            rects.append((x1, y1, x2, y2))
        return rects



    def _dismiss_popups(
        self, timeout: int, action: str, *, texts: tuple[str, ...] | None = None
    ) -> int:
        """清掉当前界面的引导/教程弹窗，返回实际点掉的个数。

        刷机 + 跳 OOBE 后 Launcher 等应用仍会弹首次使用引导（实测："How can I move
        icons in bulk?" + Skip/Next）。弹窗盖在桌面上会让后续步骤全部点空、断言判否，
        是典型的环境噪声导致的假失败。

        策略：`uiautomator dump` 找可点击且文案命中关闭词的控件 → 点其中心 → 重复至
        无弹窗（教程会连环出现）。**找不到已知关闭按钮就什么都不做** —— 不盲按 BACK，
        因为 BACK 在某些界面会退出应用、把设备带到未预期状态，比留着弹窗更糟。

        Args:
            timeout: 单条 adb 命令超时。
            action: 日志用的动作名。
            texts: 关闭词表。缺省用全量 `_POPUP_DISMISS_TEXTS`（归位场景，
                此时屏幕应是干净桌面，误触风险低）；**用例执行途中必须显式传
                `_MODAL_DISMISS_TEXTS_STRICT`** —— 业务界面上满屏正常按钮，
                全量表里的 `ok`/`start`/`done` 会误命中。

        Returns:
            实际点掉的弹窗个数。调用方可据此判断"到底清掉了没有"
            （断言判否后的复检要靠它决定是否值得重判一次）。

        全程异常吞掉：这是环境清理的尽力而为，不该因为它失败而让用例判错。
        """
        dismissed = 0
        for round_no in range(_POPUP_MAX_ROUNDS):
            hit = self._find_dismiss_button(timeout, action, texts=texts)
            if hit is None:
                break
            x, y, label = hit
            try:
                self._adb_run(
                    ["shell", "input", "tap", str(x), str(y)], timeout, action
                )
            except Exception as exc:  # noqa: BLE001 - 清理失败不该影响用例结论
                logger.warning("点击弹窗关闭按钮失败: %s", exc)
                break
            dismissed += 1
            logger.info(
                "已清理引导弹窗[%d/%d]：点击 '%s' @(%d,%d)",
                round_no + 1, _POPUP_MAX_ROUNDS, label, x, y,
            )
            time.sleep(1.0)  # 等弹窗关闭动画 + 下一个弹窗（若有）渲染出来
        if dismissed:
            logger.info("弹窗清理完成，共关闭 %d 个", dismissed)
        return dismissed

    def _find_dismiss_button(
        self, timeout: int, action: str, *, texts: tuple[str, ...] | None = None
    ) -> tuple[int, int, str] | None:
        """dump 控件树，找出优先级最高的"关闭弹窗"按钮中心点。

        返回 (x, y, 命中文案)；没有弹窗或 dump 失败返回 None。
        按词表顺序取优先级（Skip 优先于 OK，绝不匹配 Next）。
        `texts` 缺省全量 `_POPUP_DISMISS_TEXTS`；执行途中应传收窄表。
        """
        try:
            xml = self._adb_run(
                [
                    "shell",
                    f"uiautomator dump {_POPUP_DUMP_REMOTE} >/dev/null 2>&1; "
                    f"cat {_POPUP_DUMP_REMOTE}; rm -f {_POPUP_DUMP_REMOTE}",
                ],
                timeout, action,
            )
        except Exception as exc:  # noqa: BLE001 - dump 失败视为无弹窗
            logger.warning("弹窗检测 dump 失败，跳过清理: %s", exc)
            return None

        nodes = self._parse_clickable_texts(xml)
        if not nodes:
            return None

        # 按关闭词优先级找：外层循环走关键词，保证 Skip 比 OK 先被选中
        for keyword in (texts or _POPUP_DISMISS_TEXTS):
            for label, (x1, y1, x2, y2) in nodes:
                if self._label_matches_dismiss_keyword(label, keyword):
                    return (x1 + x2) // 2, (y1 + y2) // 2, label
        return None

    @staticmethod
    def _label_matches_dismiss_keyword(label: str, keyword: str) -> bool:
        """判断控件文案是否命中某个"关闭弹窗"关键词。

        **ASCII 关键词必须按词边界匹配，不能用子串**（实测的误触）：
        `_POPUP_DISMISS_TEXTS` 里有 `ok` / `start` / `done` 这种极短的词，
        而用例前归位（`_reset_to_home`）会拿这张表扫**全屏所有可点击控件**。
        应用抽屉里有 57 个带文字的可点击控件，`"ok" in "facebook"` 成立 →
        框架把 `Facebook` 当成弹窗按钮点掉，设备从桌面被点进 Facebook
        （实测日志：`[1/3] ... 'Facebook' @(738,1815)`，焦点由 QuickstepLauncher
        变成 com.facebook.appmanager/...StubInstallActivity）。
        下一条用例的起点就此被破坏 —— 归位机制反而制造了它要解决的问题。
        误触是偶发的（取决于归位那一刻屏幕上有没有含 ok 的应用名），
        复跑常常又是好的，因此极难定位。

        用 `\b` 词边界而不是全等：真实弹窗按钮文案常带标点或修饰词
        （`OK, got it`、`Skip >`），全等会把它们漏掉。
        `\bok\b` 能命中 `OK, got it`，不会命中 `Facebook`。

        中文关键词保留子串匹配：中文没有空格分词，`\b` 对 CJK 不成立；
        且中文词较长（`知道了` / `以后再说`），误命中风险远低于两字母英文词。
        """
        text = label.strip().lower()
        if not text or not keyword:
            return False
        # 关键词含非 ASCII（中文/全角符号如 ×）→ 子串匹配
        if not keyword.isascii():
            return keyword in text
        # 纯符号类 ASCII 关键词（如 ×）没有词边界语义，退回子串
        if not any(ch.isalnum() for ch in keyword):
            return keyword in text
        return re.search(rf"\b{re.escape(keyword)}\b", text) is not None

    @staticmethod
    def _parse_clickable_texts(xml: str) -> list[tuple[str, tuple[int, int, int, int]]]:
        """从 uiautomator XML 里抽出「可点击 + 有文案」的控件 (文案, bounds)。

        文案取 text，为空时回退 content-desc（很多图标按钮只有 content-desc）。
        只要 clickable=true 的节点：不可点的纯文本标题不该被当成按钮。
        """
        results: list[tuple[str, tuple[int, int, int, int]]] = []
        for m in re.finditer(r"<node\b[^>]*/?>", xml or ""):
            tag = m.group(0)
            if 'clickable="true"' not in tag:
                continue
            text_m = re.search(r'\btext="([^"]*)"', tag)
            desc_m = re.search(r'\bcontent-desc="([^"]*)"', tag)
            label = (text_m.group(1) if text_m else "") or (
                desc_m.group(1) if desc_m else ""
            )
            if not label.strip():
                continue
            b = re.search(r'\bbounds="\[(\d+),(\d+)\]\[(\d+),(\d+)\]"', tag)
            if not b:
                continue
            x1, y1, x2, y2 = (int(g) for g in b.groups())
            if x2 <= x1 or y2 <= y1:
                continue
            results.append((label, (x1, y1, x2, y2)))
        return results

    @staticmethod
    def _setup_starts_with_home(case: TestCase) -> bool:
        """用例 setup 首步是否已是 @adb:home（用于跳过重复归位）。"""
        setup = list(getattr(case, "setup", None) or [])
        if not setup:
            return False
        first = str(getattr(setup[0], "action", "") or "").strip().lower()
        return first in (f"{ADB_SHORTCUT_PREFIX}home", f"{ADB_SHORTCUT_PREFIX}home ")

    def _recover_device_readiness(self, result: Any) -> Any:
        """就绪预检未通过时先尝试恢复，再复检一次；返回最终结果。

        **为什么需要这一步**（实测踩过，2026-09-04 应用门禁 LK7KDEVA17000013）：
        预检判 `DEVICE_LOCKED (interactive=False keyguard=True provisioned=1 setup=1)`
        → 整套用例被 SKIPPED、一条都没跑。但 `provisioned=1 setup=1` 说明 OOBE 早过了，
        设备是健康的，只是**屏幕超时灭屏并落到锁屏页**。而框架自己就有
        `_reset_to_home()`（唤醒解锁 + 回桌面 + 清弹窗）—— 它在**每条用例前**都会跑，
        偏偏晚于这道门禁，等于"框架在自己有能力修复的前一刻先把整套用例毙了"。

        应用门禁场景尤其致命：它**不跑刷机插件**，设备就是上一轮用完的状态
        （灭屏/锁屏/停在别的应用），几乎必然撞上这个门禁。

        边界：
          * `device_readiness.py` 保持**只读**（它"绝不执行恢复动作"的定位是对的），
            恢复动作放在 runner —— 恢复能力本来就归 runner。
          * 只恢复"设备健康、只是状态不对"的分类；`DEVICE_OOBE` 不恢复：
            用户初始化没走完得靠刷机/跳 OOBE 流程，这里硬跑只会得到一堆假失败。
          * 只恢复**一次**，然后复检。复检仍未就绪就照旧拦截 —— 真坏的设备
            必须拦住，不能靠反复重试把问题拖成超时。
          * 恢复动作异常全部吞掉：恢复是尽力而为，抛出来会让整套用例变成崩溃而非
            SKIPPED，反而更难排查。
        """
        classification = getattr(result, "classification", "")
        # 卡死设备走卡死恢复（sleep-wake → 重启），常规归位救不回来。
        if classification == DEVICE_FROZEN:
            return self._recover_frozen_readiness(result)
        # DEVICE_OOBE 只在"已激活设备被用例改坏 flag"时恢复（见 _is_stale_oobe_state）；
        # 真·未走完 OOBE 的新机仍照旧不碰。
        stale_oobe = _is_stale_oobe_state(result, self.config.device_id)
        if classification not in _RECOVERABLE_READINESS_CLASSIFICATIONS and not stale_oobe:
            logger.warning(
                "设备就绪预检未通过（%s），该分类不做自动恢复（需刷机/跳 OOBE）",
                classification or "?",
            )
            return result

        if stale_oobe:
            logger.warning(
                "设备就绪预检未通过（%s），但已 boot_completed，且本轮曾观察到该设备已激活"
                "（或前台仍是桌面）—— 判定为用户初始化标记被用例改坏（而非真·未走完 OOBE），"
                "尝试恢复：回写 device_provisioned / user_setup_complete + 唤醒解锁回桌面",
                classification,
            )
            self._restore_oobe_flags()
        else:
            logger.warning(
                "设备就绪预检未通过（%s），尝试恢复：唤醒解锁 + 回桌面 + 清引导弹窗",
                classification,
            )
        try:
            self._reset_to_home()
        except Exception as exc:  # noqa: BLE001 - 恢复失败仍走复检，由复检定结论
            logger.warning("设备恢复动作失败: %s: %s", type(exc).__name__, exc)

        try:
            recovered = self.device_readiness_checker.check()  # type: ignore[union-attr]
        except Exception as exc:  # noqa: BLE001 - 复检异常时保留原结果，照旧拦截
            logger.warning("设备就绪复检异常: %s: %s", type(exc).__name__, exc)
            return result
        # 复检结果同样记档：回写成功后这台设备重新变成"已激活"，
        # 后续套件若再被改坏，仍能凭这条记录判出来。
        _note_provisioned_state(self.config.device_id, recovered)

        # 恢复过程留档：分类前后值 + 是否恢复成功，一起进诊断产物，
        # 否则报告里只看到最终 DEVICE_READY，看不出中间被救过一次。
        try:
            recovered.raw["recovery"] = {
                "attempted": True,
                "classification_before": classification,
                "classification_after": getattr(recovered, "classification", "?"),
                "recovered": bool(getattr(recovered, "ready", False)),
                # 明确区分两种恢复动作：排查时要能一眼看出这次是"只归位"还是
                # "回写了 OOBE 标记"（后者说明有用例把设备状态改坏了没清理）
                "action": (
                    "restore_oobe_flags + wake_and_unlock + home + dismiss_popups"
                    if stale_oobe
                    else "wake_and_unlock + home + dismiss_popups"
                ),
                "stale_oobe_restore": stale_oobe,
            }
        except Exception:  # noqa: BLE001 - 留档失败不影响结论
            pass

        if getattr(recovered, "ready", False):
            logger.info(
                "设备已恢复就绪（%s → %s），继续执行全部用例",
                classification, getattr(recovered, "classification", "?"),
            )
        else:
            logger.warning(
                "设备恢复后仍未就绪（%s → %s）",
                classification, getattr(recovered, "classification", "?"),
            )
        return recovered

    def _recover_frozen_readiness(self, result: Any) -> Any:
        """就绪预检判 DEVICE_FROZEN：走卡死恢复后复检一次，返回最终结果。

        LK7KDEVA17000029 实测：卡死设备原先被判 DEVICE_READY，连跑两轮白跑 34 条。
        现在先判不健康，再给一次恢复机会；开关关闭或复检仍不就绪就照旧整套跳过。
        """
        if not self._freeze_guard_enabled():
            logger.warning(
                "设备就绪预检判定卡死（%s），%s=0，不做恢复", DEVICE_FROZEN, _FREEZE_GUARD_ENV
            )
            return result
        raw = getattr(result, "raw", None) or {}
        event = self._recover_frozen_device("suite_readiness", raw.get("frozen_signals"))
        try:
            recovered = self.device_readiness_checker.check()  # type: ignore[union-attr]
        except Exception as exc:  # noqa: BLE001 - 复检异常时保留原结果，照旧拦截
            logger.warning("设备就绪复检异常: %s: %s", type(exc).__name__, exc)
            return result
        _note_provisioned_state(self.config.device_id, recovered)
        try:
            recovered.raw["recovery"] = {
                "attempted": True,
                "classification_before": DEVICE_FROZEN,
                "classification_after": getattr(recovered, "classification", "?"),
                "recovered": bool(getattr(recovered, "ready", False)),
                "action": "freeze_guard: " + " + ".join(
                    a["method"] for a in event.get("attempts", [])
                ),
                "recovery_result": event.get("recovery_result"),
                "evidence_dir": event.get("evidence_dir"),
            }
        except Exception:  # noqa: BLE001 - 留档失败不影响结论
            pass
        return recovered

    def _describe_readiness_skip(self) -> str:
        """整套因设备未就绪跳过时的 skip_reason 文案（带分类与关键采集值）。

        把判定依据一并写进去：光有分类名（DEVICE_OOBE）看不出是"真新机"还是
        "flag 被改坏"，而这两者的处理方式完全不同。
        """
        result = getattr(self, "_device_readiness_result", None)
        classification = str(getattr(result, "classification", "") or "UNKNOWN")
        if result is None:
            return f"{_SKIP_REASON_DEVICE_NOT_READY_PREFIX} 设备就绪预检未通过，本套件用例未执行"
        return (
            f"{_SKIP_REASON_DEVICE_NOT_READY_PREFIX} 设备就绪预检未通过（{classification}；"
            f"provisioned={getattr(result, 'device_provisioned', None)} "
            f"setup={getattr(result, 'user_setup_complete', None)} "
            f"keyguard={getattr(result, 'keyguard_locked', None)} "
            f"home={getattr(result, 'is_home_foreground', None)}），"
            "恢复后仍未就绪，本套件用例未执行"
        )

    def _restore_oobe_flags(self, timeout: int = 15) -> None:
        """把用户初始化标记回写成"已完成"（见 _ADB_OOBE_RESTORE_COMMANDS）。

        只在 `_is_stale_oobe_state` 判定为"已激活设备被改坏 flag"时调用 ——
        对真·未走完 OOBE 的新机写这些标记会跳过真实初始化流程，那是刷机插件的活。

        **逐条独立吞异常**：部分机型/权限下某条 settings 可能失败（如 secure 需
        WRITE_SECURE_SETTINGS），但只要 device_provisioned 写成功就足以让预检过关。
        整体抛出会让"尽力恢复"变成"整套崩溃"，比不恢复更糟。
        恢复是否真的成功不在这里判断 —— 由调用方的**复检**说话。
        """
        for args in _ADB_OOBE_RESTORE_COMMANDS:
            label = "@adb:" + " ".join(args[1:])
            try:
                self._adb_run(list(args), timeout, f"{label}(OOBE标记回写)")
            except Exception as exc:  # noqa: BLE001 - 逐条降级，不中断其余回写
                logger.warning("OOBE 标记回写失败 [%s]: %s: %s", label, type(exc).__name__, exc)

    def _reset_to_home(self, timeout: int = 15, *, skip_home: bool = False) -> None:
        """用例执行前把设备归位到干净桌面：清前台/后台残留应用 + 回桌面 + 清引导弹窗。

        为什么放在 runner 而不是只靠用例 YAML 写 setup：
          1. **覆盖存量用例** —— 已入库的 cases.yaml 不用逐条改就能受益；
          2. 弹窗清理逻辑复杂且每条用例都一样，重复写进 YAML 不现实；
          3. 前一条用例若异常退出（超时/崩在半途），设备可能停在任意界面，
             靠该用例自己的 teardown 归位并不可靠。

        `skip_home=True` 时只清弹窗、不重复按 home（用例 setup 自己已经写了 home）。
        异常全部吞掉：归位是尽力而为，不该因它失败而让用例判错。

        **唤醒+解锁必须在按 home 之前**（实测踩过，见 _wake_and_unlock）：
        灭屏/锁屏状态下 home 键无效，归位形同没做，后续步骤全在黑屏上操作。
        `skip_home=True` 时唤醒**照做** —— 用例 setup 里的 `@adb:home` 同样
        唤不醒灭屏设备，跳过唤醒等于把这个坑留给它。
        """
        # 先唤醒解锁：屏幕是灭的时候，后面所有归位动作都是空转。
        try:
            self._wake_and_unlock(timeout)
        except Exception as exc:  # noqa: BLE001
            logger.warning("用例前归位（唤醒解锁）失败: %s", exc)

        # 收起通知栏/快捷设置：展开的 shade 会占住 mCurrentFocus，让后续
        # `am start` + 焦点断言永远不成立（实测 app-recent 15 条全死在这里）。
        # 幂等，没展开时也无副作用，所以无条件做。
        try:
            self._collapse_status_bar(timeout)
        except Exception as exc:  # noqa: BLE001
            logger.warning("用例前归位（收起通知栏）失败: %s", exc)

        # 复位被改动的显示密度（超小模式残留）。放在 force-stop 之前：density 变化会让
        # 前台应用重建，复位后再清前台/后台才不会留下被重建的新进程。
        if _env_bool(
            "AUTOGLM_CASE_DISPLAY_RESET",
            bool(getattr(self.config, "case_display_reset", True)),
        ):
            try:
                self._ensure_standard_display(timeout)
            except Exception as exc:  # noqa: BLE001
                logger.warning("用例前归位（复位显示密度）失败: %s", exc)

        # 清掉前台残留应用：@adb:home 按不掉全屏游戏/immersive 应用，
        # 必须 force-stop（见 _HOME_RESET_KEEP_ALIVE_HINTS 的背景说明）。
        # 放在 home **之前**：先把占前台的 app 杀掉，再按 home 才能真正落到桌面。
        killed_foreground = ""
        try:
            killed_foreground = self._force_stop_foreground_app(timeout)
        except Exception as exc:  # noqa: BLE001
            logger.warning("用例前归位（清前台残留应用）失败: %s", exc)

        # 清掉「最近任务」里的后台应用：前台检查漏掉了已退到后台的 task 栈，
        # 下一条用例点图标/am start 会回到旧子页面（见 _RECENT_TASK_LINE_RE 处背景）。
        # skip_home=True 时照做 —— 用例 setup 里的 @adb:home 同样清不掉后台 task。
        # 开关：RunnerConfig.case_clear_recents，环境变量 AUTOGLM_CASE_CLEAR_RECENTS 覆盖。
        if _env_bool(
            "AUTOGLM_CASE_CLEAR_RECENTS",
            bool(getattr(self.config, "case_clear_recents", True)),
        ):
            try:
                self._clear_recent_apps(timeout, already_stopped=killed_foreground)
            except Exception as exc:  # noqa: BLE001
                logger.warning("用例前归位（清最近任务后台应用）失败: %s", exc)

        if not skip_home:
            try:
                self._adb_run(
                    ["shell", "input", "keyevent", _ADB_KEYEVENT_MAP["home"]],
                    timeout, "@adb:home(用例前归位)",
                )
                time.sleep(0.5)
            except Exception as exc:  # noqa: BLE001
                logger.warning("用例前归位（回桌面）失败: %s", exc)
        try:
            self._dismiss_popups(timeout, "@adb:dismiss_popups(用例前归位)")
        except Exception as exc:  # noqa: BLE001
            logger.warning("用例前归位（清弹窗）失败: %s", exc)

    def _read_display_mode(self, timeout: int = 15) -> str:
        """读 `system display_density_mode`：超小模式为 "2"；标准模式为 "1" 或键不存在（返回 ""）。

        读不到 / 输出异常一律按 ""（不是超小）处理 —— 拿不到结论就不下结论，不去乱点界面。
        """
        out = self._adb_run(
            ["shell", "settings", "get", _DISPLAY_MODE_NAMESPACE, _DISPLAY_MODE_KEY],
            timeout, "@adb:read_display_mode(用例前归位)",
        )
        value = (out or "").strip().splitlines()
        value = value[0].strip() if value else ""
        return "" if value.lower() == "null" else value

    def _ensure_standard_display(self, timeout: int = 15) -> bool:
        """设备停在超小模式时切回标准模式，返回是否做了复位。

        为什么放在框架层：超小模式用例（SF-202608-839657-01）第二次进显示设置页时点歪
        （"Display Size" 落到 "Screen Resolution"），它自己的 teardown 又依赖同一套界面，
        设备于是留在超小模式。后果（20261120 实测 CO9MDAYA17000002 / 04）：sw 超过 600dp
        被系统按大屏处理，Settings 变左右双栏、`@adb:back` 直接退回桌面，Messages 起成两栏，
        后续用例整批假失败；该用例的重试也从污染状态起步。标记持久化，下一轮 run 仍会中招。

        复位手段（真机逐项验证过，见上面 `_DISPLAY_MODE_*` 的背景说明）：
          1. 主路径：uiautomator 按**文字**定位「显示大小 → 标准模式」并点击（确定性代码，
             不经 AI，也不依赖坐标 —— 超小模式下 Settings 是双栏，坐标和标准模式差很多）。
             成功的判据是标记不再是 2。约 10 秒。
          2. 兜底（默认关）：界面路径失败时 `settings put` 标记=1 后整机重启（约 45 秒）。
             默认关闭，理由同 freeze_guard_reboot：无人值守机器上重启有丢 USB 链路的风险。
             开关 `RunnerConfig.case_display_reset_reboot` / 环境变量
             `AUTOGLM_CASE_DISPLAY_RESET_REBOOT=1`。
          `wm density reset`、`settings put` 单独改标记、切深浅色、wm density 抖动
          都实测过**无效**（应用配置仍是 240dpi），不要再用。

        所有失败都吞掉只告警：复位是尽力而为，不该因它让用例判错。
        """
        if self._read_display_mode(timeout) != _DISPLAY_MODE_MINI:
            return False

        logger.warning(
            "用例前归位：检测到设备停在超小模式（%s=%s），尝试切回标准模式",
            _DISPLAY_MODE_KEY, _DISPLAY_MODE_MINI,
        )
        try:
            self._restore_standard_display_via_settings(timeout)
        except Exception as exc:  # noqa: BLE001
            logger.warning("经 Settings 切回标准模式失败: %s", exc)
        if self._read_display_mode(timeout) != _DISPLAY_MODE_MINI:
            logger.info("已切回标准模式")
            return True

        if _env_bool(
            "AUTOGLM_CASE_DISPLAY_RESET_REBOOT",
            bool(getattr(self.config, "case_display_reset_reboot", False)),
        ):
            logger.warning("界面路径未能切回标准模式，标记置 1 后整机重启兜底")
            self._adb_run(
                ["shell", "settings", "put", _DISPLAY_MODE_NAMESPACE,
                 _DISPLAY_MODE_KEY, _DISPLAY_MODE_STANDARD],
                timeout, "@adb:reset_display(兜底:写标记)",
            )
            self._reboot_and_wait(timeout, max(180, timeout), "@adb:reset_display(兜底:重启)")
            self._wake_and_unlock(timeout)
            return self._read_display_mode(timeout) != _DISPLAY_MODE_MINI

        logger.warning(
            "仍停在超小模式：后续用例可能整批假失败。"
            "可开 AUTOGLM_CASE_DISPLAY_RESET_REBOOT=1 允许重启兜底，或人工切回标准模式",
        )
        return False

    def _restore_standard_display_via_settings(self, timeout: int = 15) -> None:
        """打开显示设置页，按文字点「显示大小」再点「标准模式」；关超小一般无确认弹窗。"""
        self._adb_run(
            ["shell", "am force-stop com.android.settings; "
                      "am start -W -a android.settings.DISPLAY_SETTINGS >/dev/null; true"],
            timeout, "@adb:reset_display(打开显示设置)",
        )
        time.sleep(2.0)
        for round_no in range(_DISPLAY_RESET_MAX_ROUNDS):
            nodes = self._dump_text_nodes(timeout, "@adb:reset_display(读界面)")
            standard = self._find_node_by_label(nodes, _STANDARD_MODE_LABELS)
            if standard is not None:
                self._adb_run(
                    ["shell", "input", "tap", str(standard[0]), str(standard[1])],
                    timeout, "@adb:reset_display(点标准模式)",
                )
                time.sleep(3.0)  # 等 switchMode 生效 + 标记落盘
                break
            entry = self._find_node_by_label(nodes, _DISPLAY_SIZE_LABELS)
            if entry is not None:
                self._adb_run(
                    ["shell", "input", "tap", str(entry[0]), str(entry[1])],
                    timeout, "@adb:reset_display(点显示大小)",
                )
                time.sleep(2.0)
                continue
            # 入口还没滚出来：上滑一屏。x 取 600 而不是右侧 —— 右侧有侧边手柄会吃掉手势。
            self._adb_run(
                ["shell", "input", "swipe", "600", "2300", "600", "700", "350"],
                timeout, "@adb:reset_display(上滑找入口)",
            )
            time.sleep(1.0)
        # 不把设置页带给下一条用例
        self._adb_run(
            ["shell", "am force-stop com.android.settings; true"],
            timeout, "@adb:reset_display(收尾)",
        )

    def _dump_text_nodes(self, timeout: int, action: str) -> list[tuple[str, tuple[int, int, int, int]]]:
        """uiautomator dump，返回所有带文字控件的 (文案, bounds)。dump/解析失败返回空列表。"""
        try:
            xml = self._adb_run(
                [
                    "shell",
                    f"uiautomator dump {_DISPLAY_RESET_DUMP_REMOTE} >/dev/null 2>&1; "
                    f"cat {_DISPLAY_RESET_DUMP_REMOTE}; rm -f {_DISPLAY_RESET_DUMP_REMOTE}",
                ],
                timeout, action,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("uiautomator dump 失败: %s", exc)
            return []
        return self._parse_text_nodes(xml or "")

    @staticmethod
    def _parse_text_nodes(xml: str) -> list[tuple[str, tuple[int, int, int, int]]]:
        """解析 uiautomator dump，取所有 text / content-desc 非空且 bounds 合法的控件。"""
        import xml.etree.ElementTree as ET

        begin = xml.find("<")
        if begin < 0:
            return []
        try:
            root = ET.fromstring(xml[begin:])
        except ET.ParseError:
            return []
        nodes: list[tuple[str, tuple[int, int, int, int]]] = []
        for node in root.iter("node"):
            label = (node.get("text") or node.get("content-desc") or "").strip()
            bounds = re.findall(r"\d+", node.get("bounds") or "")
            if label and len(bounds) == 4:
                x1, y1, x2, y2 = (int(v) for v in bounds)
                if x2 > x1 and y2 > y1:
                    nodes.append((label, (x1, y1, x2, y2)))
        return nodes

    @staticmethod
    def _find_node_by_label(nodes, labels: tuple[str, ...]) -> tuple[int, int] | None:
        """按整句相等（忽略大小写）找第一个命中的控件，返回中心点；没有返回 None。"""
        wanted = {w.casefold() for w in labels}
        for label, (x1, y1, x2, y2) in nodes:
            if label.casefold() in wanted:
                return (x1 + x2) // 2, (y1 + y2) // 2
        return None

    def _collapse_status_bar(self, timeout: int = 15) -> None:
        """收起通知栏 / 快捷设置面板。幂等，未展开时无副作用。

        为什么归位必须做这一步（run 3bb0a65e 实测）：展开的 shade 会占住
        `mCurrentFocus`，于是用例 setup 里 `am start` 拉起目标 Activity 后，
        `dumpsys window | grep mCurrentFocus` 读到的仍是 `NotificationShade`,
        焦点断言永远不成立。app-recent 的 15 条用例就这样全部死在 setup、
        一条都没跑到 Recent 的真实验证。

        `cmd statusbar collapse` 在部分机型不可用，失败一律忽略：
        归位是尽力而为，不该因为收不起通知栏就让用例判错。
        """
        self._adb_run(
            ["shell", "cmd statusbar collapse 2>/dev/null; true"],
            timeout, "@adb:collapse_status_bar(用例前归位)",
        )

    def _read_foreground_package(self, timeout: int = 15) -> str:
        """读当前前台窗口的包名。读不到 / 不是应用窗口时返回空串。

        用 `mCurrentFocus` 而不是 `dumpsys activity activities` 的 ResumedActivity：
        要判断的是"谁盖在最上面"，全屏游戏和 immersive 应用正是靠焦点窗口体现的。

        两种取不到包名的情况都返回空串（调用方据此不做 force-stop）：
          - `mCurrentFocus=null`（无焦点窗口）
          - `mCurrentFocus=Window{... NotificationShade}` —— 系统窗口没有包名，
            它由 `_collapse_status_bar` 负责，force-stop 无从下手。
        """
        out = self._adb_run(
            ["shell", "dumpsys window | grep -m 1 mCurrentFocus; true"],
            timeout, "@adb:read_foreground(用例前归位)",
        )
        text = (out or "").strip()
        if not text or "null" in text:
            return ""
        low = text.lower()
        if any(hint in low for hint in _NOTIFICATION_SHADE_WINDOW_HINTS):
            # 系统窗口没有包名，交给 _collapse_status_bar 处理。
            # 显式判掉而不是靠"正则匹配不到"落空：这一路是 app-recent 15 条失败的
            # 直接表现，日志里点明它才能一眼看出归位遇到的是 shade 而不是没读到。
            logger.debug("前台是通知栏/快捷设置面板，跳过 force-stop: %s", text[:120])
            return ""
        match = _FOCUS_PACKAGE_RE.search(text)
        if match:
            return match.group(1)
        return ""

    def _force_stop_foreground_app(self, timeout: int = 15) -> str:
        """前台是非白名单应用时 force-stop 它，返回被杀的包名（没杀返回空串）。

        为什么归位光按 home 不够（run 3bb0a65e，Launcher 套件连废 5 条用例）：
        AI 在 a-z 抽屉页视觉兜底时误点启动了 Mobile Legends，之后 5 分钟、5 条用例
        的截图全是游戏画面。期间每条用例归位都发了 `@adb:home`，一次都没退出去 ——
        全屏游戏用 immersive 模式并拦截 HOME 键，按键按不掉它。

        白名单 `_HOME_RESET_KEEP_ALIVE_HINTS` 只保留"杀了会破坏归位本身"的进程
        （桌面/SystemUI/输入法），其余一律清掉：归位的语义就是"回到干净桌面"，
        此刻前台还有别的 app 就是上一条用例的残留。

        返回值供单测与日志用；异常上抛给 `_reset_to_home`（它已 try 住只记日志）。
        """
        package = self._read_foreground_package(timeout)
        if not package:
            return ""
        if _is_keep_alive_package(package):
            return ""
        self._adb_run(
            ["shell", "am", "force-stop", package],
            timeout, f"@adb:force-stop {package}(用例前归位)",
        )
        logger.info("用例前归位：清掉前台残留应用 %s", package)
        time.sleep(0.5)  # 等进程退出，避免紧接着的 home 又落回它的界面
        return package

    def _clear_recent_apps(self, timeout: int = 15, *, already_stopped: str = "") -> list[str]:
        """force-stop「最近任务」里所有非白名单的后台应用，返回被清理的包名列表。

        为什么光杀前台不够（16306705AR100136 实测）：teardown 的 `@adb:home` 让应用
        退到后台、task 栈停在子页面，此时前台是 launcher，`_force_stop_foreground_app`
        一个都不杀；`dumpsys activity recents` 里却还有 12 个后台 task（Settings 停在
        `Settings$DisplaySettingsActivity`）。下一条用例一点图标就回到那个子页面。

        - 包名取 `realActivity={pkg/cls}`，排除 `type=home` task、
          `_HOME_RESET_KEEP_ALIVE_HINTS` 白名单与 ADBKeyboard；
        - 多个包合并成**一次** `adb shell`（`am force-stop a; am force-stop b; ...`），
          总超时不超过 `_RECENTS_CLEAR_TIMEOUT_SEC`；
        - `already_stopped`：本轮归位已杀过的前台包，不重复杀。

        异常上抛给 `_reset_to_home`（它已 try 住只记 warning）。
        """
        out = self._adb_run(
            ["shell", "dumpsys activity recents; true"],
            timeout, "@adb:read_recents(用例前归位)",
        )
        packages = _parse_recent_task_packages(out)
        if not packages:
            logger.debug("用例前归位：最近任务里没有可解析的后台应用")
            return []
        targets = [
            p for p in packages
            if p != already_stopped
            and _PACKAGE_NAME_RE.match(p)
            and p.lower() not in _RECENTS_CLEAR_EXCLUDE_PACKAGES
            and not _is_keep_alive_package(p)
        ][:_RECENTS_CLEAR_MAX_PACKAGES]
        if not targets:
            logger.debug("用例前归位：最近任务里只有白名单应用，无需清理: %s", packages)
            return []
        shell_cmd = "; ".join(f"am force-stop {p}" for p in targets)
        self._adb_run(
            ["shell", shell_cmd],
            min(max(5, timeout), _RECENTS_CLEAR_TIMEOUT_SEC),
            "@adb:force-stop recents(用例前归位)",
        )
        logger.info(
            "用例前归位：清理最近任务里的后台应用 %d 个: %s",
            len(targets), ", ".join(targets),
        )
        time.sleep(0.5)  # 等进程退出
        return targets

    def _wake_and_unlock(self, timeout: int = 15) -> None:
        """确保屏幕亮起且已解锁（无密码锁屏场景）。

        **为什么必须有这一步**（实测的连带失败）：一条 AOD 用例执行
        `input keyevent 26`(POWER) 熄屏后等 AOD，AOD 没起来，屏幕就停在纯黑灭屏；
        它的 teardown 虽然发了 `keyevent 224`(WAKEUP)，但**只唤醒不解锁**，
        亮屏后停在锁屏页。随后 4 条用例全部失败：
          - 2 条断言判否，裁判解释是"当前截图为纯黑色"；
          - 2 条卡在第 1 步的滑动手势上各 6 分钟 —— AI Agent 看不到任何 UI，
            反复重试直到超时。单条用例烧掉 6 分钟且最终判错。
        原来的归位只按 home + 清弹窗，这两者在灭屏/锁屏下都是空转。

        动作顺序与理由：
          1. `KEYCODE_WAKEUP`(224) 而不是 `KEYCODE_POWER`(26) —— POWER 是**开关**，
             屏幕本来亮着时按它会把屏幕关掉，正好制造出想避免的黑屏；
             WAKEUP 是幂等的"唤醒"，已亮屏时无副作用。
          2. `wm dismiss-keyguard` 解锁。无密码设备直接进桌面；有密码设备会停在
             密码页 —— 那种设备本就不适合跑无人值守冒烟，这里不尝试输密码。
          3. 复查 `mScreenState`，仍非 ON 时补一次 WAKEUP。少数机型首次 WAKEUP
             会被 dream/doze 状态吃掉。

        异常不抛：归位是尽力而为，调用方已用 try 包住；这里只记日志。
        """
        self._adb_run(
            ["shell", "input", "keyevent", _ADB_KEYEVENT_MAP["wakeup"]],
            timeout, "@adb:wakeup(用例前归位)",
        )
        time.sleep(0.5)
        # 解锁。`wm dismiss-keyguard` 对无密码锁屏可直接进桌面。
        # **管道/分号必须放在单个字符串里**：_adb_run 走 subprocess 不带 shell=True，
        # 拆成 ["wm","dismiss-keyguard",";","true"] 会把 ";" "true" 当字面参数传给
        # adb，而不是 shell 语法。`; true` 是为了机型不支持该命令时不因非 0 退出码
        # 触发 check=True 抛异常。
        self._adb_run(
            ["shell", "wm dismiss-keyguard 2>/dev/null; true"],
            timeout, "@adb:dismiss_keyguard(用例前归位)",
        )
        time.sleep(0.5)

        # 复查屏幕状态：少数机型从 doze/dream 出来时首次 WAKEUP 不生效。
        # 同样把管道写进单字符串；grep 无命中会返回 1，故补 `; true` 兜底。
        try:
            out = self._adb_run(
                ["shell", "dumpsys display | grep -m 1 mScreenState; true"],
                timeout, "@adb:check_screen(用例前归位)",
            )
        except Exception as exc:  # noqa: BLE001 — 查不到状态就不补，别把归位搞成硬依赖
            logger.debug("读取屏幕状态失败，跳过补唤醒: %s", exc)
            return
        # 没读到 mScreenState（不同机型字段名有差异）时不猜，避免误按 WAKEUP
        text = (out or "").strip()
        if not text or "ON" in text.upper():
            return
        logger.warning("首次唤醒后屏幕仍非 ON（%s），补一次 WAKEUP", text[:80])
        self._adb_run(
            ["shell", "input", "keyevent", _ADB_KEYEVENT_MAP["wakeup"]],
            timeout, "@adb:wakeup(补唤醒)",
        )
        time.sleep(1.0)

    # ------------------------------------------------------------------
    # 设备卡死止损（见模块顶部 _FREEZE_GUARD_ENV 处背景）
    # ------------------------------------------------------------------

    def _freeze_guard_enabled(self) -> bool:
        return _env_bool(_FREEZE_GUARD_ENV, bool(getattr(self.config, "freeze_guard", True)))

    def _freeze_guard_reboot_enabled(self) -> bool:
        # 默认不重启（见 RunnerConfig.freeze_guard_reboot）：只有显式 =1 / 配置 True 才重启
        return _env_bool(
            _FREEZE_GUARD_REBOOT_ENV,
            bool(getattr(self.config, "freeze_guard_reboot", False)),
        )

    def _probe_frozen(self) -> dict[str, Any] | None:
        """读一次卡死信号，返回 detect_frozen 的结果；读不到返回 None（不下结论）。

        健康设备只发一条 `dumpsys window displays`（焦点 + sleep token 都在这一段）；
        只有焦点为空且 token 非空时才补读 `dumpsys power` 看 wakefulness。
        取全量输出在 Python 里解析，不用 `grep -m 1`（会让 dumpsys 收到 Broken pipe）。
        """
        try:
            window = self._adb_run(
                ["shell", "dumpsys window displays; true"],
                _FREEZE_PROBE_TIMEOUT_SEC, "@adb:freeze_probe(window)",
            )
        except Exception as exc:  # noqa: BLE001 - 探测失败不下卡死结论
            logger.debug("卡死探测读取 dumpsys window 失败: %s", exc)
            return None
        signals = detect_frozen(window, "")
        focus_null = (signals.get("current_focus") or "").lower() == "null"
        if not (focus_null and signals.get("sleep_entries")):
            return signals
        try:
            power = self._adb_run(
                ["shell", "dumpsys power; true"],
                _FREEZE_PROBE_TIMEOUT_SEC, "@adb:freeze_probe(power)",
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug("卡死探测读取 dumpsys power 失败: %s", exc)
            return None
        return detect_frozen(window, power)

    def _check_device_frozen(self) -> tuple[bool | None, dict[str, Any] | None]:
        """判定设备是否卡死：命中后隔 _FREEZE_CONFIRM_DELAY_SEC 复读，两次都成立才算。

        返回 (frozen, signals)；frozen=None 表示读不到（调用方按"不确定"处理）。
        """
        signals = self._probe_frozen()
        if signals is None:
            return None, None
        if not signals.get("frozen"):
            return False, signals
        time.sleep(_FREEZE_CONFIRM_DELAY_SEC)
        again = self._probe_frozen()
        if again is None:
            return None, signals
        return bool(again.get("frozen")), again

    def _capture_freeze_evidence(self, label: str) -> tuple[str, dict[str, str]]:
        """把卡死现场抓到 {output_dir}/freeze_guard/<label>_<时间>/，返回 (相对目录, 各文件状态)。

        每条命令单独限时、失败只记录不抛 —— 抓不到现场也不能耽误后面的恢复。
        """
        from autoglm_test.screenshot import _sanitize_label

        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        out_dir = os.path.join(
            self.config.output_dir, "freeze_guard",
            f"{_sanitize_label(label or 'suite')}_{stamp}",
        )
        status: dict[str, str] = {}
        try:
            os.makedirs(out_dir, exist_ok=True)
        except OSError as exc:
            logger.warning("卡死现场目录创建失败: %s", exc)
            return "", {"_dir": f"error: {type(exc).__name__}"}
        for filename, args in _FREEZE_EVIDENCE_COMMANDS:
            header = f"# adb {' '.join(args)}\n"
            try:
                out = self._adb_capture(
                    list(args), _FREEZE_EVIDENCE_CMD_TIMEOUT_SEC, f"@adb:freeze_evidence({filename})"
                )
                body = (
                    f"{header}# exit={out.exit_code}\n{out.stdout}"
                    + (f"\n--- stderr ---\n{out.stderr}" if out.stderr else "")
                )
                status[filename] = "ok" if out.exit_code == 0 else f"exit={out.exit_code}"
            except Exception as exc:  # noqa: BLE001 - 单条失败不影响其余采集
                body = f"{header}# 采集失败: {type(exc).__name__}: {exc}\n"
                status[filename] = f"error: {type(exc).__name__}"
            try:
                with open(os.path.join(out_dir, filename), "w", encoding="utf-8") as fh:
                    fh.write(body)
            except OSError as exc:
                status[filename] = f"write_error: {type(exc).__name__}"
        try:
            rel = os.path.relpath(out_dir, self.config.output_dir).replace("\\", "/")
        except ValueError:
            rel = out_dir.replace("\\", "/")
        return rel, status

    def _recover_frozen_device(
        self, label: str, signals: dict[str, Any] | None
    ) -> dict[str, Any]:
        """卡死已确认：抓现场 → sleep-wake → （允许时）重启，返回事件记录（含 recovered/method）。

        事件同时追加到 self._freeze_guard_events，落进诊断产物 extra["freeze_guard"]。
        所有动作异常都吞掉，由每步之后的复检说话。
        """
        logger.error(
            "检测到设备卡死（%s）：mCurrentFocus=%s sleep=%s wakefulness=%s，抓现场并尝试恢复",
            label,
            (signals or {}).get("current_focus"),
            (signals or {}).get("sleep_entries"),
            (signals or {}).get("wakefulness"),
        )
        event: dict[str, Any] = {
            "case": label,
            "detected_at": datetime.now().isoformat(timespec="seconds"),
            "signals": signals,
            "attempts": [],
            "recovered": False,
            "method": None,
            # 恢复结论（_FREEZE_RESULT_*），停跑文案按它区分
            "recovery_result": None,
        }
        events = getattr(self, "_freeze_guard_events", None)
        if events is None:
            events = self._freeze_guard_events = []
        events.append(event)
        event["evidence_dir"], event["evidence_files"] = self._capture_freeze_evidence(label)

        # 1) sleep-wake：先让 WM 真正走一遍睡眠再唤醒，有机会释放泄漏的 sleep token
        try:
            self._adb_run(
                ["shell", "input", "keyevent", "KEYCODE_SLEEP"],
                _FREEZE_PROBE_TIMEOUT_SEC, "@adb:sleep(卡死恢复)",
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("卡死恢复（SLEEP）失败: %s", exc)
        time.sleep(2.0)
        try:
            self._wake_and_unlock()
        except Exception as exc:  # noqa: BLE001
            logger.warning("卡死恢复（唤醒解锁）失败: %s", exc)
        time.sleep(1.0)
        frozen, after = self._check_device_frozen()
        event["attempts"].append({"method": "sleep_wake", "frozen": frozen, "signals": after})
        # frozen: False=已恢复 / True=仍卡死 / None=读不到（adb 不可见或 dumpsys 无响应）
        if frozen is False:
            event["recovered"], event["method"] = True, "sleep_wake"
            event["recovery_result"] = _FREEZE_RESULT_SLEEP_WAKE
        elif self._freeze_guard_reboot_enabled():
            # 2) 整机重启（复用 @adb:reboot 的实现与超时），开机后常规归位再复检
            self._note_evidence_flag("reboot_in_window")
            reboot_error = None
            try:
                self._reboot_and_wait(30, _FREEZE_REBOOT_TIMEOUT_SEC, "@adb:reboot(卡死恢复)")
            except Exception as exc:  # noqa: BLE001
                reboot_error = f"{type(exc).__name__}: {exc}"[:200]
                logger.warning("卡死恢复（重启）失败: %s", exc)
            try:
                self._reset_to_home()
            except Exception as exc:  # noqa: BLE001
                logger.warning("卡死恢复（重启后归位）失败: %s", exc)
            frozen, after = self._check_device_frozen()
            attempt: dict[str, Any] = {"method": "reboot", "frozen": frozen, "signals": after}
            if reboot_error:
                attempt["error"] = reboot_error
            event["attempts"].append(attempt)
            if frozen is False:
                event["recovered"], event["method"] = True, "reboot"
                event["recovery_result"] = _FREEZE_RESULT_REBOOT
            elif frozen is None:
                # 重启后探测读不到：设备没重新出现在 adb 上，不是"仍卡死"
                event["recovery_result"] = _FREEZE_RESULT_REBOOT_ADB_LOST
            else:
                event["recovery_result"] = _FREEZE_RESULT_STILL_FROZEN_AFTER_REBOOT
        else:
            logger.warning(
                "卡死恢复：未启用整机重启（%s 未设为 1），不做重启", _FREEZE_GUARD_REBOOT_ENV
            )
            event["recovery_result"] = (
                _FREEZE_RESULT_UNRESPONSIVE_NO_REBOOT if frozen is None
                else _FREEZE_RESULT_STILL_FROZEN_NO_REBOOT
            )

        if event["recovered"]:
            if event["method"] == "sleep_wake":
                # sleep-wake 后设备停在锁屏刚解开的状态，补一次常规归位
                try:
                    self._reset_to_home()
                except Exception as exc:  # noqa: BLE001
                    logger.warning("卡死恢复后归位失败: %s", exc)
            logger.warning(
                "设备卡死已自愈（方式：%s），现场: %s",
                "sleep-wake" if event["method"] == "sleep_wake" else "reboot",
                event["evidence_dir"],
            )
        else:
            logger.error(
                "设备卡死恢复失败（已尝试: %s），现场: %s",
                ", ".join(a["method"] for a in event["attempts"]), event["evidence_dir"],
            )
        return event

    def _freeze_guard_after_reset(self, label: str) -> None:
        """用例归位后检测卡死；恢复失败抛 DeviceFrozenError（本套件剩余用例停跑）。"""
        if not self._freeze_guard_enabled():
            return
        frozen, signals = self._check_device_frozen()
        if not frozen:
            return
        event = self._recover_frozen_device(label, signals)
        if event["recovered"]:
            return
        raise DeviceFrozenError(_freeze_skip_reason(event))

    def _get_screen_size(self, timeout: int, action: str) -> tuple[int, int]:
        """读取设备分辨率，返回 (width, height)。解析失败回退 1080x2400。"""
        try:
            out = self._adb_run(["shell", "wm", "size"], timeout, action)
            # 形如: "Physical size: 1208x2644" 或含 "Override size: ..."
            m = re.search(r"(\d+)\s*x\s*(\d+)", out)
            if m:
                return int(m.group(1)), int(m.group(2))
        except Exception as exc:
            logger.warning("读取屏幕分辨率失败，回退默认值: %s", exc)
        return 1080, 2400

    def _run_cmd_assertion(
        self, step: TestStep, *, within_override: float | None = None
    ) -> AssertResult:
        """执行命令断言（assertion 以 @adb: 开头）：读 adb 值就地判定，不走大模型。

        Args:
            step: 当前步骤（用 step.assertion 与 step.timeout）。
            within_override: 覆盖轮询窗口（秒）。幂等前置检查传 0 表示只读一次。

        Returns:
            AssertResult（confidence=1.0，属确定性业务判定）。

        Raises:
            CmdAssertionSyntaxError: 断言写法不合法（正常应在 loader 校验期就拦住）。
            DeviceConnectionError: 设备掉线/未授权。
            StepTimeoutError: 单条 adb 命令执行超时。
        """
        spec = cmd_assertion.parse(step.assertion or "")
        if within_override is not None:
            spec = replace(spec, within=within_override)
        cmd_timeout = cmd_assertion.clamp_cmd_timeout(step.timeout)

        def _run(adb_args: tuple[str, ...]) -> cmd_assertion.CmdOutput:
            return self._adb_capture(list(adb_args), cmd_timeout, spec.raw)

        return cmd_assertion.evaluate(spec, _run)

    def _run_luma_assertion(self, step: TestStep) -> AssertResult:
        """执行亮度断言（assertion 以 @luma: 开头）：算区域平均亮度就地判定。

        相对 matcher（darker/brighter）拿同一用例内**同一区域**上一次采样作基准；
        判定完成后把本次值写回 tracker，供下一步比较。

        截图取当前最新一张（步骤执行后已截）。取不到截图或 Pillow 缺失时抛
        RuntimeError → 步骤 ERROR → 归 platform_failure，不会误报成业务失败。

        Returns:
            AssertResult（confidence=1.0，属确定性业务判定）。

        Raises:
            LumaAssertionSyntaxError: 断言写法不合法（正常应在 loader 校验期就拦住）。
            RuntimeError: 无截图 / Pillow 缺失 / 图片无法解析。
        """
        spec = luma_assertion.parse(step.assertion or "")
        latest = (
            self.screenshot_manager.get_latest() if self.screenshot_manager else None
        )
        if latest is None or not getattr(latest, "base64_content", ""):
            raise RuntimeError(
                f"@luma: 断言需要当前步骤截图，但未取到（assertion={spec.raw!r}）"
            )
        current = luma_assertion.luma_from_base64(latest.base64_content, spec.region)
        baseline = (
            self.luma_tracker.get(spec.region_key) if spec.is_relative else None
        )
        result = luma_assertion.evaluate(spec, current, baseline)
        # 无论通过与否都更新基准：下一步要比的是"相对刚才这一屏"，
        # 只在通过时更新会让连续两次变化判错第二次。
        self.luma_tracker.set(spec.region_key, current)
        logger.info(
            "@luma: 区域%s 亮度=%.2f 基准=%s → %s | %s",
            spec.region_key, current,
            "无" if baseline is None else "%.2f" % baseline,
            "PASS" if result.passed else "FAIL", result.explanation,
        )
        return result

    def _adb_capture(
        self, args: list[str], timeout: int, action: str
    ) -> cmd_assertion.CmdOutput:
        """采集单条 adb 命令的退出码与输出，**非零退出码不抛异常**。

        与 `_adb_run` 的区别（不能合并）：`_adb_run` 用 ``check=True``，把非零退出码当
        执行失败抛出——那是「执行动作」的正确语义。但「读值判定」时非零退出码常常只是
        数据：``dumpsys x | grep y`` 找不到就退出 1，这在 empty / not_contains 语义下
        完全正常。用 `_adb_run` 会把它变成步骤 ERROR → 归 platform_failure，真结论被吃掉。

        只有真正的执行链路问题才抛：设备掉线（DeviceConnectionError，上层按平台问题处理）、
        命令超时（StepTimeoutError）、adb 不存在。
        """
        cmd = ["adb"]
        if self.config.device_id:
            cmd.extend(["-s", self.config.device_id])
        cmd.extend(args)
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                # 显式 utf-8 + errors=replace：text=True 默认按系统 locale 解码，
                # 中文 Windows 上是 GBK，一旦 adb 输出里出现非 GBK 字节就抛
                # UnicodeDecodeError: 'gbk' codec can't decode byte ...，
                # 而且异常发生在 subprocess 的读取线程里，堆栈完全看不出跟 adb 有关。
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise StepTimeoutError(
                f"命令断言的 adb 命令执行超时: 超过 {timeout} 秒（{action}）"
            ) from exc
        except FileNotFoundError as exc:
            raise RuntimeError("adb 未安装或不在 PATH 中") from exc
        stdout = proc.stdout or ""
        stderr = proc.stderr or ""
        if cmd_assertion.looks_like_device_lost(stderr):
            raise DeviceConnectionError(
                f"命令断言执行时设备不可用: {stderr.strip()[:120]}（{action}）"
            )
        return cmd_assertion.CmdOutput(
            exit_code=proc.returncode, stdout=stdout, stderr=stderr
        )

    def _adb_run(self, args: list[str], timeout: int, action: str) -> str:
        """执行单条 adb 命令(自动补 -s device_id),返回 stdout。"""
        cmd = ["adb"]
        if self.config.device_id:
            cmd.extend(["-s", self.config.device_id])
        cmd.extend(args)
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                # 见 _adb_capture 中的说明：必须显式 utf-8，否则中文 Windows
                # 会用 GBK 解码 adb 输出并在遇到非 GBK 字节时崩在读取线程里
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                check=True,
            )
            return (proc.stdout or "").strip()
        except subprocess.TimeoutExpired as exc:
            raise StepTimeoutError(
                f"@adb 指令执行超时: 超过 {timeout} 秒（{str(action)[:80]}）"
            ) from exc
        except subprocess.CalledProcessError as exc:
            # returncode 与 stdout 一并带上：adb 有一类失败**只写 stdout 不写 stderr**
            # （典型如 `adb push` 的 "no devices/emulators found"、pm 命令的 Failure），
            # 只报 stderr 会得到一个空消息，看不出任何线索。
            stderr = (exc.stderr or "").strip()
            stdout = (exc.stdout or "").strip()
            raise RuntimeError(
                f"@adb 指令失败 ({action}): returncode={exc.returncode}"
                f" stdout: {stdout} stderr: {stderr}"
            ) from exc
        except FileNotFoundError as exc:
            raise RuntimeError("adb 未安装或不在 PATH 中") from exc

    def _reboot_and_wait(self, adb_timeout: int, reboot_timeout: int, action: str) -> None:
        """整机重启并等开机完成（`@adb:reboot` 与卡死恢复共用）。"""
        self._adb_run(["reboot"], adb_timeout, action)
        # 等设备重新上线,再等开机完成
        self._adb_run(["wait-for-device"], reboot_timeout, action)
        self._wait_boot_completed(reboot_timeout)
        time.sleep(3)

    def _wait_boot_completed(self, timeout: int) -> None:
        """轮询 sys.boot_completed=1,最长 timeout 秒。"""
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                out = self._adb_run(
                    ["shell", "getprop", "sys.boot_completed"], 10, "@adb:reboot"
                )
            except Exception:
                out = ""
            if out.strip() == "1":
                return
            time.sleep(3)

    def _run_agent_with_timeout(self, action: str, timeout: int) -> AgentResult:
        """在超时限制内调用 PhoneAgent 执行 action。

        使用 threading 实现跨平台超时控制。
        适配真实 PhoneAgent（返回 str）和 mock agent（返回 AgentResult）。

        Raises:
            StepTimeoutError: 执行超过 timeout 秒时抛出。
            RuntimeError: agent 不可用（未安装 Open-AutoGLM）时抛出，
                带明确的安装指引，而不是让调用方收到一个
                'NoneType' object has no attribute 'run' 的空指针异常。
        """
        # 未安装 Open-AutoGLM 时 __main__ 以 agent=None 构造 runner：
        # 此时只有 @adb: 直通步骤能跑，自然语言步骤走到这里必然失败。
        # 提前给出可执行的错误信息，避免报成看不懂的 AttributeError。
        if self.agent is None:
            raise RuntimeError(
                "PhoneAgent 不可用：未安装 Open-AutoGLM，无法执行自然语言步骤"
                f"（{action[:40]}）。请先安装（参考 setup.bat 或"
                " pip install -e <Open-AutoGLM 路径>）；"
                "未安装时仅 @adb: 直通步骤与 @adb: 命令断言可执行。"
            )

        # 停止标志 + 模型请求遥测代理必须先于 Tap Guard 代理安装（见 agent_hooks 说明）
        stop_guard = self._ensure_stop_guard()
        handle = self._install_agent_hooks(timeout)
        try:
            return self._run_agent_thread(action, timeout, handle, stop_guard=stop_guard)
        finally:
            if handle is not None:
                handle.close()
            self._release_stop_guard()

    def _ensure_stop_guard(self) -> bool:
        """给 agent 装停止标志 + 遥测代理（幂等）；不可挂接时返回 False，不影响执行。"""
        if self.agent is None:
            return False
        try:
            return agent_hooks.install_stop_guard(self.agent, lambda: self.telemetry)
        except Exception as exc:  # noqa: BLE001
            logger.debug("停止标志代理安装失败: %s", exc)
            return False

    def _release_stop_guard(self) -> None:
        """没有存活的超时旧线程时卸载停止标志代理（保持"run 结束换回原对象"的约定）。

        还有旧线程活着就保留：它下一轮仍要经过代理检查标志才会停下。
        """
        zombies = [t for t in getattr(self, "_agent_zombies", []) if t.is_alive()]
        self._agent_zombies = zombies
        if zombies or self.agent is None:
            return
        try:
            agent_hooks.uninstall_stop_guard(self.agent)
        except Exception as exc:  # noqa: BLE001
            logger.debug("停止标志代理卸载失败: %s", exc)

    def _install_agent_hooks(self, timeout: int) -> agent_hooks.AgentHookHandle | None:
        """按当前步骤会话给 agent 装 Tap Guard / 早停代理；不可挂接或失败返回 None。"""
        session = getattr(self, "_agent_hook_session", None)
        if session is None or not session.enabled:
            return None
        try:
            if not agent_hooks._agent_supports_hooks(self.agent):
                agent_hooks.note_unhookable_once()
                return None
            handle = agent_hooks.AgentHookHandle(
                self.agent, session, timeout,
                dump=self._tap_guard_dump,
                probe=self._early_stop_probe_bounded,
                note_package=self._note_evidence_package,
            )
            return handle if handle.install() else None
        except Exception as exc:  # noqa: BLE001
            logger.warning("安装 Agent 旁路代理失败，本步按未启用执行: %s", exc)
            return None

    def _run_agent_thread(
        self, action: str, timeout: int, handle: agent_hooks.AgentHookHandle | None,
        *, stop_guard: bool = False,
    ) -> AgentResult:
        result_holder: list = []
        exception_holder: list[Exception] = []
        # 每次起线程都用新的停止标志：重试 / 下一步 / 下一条用例不会被上一次的置位误停
        stop_event = threading.Event()

        def _target() -> None:
            agent_hooks.bind_stop_event(stop_event)
            if handle is not None:
                handle.bind_current_thread()
            try:
                res = self.agent.run(action)
                result_holder.append(res)
            except Exception as exc:
                exception_holder.append(exc)
            finally:
                agent_hooks.bind_stop_event(None)

        thread = threading.Thread(target=_target, daemon=True)
        thread.start()
        thread.join(timeout=timeout)
        # 宽限补偿：hook 自身开销（dump / 限时探测）不挤占 Agent 的时间。
        # 补偿总量受 HOOK_GRACE_CAP 准入约束，循环必然终止。
        granted = 0.0
        while thread.is_alive() and handle is not None:
            extra = handle.spent() - granted
            if extra < 0.05:
                break
            thread.join(timeout=extra)
            granted += extra
        # join 结束立刻关闭：之后的僵尸调用只透传（_record_timeout_diagnostics 内还会 join 1s）
        if handle is not None:
            handle.close()

        if thread.is_alive():
            # 需求 18.5-18.8：记录超时现场 + 清理尝试 + 分类（线程仍活/已停）。
            diag = self._record_timeout_diagnostics(
                thread, timeout, stop_event=stop_event, stop_guard=stop_guard
            )
            err = StepTimeoutError(f"步骤执行超时: 超过 {timeout} 秒")
            # 把超时诊断挂到异常上，供 _execute_step 写入 StepResult.diagnostic。
            err.diagnostic = diag  # type: ignore[attr-defined]
            raise err

        if exception_holder:
            raise exception_holder[0]

        if result_holder:
            raw = result_holder[0]
            # 如果已经是 AgentResult（mock 场景），直接返回
            if isinstance(raw, AgentResult):
                return raw
            # 真实 PhoneAgent 返回 str
            # 检测 "Max steps reached" — PhoneAgent 步数耗尽
            raw_str = str(raw)
            if "max steps reached" in raw_str.lower():
                raise RuntimeError("操作步数超限: PhoneAgent 达到最大步数限制")
            # 从 agent.step_count 获取步数
            steps = getattr(self.agent, "step_count", 0) or 0
            return AgentResult(steps=steps)

        # 不应到达此处，但作为安全回退
        return AgentResult(steps=0)

    def _record_timeout_diagnostics(
        self, thread: threading.Thread, timeout: float, *,
        stop_event: threading.Event | None = None, stop_guard: bool = False,
    ) -> dict[str, Any] | None:
        """记录步骤超时现场与清理结果，返回可挂到异常/StepResult 的诊断 dict（需求 18.5-18.8）。

        Python 线程无法强制杀死。装了停止标志代理（stop_guard）时置位 stop_event，旧线程在
        下一次模型请求/动作下发前抛 AgentStopRequested 退出；这里最多等
        min(AUTOGLM_AGENT_STOP_WAIT, grace_cap) 秒看它是否退出（退出即返回，不白等）。
        未装代理时（mock agent 等）退回旧逻辑：尝试 agent.cancel/stop/abort，只等 1 秒。
        清理后线程仍存活 → STEP_TIMEOUT_THREAD_ALIVE；已停 → STEP_TIMEOUT_THREAD_STOPPED。
        """
        blocking_phase = self.telemetry.last_phase() if self.telemetry else None
        last_model_error = self.telemetry.last_model_error() if self.telemetry else None
        last_req = self.telemetry.last_model_request() if self.telemetry else None
        step_count = getattr(self.agent, "step_count", None)
        if not isinstance(step_count, int):
            step_count = None
        event = None
        if self.telemetry is not None:
            event = self.telemetry.record_timeout(
                blocking_phase=blocking_phase,
                round_index=None,
                step_count=step_count,
                thread_alive_at_timeout=True,
                timeout_seconds=timeout,
            )
        # 尽力请求取消（agent 若支持）
        cleanup_start = time.time()
        cancel_requested = False
        if stop_event is not None:
            stop_event.set()
            cancel_requested = bool(stop_guard)
        for cancel_attr in ("cancel", "stop", "abort"):
            fn = getattr(self.agent, cancel_attr, None)
            if callable(fn):
                try:
                    fn()
                    cancel_requested = True
                except Exception as exc:  # noqa: BLE001
                    logger.warning("请求 agent.%s() 取消失败: %s", cancel_attr, exc)
                break
        # 收尾窗口：停止标志生效需等当前这一轮（在途模型请求/动作）结束，给够时间但不超宽限上限
        if stop_guard and stop_event is not None:
            stop_wait = max(1.0, min(
                float(_env_int("AUTOGLM_AGENT_STOP_WAIT", int(agent_hooks.STOP_WAIT_DEFAULT))),
                float(_env_int("AUTOGLM_AGENT_HOOK_GRACE_CAP", 30)),
            ))
        else:
            stop_wait = 1.0
        thread.join(timeout=stop_wait)
        thread_alive_after = thread.is_alive()
        if thread_alive_after:
            self._agent_zombies = [*getattr(self, "_agent_zombies", []), thread]
        cleanup_duration = time.time() - cleanup_start
        classification = (
            STEP_TIMEOUT_THREAD_ALIVE if thread_alive_after else STEP_TIMEOUT_THREAD_STOPPED
        )
        if event is not None:
            self.telemetry.record_cleanup(
                event,
                cancel_requested=cancel_requested,
                cleanup_result="thread_alive" if thread_alive_after else "thread_stopped",
                cleanup_duration=cleanup_duration,
                thread_alive_after_cleanup=thread_alive_after,
            )
        logger.warning(
            "步骤超时清理: 分类=%s 阻塞阶段=%s 最后模型异常=%s 线程存活=%s 清理耗时=%.2fs",
            classification, blocking_phase, last_model_error,
            thread_alive_after, cleanup_duration,
        )
        return {
            "classification": classification,
            "blocking_phase": blocking_phase,
            "last_model_error": last_model_error,
            "step_count": step_count,
            "cancel_requested": cancel_requested,
            "stop_wait_seconds": stop_wait,
            "thread_alive_after_cleanup": thread_alive_after,
            "cleanup_duration": cleanup_duration,
            "timeout_seconds": timeout,
            # 超时那一刻最后一次模型请求是否仍在进行：True=卡在模型；False=已返回、慢在别处；
            # None=本进程还没有模型请求记录（未装遥测代理的 agent）
            "model_request_in_flight": (
                bool(last_req.get("in_flight")) if last_req is not None else None
            ),
        }

    # ---------------------------------------------------------------------------
    # Agent 执行旁路：Tap Guard / Early Stop（逻辑在 agent_hooks，这里只做胶水）
    # ---------------------------------------------------------------------------

    @staticmethod
    def _agent_hook_config() -> agent_hooks.HookConfig:
        """按环境变量构造会话配置快照（每步读取一次，见 design §3.4）。"""
        return agent_hooks.HookConfig(
            mismatch=_env_bool("AUTOGLM_AGENT_TAP_GUARD_MISMATCH", True),
            max_blocks=_env_int("AUTOGLM_AGENT_TAP_GUARD_MAX_BLOCKS", 2),
            # 默认 5s：真机实测 Infinix X6878(volcano/Android 17) 单次 uiautomator dump 3.0–3.2s、
            # 整段快照 3.3–4.0s，原默认 3s 每次都 dump_timeout，Tap Guard 形同关闭
            dump_timeout=_env_int(
                "AUTOGLM_AGENT_TAP_GUARD_DUMP_TIMEOUT", agent_hooks.DEFAULT_DUMP_TIMEOUT
            ),
            sysbar_top=_env_float("AUTOGLM_AGENT_TAP_GUARD_SYSBAR_TOP", 0.04),
            sysbar_bottom=_env_float("AUTOGLM_AGENT_TAP_GUARD_SYSBAR_BOTTOM", 0.06),
            min_conf=max(
                _env_float("AUTOGLM_AGENT_EARLY_STOP_MIN_CONFIDENCE", 0.8),
                MIN_BUSINESS_CONFIDENCE,
            ),
            max_probes=_env_int("AUTOGLM_AGENT_EARLY_STOP_MAX_PROBES", 2),
            probe_cap=_env_int("AUTOGLM_AGENT_EARLY_STOP_PROBE_TIMEOUT", 8),
            throttle_sec=_env_int("AUTOGLM_AGENT_EARLY_STOP_THROTTLE_SEC", 60),
            settle_ms=_env_int("AUTOGLM_AGENT_EARLY_STOP_SETTLE_MS", 0),
            grace_cap=_env_int("AUTOGLM_AGENT_HOOK_GRACE_CAP", 30),
        )

    def _create_agent_hook_session(
        self, step: TestStep, contract: Any, exec_mode: str
    ) -> agent_hooks.AgentHookSession | None:
        """agent 模式且 action_type ∈ {agent, tap, swipe} 时按开关建会话；两项都关返回 None。"""
        if exec_mode != "agent" or contract.action_type not in ("agent", "tap", "swipe"):
            return None
        tap_guard = _env_bool(
            "AUTOGLM_AGENT_TAP_GUARD", bool(getattr(self.config, "agent_tap_guard", True))
        )
        early_stop = _env_bool(
            "AUTOGLM_AGENT_EARLY_STOP", bool(getattr(self.config, "agent_early_stop", True))
        )
        if not tap_guard and not early_stop:
            return None
        cfg = self._agent_hook_config()
        judge = contract.assertion_type
        off_r: str | None = None
        save_dir = None
        if early_stop:
            if not step.assertion:
                off_r = "no_assertion"
            elif judge not in ("visual", "cmd"):
                off_r = "luma"
            elif judge == "visual":
                if self.assertion_checker is None or self.screenshot_manager is None:
                    off_r = "no_judge"
                else:
                    save_dir = self._snapshot_save_dir()
                    if save_dir is None:
                        off_r = "no_judge"
                if off_r is None:
                    agent_client = _instance_attr(self.agent, "model_client")
                    judge_client = getattr(self.assertion_checker, "_client", None)
                    if agent_client is not None and judge_client is agent_client:
                        _note_judge_is_agent_model_once()
                        off_r = "judge_is_agent_model"
            if off_r is None and not agent_hooks.is_single_action(step.action):
                off_r = "multi_action"
            if off_r is None and judge == "visual" and _assertion_mod.judge_throttled_within(
                cfg.throttle_sec
            ):
                off_r = "judge_rate_limited"
        return agent_hooks.AgentHookSession(
            step=step, action=step.action, assertion=step.assertion, assertion_type=judge,
            cfg=cfg, tap_guard=tap_guard, early_stop=early_stop and off_r is None,
            early_stop_off_r=off_r, judge=judge, save_dir=save_dir,
        )

    def _snapshot_save_dir(self) -> Any | None:
        """会话创建时快照截图目录；截图管理器不支持 current_save_dir 时返回 None。"""
        fn = getattr(self.screenshot_manager, "current_save_dir", None)
        if not callable(fn):
            return None
        try:
            return fn()
        except Exception:  # noqa: BLE001
            logger.debug("current_save_dir() 失败，早停视觉探测不可用", exc_info=True)
            return None

    def _tap_guard_dump(
        self, first_in_session: bool, session: agent_hooks.AgentHookSession | None = None
    ) -> agent_hooks.TapGuardSnapshot:
        """一次 adb shell 拿到 [wm size] / 输入法状态 / 控件树（段间 __TG_SEP__ 分隔）。

        每次用唯一文件 /sdcard/_tapguard_<seq>.xml：上一次被超时打断、事后才在设备端
        写完的 dump 不会被这次 cat 读到。设备端用 toybox ``timeout`` 包 uiautomator，
        避免主机侧超时后孤儿进程占着 UiAutomation 连接。
        """
        session = session or getattr(self, "_agent_hook_session", None)
        dump_timeout = (session.cfg.dump_timeout if session is not None
                        else agent_hooks.DEFAULT_DUMP_TIMEOUT)
        sep = agent_hooks.TG_SEP
        remote = f"/sdcard/_tapguard_{next(self._hook_seq)}.xml"
        parts: list[str] = []
        if first_in_session:
            parts.append(
                "wm size; command -v timeout >/dev/null 2>&1 && echo __TG_TO=1 || echo __TG_TO=0"
            )
            parts.append(f"echo {sep}")
        parts.append(
            "dumpsys input_method | grep -m 1 -E "
            "'mInputShown=|mIsInputViewShown=|isInputViewShown='"
        )
        parts.append(f"echo {sep}")
        if first_in_session:
            parts.append("rm -f /sdcard/_tapguard_*.xml /sdcard/_es_*.png")
            parts.append(
                f'if command -v timeout >/dev/null 2>&1; then T="timeout {dump_timeout}"; '
                f'else T=""; fi'
            )
            dump_cmd = f"$T uiautomator dump {remote}"
        else:
            avail = bool(session.timeout_avail) if session is not None else False
            prefix = f"timeout {dump_timeout} " if avail else ""
            dump_cmd = f"{prefix}uiautomator dump {remote}"
        parts.append(f"rm -f {remote}")
        parts.append(f"{dump_cmd} >/dev/null 2>&1 && cat {remote}")
        parts.append(f"rm -f {remote}")
        out = self._adb_run(["shell", "; ".join(parts)], dump_timeout, "tap_guard")
        segs = (out or "").split(sep)
        wm_raw: str | None = None
        timeout_avail: bool | None = None
        if first_in_session:
            head = segs.pop(0) if segs else ""
            if "__TG_TO=1" in head:
                timeout_avail = True
            elif "__TG_TO=0" in head:
                timeout_avail = False
            wm_raw = "\n".join(
                ln for ln in head.splitlines() if not ln.strip().startswith("__TG_TO=")
            )
        ime_raw = segs[0].strip() if len(segs) >= 1 else ""
        xml = segs[1].strip() if len(segs) >= 2 else ""
        return agent_hooks.TapGuardSnapshot(
            wm_size_raw=wm_raw, ime_raw=ime_raw, xml=xml, timeout_avail=timeout_avail,
        )

    def _early_stop_probe(
        self, session: agent_hooks.AgentHookSession, n: int, seq: int | None = None
    ) -> agent_hooks.ProbeResult:
        """只读探测本步断言是否已成立（不改步骤状态；截图不进 StepResult.screenshots）。"""
        cfg = session.cfg
        step = session.step
        if cfg.settle_ms > 0:
            time.sleep(cfg.settle_ms / 1000)
        shot_path: str | None = None
        try:
            if session.es_judge == "cmd":
                ar = self._run_cmd_assertion(step, within_override=0.0)
            else:
                seq = seq if seq is not None else next(self._hook_seq)
                shot = self.screenshot_manager.capture(
                    f"early_stop_{n}", update_latest=False,
                    remote_path=f"/sdcard/_es_{seq}.png", save_dir=session.save_dir,
                )
                shot_path = getattr(shot, "path", None)
                b64 = getattr(shot, "base64_content", "") or ""
                if not b64:
                    agent_hooks._remove_quietly(shot_path)
                    return agent_hooks.ProbeResult("unavailable", reason="empty_screenshot")
                ar = self.assertion_checker.check(b64, step.assertion)
        except AssertionCheckError as exc:
            if _assertion_mod.is_rate_limit_text(str(exc)):
                _assertion_mod.note_judge_throttled()
            agent_hooks._remove_quietly(shot_path)
            return agent_hooks.ProbeResult("unavailable", reason="judge_error")
        except Exception as exc:  # noqa: BLE001 - 探测失败只是不早停
            agent_hooks._remove_quietly(shot_path)
            return agent_hooks.ProbeResult("unavailable", reason=type(exc).__name__)
        conf = getattr(ar, "confidence", None)
        passed = getattr(ar, "passed", None)
        expl = str(getattr(ar, "explanation", "") or "")
        valid_conf = (
            isinstance(conf, (int, float)) and not isinstance(conf, bool)
            and math.isfinite(conf) and 0.0 <= conf <= 1.0
        )
        if not valid_conf:
            status = "inconclusive"
        elif passed is True and conf >= cfg.min_conf:
            status = "passed"
        elif passed is False:
            status = "failed"
        else:
            status = "inconclusive"
        logger.debug("early_stop probe #%d: %s conf=%s | %s", n, status, conf, step.action[:30])
        if status != "passed":
            agent_hooks._remove_quietly(shot_path)
            shot_path = None
        return agent_hooks.ProbeResult(
            status, passed=passed if isinstance(passed, bool) else None,
            confidence=float(conf) if valid_conf else None, explanation=expl,
            screenshot_path=shot_path,
            shot_rel=self._relative_output_path(shot_path) if shot_path else None,
        )

    def _early_stop_probe_bounded(
        self, handle: agent_hooks.AgentHookHandle, n: int
    ) -> agent_hooks.ProbeResult:
        """限时执行探测：daemon 线程 + join(PROBE_CAP)，耗时计入 hook_spent。

        超时 → unavailable/probe_timeout，本会话停用后续探测；在途线程晚到的结果
        写进它私有的 holder，没人再读，截图由该线程自行删除。
        """
        session = handle.session
        cap = float(session.cfg.probe_cap)
        seq = next(self._hook_seq)
        holder: dict[str, Any] = {"res": None, "abandoned": False}
        holder_lock = threading.Lock()

        def _target() -> None:
            try:
                res = self._early_stop_probe(session, n, seq)
            except Exception as exc:  # noqa: BLE001
                res = agent_hooks.ProbeResult("unavailable", reason=type(exc).__name__)
            with holder_lock:
                if holder["abandoned"]:
                    agent_hooks._remove_quietly(res.screenshot_path)
                    return
                holder["res"] = res

        t0 = time.monotonic()
        thread = threading.Thread(target=_target, daemon=True)
        thread.start()
        thread.join(timeout=cap)
        handle.add_spent(time.monotonic() - t0)
        with holder_lock:
            res = holder["res"]
            if res is None:
                holder["abandoned"] = True
        if res is None:
            handle.es_disable("probe_timeout")
            return agent_hooks.ProbeResult("unavailable", reason="probe_timeout")
        return res

    def _relative_output_path(self, path: str | None) -> str | None:
        """本地路径 → 相对输出目录的正斜杠路径；算不出时原样返回。"""
        if not path:
            return None
        try:
            rel = os.path.relpath(path, self.config.output_dir)
        except (ValueError, TypeError):
            return str(path).replace("\\", "/")
        return rel.replace("\\", "/")

    # ---- Crash/ANR 证据（design §4；逻辑在 crash_evidence 模块，这里只做胶水）----
    def _note_evidence_package(self, pkg: str, source: str) -> None:
        """登记被测包（来源：launch / agent_launch / foreground / crash_dialog）。

        Agent 的 Launch 动作在 Agent 线程里回调本函数：ctx 只读一次到局部变量，
        登记本身由 ctx.lock 保护；包名不合法（含 APP_PACKAGES 映射出的怪值）直接丢弃。
        """
        ctx = getattr(self, "_crash_ctx", None)
        if ctx is None:
            return
        try:
            ctx.note_package(pkg, source)
        except Exception as exc:  # noqa: BLE001 - 登记是旁路
            logger.debug("Crash 证据登记被测包失败: %s", exc)

    def _note_evidence_flag(self, flag: str) -> None:
        """给当前用例证据打标记（如 reboot_in_window）。"""
        ctx = getattr(self, "_crash_ctx", None)
        if ctx is None:
            return
        try:
            ctx.note_flag(flag)
        except Exception as exc:  # noqa: BLE001
            logger.debug("Crash 证据打标记失败: %s", exc)

    def _crash_adb_capture(self, args: list[str], timeout: int, action: str) -> Any:
        """证据采集用的 adb 读取（每次现取 self._adb_capture，测试以实例属性替换）。"""
        return self._adb_capture(args, timeout, action)

    def _begin_crash_evidence(self, case: TestCase, output_case_id: str) -> Any:
        """前置门通过后建证据上下文并读起点时钟；开关关闭返回 None（零 adb 调用）。"""
        if not _env_bool("AUTOGLM_CRASH_EVIDENCE", getattr(self.config, "crash_evidence", True)):
            return None
        try:
            ctx = crash_evidence.CrashEvidenceContext(
                case_id=case.id,
                module=getattr(case, "module", "") or "",
                output_case_id=output_case_id,
                budget_total=_env_int(
                    "AUTOGLM_CRASH_EVIDENCE_BUDGET_SEC", crash_evidence.DEFAULT_BUDGET_SEC
                ),
                start_grace=_env_int(
                    "AUTOGLM_CRASH_EVIDENCE_START_GRACE_SEC", crash_evidence.DEFAULT_START_GRACE_SEC
                ),
            )
            crash_evidence.begin(self._crash_adb_capture, ctx)
            return ctx
        except Exception as exc:  # noqa: BLE001
            logger.warning("[%s] Crash 证据上下文创建失败（不影响结论）: %s", case.id, exc)
            return None

    def _finish_crash_evidence(self) -> dict[str, Any] | None:
        """teardown 后对整个用例窗口做最终采集并落盘产物；永不抛异常。"""
        ctx = self._crash_ctx
        if ctx is None:
            return None
        try:
            ev = crash_evidence.collect(self._crash_adb_capture, ctx, final=True)
            out_dir = crash_evidence.evidence_dir(
                self.config.output_dir, ctx.module, ctx.output_case_id
            )
            crash_evidence.write_artifacts(ev, out_dir, self.config.output_dir)
            ev.pop("_raw", None)
            return ev
        except Exception as exc:  # noqa: BLE001
            logger.warning("[%s] Crash 证据最终采集异常（不影响结论）: %s", ctx.case_id, exc)
            return {"status": "failed", "reason": "internal_error", "events": [],
                    "notes": [], "decisive": False, "window": {}}

    def _crash_evidence_blocks_retry(self) -> bool:
        """重试前预采集（一条用例最多一次）：命中判定性事件 → 不重试（D10）。"""
        ctx = self._crash_ctx
        if ctx is None or ctx.status == "failed" or ctx.pre_collected:
            return False
        ctx.pre_collected = True
        try:
            ev = crash_evidence.collect(self._crash_adb_capture, ctx, final=False)
        except Exception as exc:  # noqa: BLE001
            logger.warning("[%s] Crash 证据预采集异常: %s", ctx.case_id, exc)
            return False
        decisive = [e for e in ev.get("events") or [] if e.get("decisive")]
        if not decisive or ev.get("status") == "failed":
            return False
        ctx.pre_events = decisive
        ctx.retry_blocked = True
        logger.info("[%s] 首次尝试命中崩溃证据，不再重试: %s",
                    ctx.case_id, crash_evidence.head_segment(decisive[0]))
        return True

    def _sample_foreground_for_evidence(self, result: StepResult) -> None:
        """步末前台采样（§4.4）：登记 foreground / crash_dialog / SystemUI 来源的被测包。

        `@adb:` / `@case:` 步骤不采样；单次 3s；连续 2 次失败或超时后本用例停采。
        grep 无匹配时输出为空、退出码 0，不算失败。
        """
        ctx = self._crash_ctx
        if ctx is None or ctx.status == "failed" or ctx.foreground_disabled:
            return
        if getattr(result, "action_kind", None) in ("adb", "case_ref", None):
            return
        try:
            out = self._adb_run(
                ["shell", crash_evidence.FOCUS_SHELL],
                crash_evidence.FOCUS_TIMEOUT, crash_evidence.FOCUS_ACTION,
            )
        except Exception as exc:  # noqa: BLE001 - 采样失败只计数
            ctx.fg_fail_streak += 1
            if ctx.fg_fail_streak >= 2:
                ctx.foreground_disabled = True
                ctx.add_note("foreground_disabled")
                logger.info("[%s] 前台采样连续失败，本用例停止采样: %s", ctx.case_id, exc)
            return
        ctx.fg_fail_streak = 0
        # fail-open：解析/登记异常只告警，不影响步骤结论与用例执行
        try:
            pkg, source = crash_evidence.parse_focus(out)
            if pkg and source:
                self._note_evidence_package(pkg, source)
        except Exception as exc:  # noqa: BLE001
            logger.warning("[%s] 前台采样解析/登记失败，已忽略: %s", ctx.case_id, exc)

    @staticmethod
    def _has_device_lost_error(result: CaseResult) -> bool:
        for sr in result.step_results or []:
            msg = (getattr(sr, "error_message", None) or "").lower()
            if any(kw in msg for kw in crash_evidence.DEVICE_LOST_KEYWORDS):
                return True
        return False

    def _build_crash_evidence_step(
        self, ev: dict[str, Any], shot: str | None
    ) -> tuple[StepResult, bool]:
        """合成证据步骤（§4.5）；按 ≤1024B 阶梯裁剪：文案 120→80 → 清 screenshots → 丢 screenshot_path。"""
        from autoglm_test.reporter import TestReporter

        events = ev.get("events") or []
        tps = ev.get("test_packages") or {}
        decisive = [e for e in events if e.get("decisive")]
        head = crash_evidence.redact(crash_evidence.head_segment(decisive[0]))
        shots = [shot] if shot else []
        ladder = ((120, shots, shot), (80, shots, shot), (80, [], shot), (80, [], None))
        sr: StepResult | None = None
        for stage, (limit, step_shots, shot_path) in enumerate(ladder):
            sr = StepResult(
                step=TestStep(
                    action=crash_evidence.SYNTHETIC_ACTION,
                    assertion=crash_evidence.SYNTHETIC_ASSERTION,
                    screenshot_after=False,
                ),
                status=StepStatus.FAILED,
                duration=float(ev.get("duration") or 0.0),
                agent_steps=0,
                assert_result=AssertResult(
                    passed=False,
                    assertion=crash_evidence.SYNTHETIC_ASSERTION,
                    explanation=crash_evidence.build_explanation(events, limit, tps),
                    confidence=1.0,
                    screenshot_path=shot_path,
                ),
                error_message=head,
                screenshots=list(step_shots),
                metadata={"crash_evidence": {"synthetic": True}},
                action_kind="observe",
                assertion_kind="cmd",
                executor=crash_evidence.SYNTHETIC_EXECUTOR,
                judge="crash_evidence",
            )
            size = crash_evidence.compact_bytes(TestReporter._step_result_to_dict(sr))
            if size <= crash_evidence.SYNTHETIC_MAX_BYTES:
                return sr, stage == 3 and shot is not None
        return sr, shot is not None

    def _apply_crash_evidence(self, result: CaseResult) -> CaseResult:
        """把证据挂到 CaseResult；判定性事件 → 插入合成证据步骤并改判 FAILED。永不抛异常。

        插入位置 = 第一个 FAILED/ERROR 步骤之前（插件只看第一个坏步骤），没有则追加到末尾。
        不改判：采集 failed、clock_skew、SKIPPED、设备掉线类 ERROR。
        """
        ev = self._crash_evidence
        if ev is None or result is None:
            return result
        try:
            result.crash_evidence = ev
            if not ev.get("decisive") or ev.get("status") == "failed":
                return result
            if (ev.get("window") or {}).get("clock_skew") or result.status == CaseStatus.SKIPPED:
                return result
            notes = ev.setdefault("notes", [])
            if result.status == CaseStatus.ERROR and self._has_device_lost_error(result):
                if "device_lost_no_override" not in notes:
                    notes.append("device_lost_no_override")
                return result
            steps = list(result.step_results or [])
            bad_idx = next(
                (i for i, sr in enumerate(steps)
                 if sr.status in (StepStatus.FAILED, StepStatus.ERROR)),
                None,
            )
            shot = None
            if bad_idx is not None and steps[bad_idx].screenshots:
                shot = steps[bad_idx].screenshots[-1]
            if shot is None:
                shot = next((sr.screenshots[-1] for sr in reversed(steps) if sr.screenshots), None)
            synth, dropped = self._build_crash_evidence_step(ev, shot)
            if dropped and "synthetic_shot_dropped" not in notes:
                notes.append("synthetic_shot_dropped")
            if bad_idx is None:
                new_steps = steps + [synth]
            else:
                new_steps = steps[:bad_idx] + [synth] + steps[bad_idx:]
            ev["overridden"] = True
            ev["original_status"] = result.status.value
            logger.warning("[%s] 崩溃证据改判 FAILED（原 %s）: %s",
                           result.case.id, result.status.value, synth.error_message)
            return replace(result, status=CaseStatus.FAILED, step_results=new_steps,
                           crash_evidence=ev)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Crash 证据改判异常，保持原结论: %s", exc)
            result.crash_evidence = {"status": "failed", "reason": "internal_error",
                                     "events": [], "notes": [], "decisive": False, "window": {}}
            return result

    def _trim_case_raw_data(self, result: CaseResult) -> CaseResult:
        """raw_data 可变追加内容 ≤2KB/用例的唯一执行点（§4.7）：摘要 + 合成步骤之后的余量给 hook 明细。"""
        try:
            from autoglm_test.reporter import TestReporter

            summary_b = 0
            if getattr(result, "crash_evidence", None):
                summary_b = crash_evidence.compact_bytes(
                    crash_evidence.report_summary(result.crash_evidence)
                )
            synth_b = sum(
                crash_evidence.compact_bytes(TestReporter._step_result_to_dict(sr))
                for sr in result.step_results or []
                if getattr(sr, "executor", None) == crash_evidence.SYNTHETIC_EXECUTOR
            )
            budget = max(0, crash_evidence.CASE_EXTRA_MAX_BYTES - summary_b - synth_b)
            agent_hooks.trim_case_hook_metadata(result.step_results, budget)
        except Exception as exc:  # noqa: BLE001
            logger.warning("raw_data 预算裁剪失败（不影响结论）: %s", exc)
        return result

    def _run_agent_single_step(self, action: str, timeout: int) -> AgentResult:
        """逐步回放模式：让 agent 看当前屏执行**一个**原子动作就返回（不自治多步）。

        复用 PhoneAgent 自带的单步原语 ``step(task)``（见 phone_agent/agent.py）：
        每个录制 step 先 ``reset()`` 清空上一步的 LLM 对话上下文，再 ``step(action)``
        让 agent「截当前屏 + 仅这一条指令 → 执行一个 do 动作 → 返回」。这样 agent
        不会自行多点几下 / 提前 finish 而越权破坏录制步骤序列；真机 UI 状态本身连续
        （上一步操作已改变屏幕），下一步重新截屏即接上，无需 LLM 历史上下文。

        与 ``_run_agent_with_timeout`` 一致用 threading 实现跨平台超时控制。

        Raises:
            StepTimeoutError: 执行超过 timeout 秒时抛出。
            RuntimeError: agent 不支持单步 ``step`` 接口（非录制执行环境）。
        """
        agent = self.agent
        if not hasattr(agent, "step"):
            raise RuntimeError(
                "当前 PhoneAgent 不支持单步 step() 接口，无法走 replay 逐步回放模式"
            )

        result_holder: list = []
        exception_holder: list[Exception] = []
        self._ensure_stop_guard()
        stop_event = threading.Event()

        def _target() -> None:
            agent_hooks.bind_stop_event(stop_event)
            try:
                # 每步重置：让 step() 以 is_first 路径把「这一条指令 + 当前屏」喂给模型，
                # 避免历史对话误导（录制步骤为独立原子操作，不依赖对话历史）。
                try:
                    agent.reset()
                except Exception:  # noqa: BLE001 reset 失败不致命，继续单步
                    pass
                res = agent.step(action)
                result_holder.append(res)
            except Exception as exc:  # noqa: BLE001
                exception_holder.append(exc)
            finally:
                agent_hooks.bind_stop_event(None)

        thread = threading.Thread(target=_target, daemon=True)
        thread.start()
        thread.join(timeout=timeout)

        if thread.is_alive():
            # 单步模式只有一轮：置位后它不会再下发这一步的动作
            stop_event.set()
            self._agent_zombies = [*getattr(self, "_agent_zombies", []), thread]
            raise StepTimeoutError(f"步骤执行超时: 超过 {timeout} 秒")
        self._release_stop_guard()

        if exception_holder:
            raise exception_holder[0]

        # 单步恒计 1 步；步骤成败主要由后续 assertion（看图判定）裁定，与 agent 模式一致。
        # 若单步执行明确失败（StepResult.success is False），记日志便于排查，但仍交断言裁定。
        if result_holder:
            res = result_holder[0]
            success = getattr(res, "success", True)
            if success is False:
                logger.warning("replay 单步执行返回 success=False: %s", action[:40])
        return AgentResult(steps=1)

    def _get_max_steps(self) -> int | None:
        """从 agent_config 中获取 max_steps 配置。"""
        agent_config = self.config.agent_config
        if agent_config is None:
            return None
        return getattr(agent_config, "max_steps", None)

    def _run_setup(self, case: TestCase) -> tuple[bool, list[StepResult]]:
        """执行用例级 setup 步骤。

        Args:
            case: 要执行 setup 的测试用例。

        Returns:
            (True, step_results) 如果所有 setup 步骤均通过，
            (False, step_results) 如果任一步骤失败。
        """
        step_results: list[StepResult] = []
        for step in case.setup:
            result = self._execute_step(step, exec_mode=case.exec_mode)
            step_results.append(result)
            # SKIPPED 只来自幂等前置命中（目标态已成立、未执行动作），与 steps 循环一致
            # 视为通过。否则 setup 里的 toggle 步（如"面板已展开则不点"）一命中就把
            # 整条用例判 ERROR —— 目标态成立反而失败。
            if result.status not in (StepStatus.PASSED, StepStatus.SKIPPED):
                return False, step_results
        logger.info("用例 %s 的 setup 步骤全部通过", case.id)
        return True, step_results

    def _run_precondition(self, case: TestCase) -> tuple[bool, list[StepResult], str]:
        """执行用例级前置门（precondition）。

        Returns:
            (True, step_results, "")           条件全部成立，用例照常执行；
            (False, step_results, skip_reason) 任一条不成立，调用方判该用例 SKIPPED。

        **与 _run_setup 唯一的区别是失败语义**：这里返回 False 时用例记 SKIPPED
        （正常分支，不算失败、不拦门禁、不进有效验证率），而 setup 失败记 ERROR
        （会被上层归成 platform_failure → status=manual 待人工复核）。
        典型场景是"某市场/某形态才跑"的用例，见 models.TestCase.precondition。

        **已知的粗糙点**：`@adb:shell` 判假与 adb 真的挂了，在 `_adb_run` 里都是
        `CalledProcessError` → RuntimeError → 该步 ERROR，runner 区分不了。
        所以这里一律判 SKIPPED，代价是设备异常有可能被记成"条件不成立"。
        设备侧另有 device_readiness 只读预检与 device_lost 兜底，风险可控；
        真要区分得让前置门表达成"命令必须成功执行且输出匹配"的形式，那是另一个话题。
        """
        step_results: list[StepResult] = []
        for index, step in enumerate(case.precondition, start=1):
            result = self._execute_step(step, exec_mode=case.exec_mode)
            step_results.append(result)
            if result.status != StepStatus.PASSED:
                reason = (
                    f"前置条件不满足（第 {index}/{len(case.precondition)} 条）: "
                    f"{step.action}"
                )
                detail = (result.error_message or "").strip()
                if detail:
                    reason = f"{reason} —— {detail}"
                logger.info("用例 %s 跳过：%s", case.id, reason)
                return False, step_results, reason
        if case.precondition:
            logger.info(
                "用例 %s 的前置门全部成立（%d 条）", case.id, len(case.precondition)
            )
        return True, step_results, ""

    def _run_teardown(self, case: TestCase) -> None:
        """执行用例级 teardown 步骤。无论结果如何都会执行完所有步骤。

        Args:
            case: 要执行 teardown 的测试用例。
        """
        for step in case.teardown:
            try:
                self._execute_step(step, exec_mode=case.exec_mode)
            except Exception as exc:
                logger.warning("teardown 步骤执行失败: %s", exc)

    def _read_device_fingerprint(self) -> DeviceFingerprint:
        """读取当前设备指纹（brand_os / chip），复用既有 ``_adb_run`` 能力。

        仅采集选分支需要的最小字段，逐字段独立降级：任一 getprop 失败 → 该字段
        置 "unknown"，不抛异常（保证 select_branch 恒可打分/降级）。映射规则与
        record_case.FingerprintCollector 对齐。
        """
        brand_os = self._detect_brand_os()
        chip = self._detect_chip()
        return DeviceFingerprint(brand_os=brand_os, chip=chip)

    def _getprop(self, prop: str) -> str:
        """读取单个 getprop 值；失败返回空串（逐字段降级，不中断）。"""
        try:
            return self._adb_run(["shell", "getprop", prop], 10, f"getprop {prop}")
        except Exception as exc:  # noqa: BLE001 - 逐字段降级，任何异常都吞掉
            logger.warning("读取属性 %s 失败: %s", prop, exc)
            return ""

    def _detect_brand_os(self) -> str:
        """判定 brand_os：XOS / HIOS / unknown。"""
        tran_type = self._getprop("ro.tranos.type").upper()
        if "HIOS" in tran_type:
            return "HIOS"
        if "XOS" in tran_type:
            return "XOS"
        series = self._getprop("ro.os_product.series").upper()
        if "HIOS" in series:
            return "HIOS"
        if "XOS" in series:
            return "XOS"
        # 兜底：按品牌推断（TECNO→HIOS / Infinix→XOS 为常见对应，仅兜底）
        brand = self._getprop("ro.product.brand").lower()
        if "tecno" in brand:
            return "HIOS"
        if "infinix" in brand:
            return "XOS"
        return "unknown"

    def _detect_chip(self) -> str:
        """判定芯片平台：MTK / 高通 / 展锐 / unknown。"""
        platform = self._getprop("ro.board.platform").lower()
        hardware = self._getprop("ro.hardware").lower()
        text = f"{platform} {hardware}"
        if any(kw in text for kw in ("mt", "mediatek")):
            return "MTK"
        if any(kw in text for kw in ("qcom", "msm", "kona", "lahaina")):
            return "高通"
        if any(kw in text for kw in ("ums", "sp", "unisoc")):
            return "展锐"
        return "unknown"

    def _evaluate_spd_gate(self, case: TestCase) -> CaseResult | None:
        """在任何 UI/录屏操作前执行 SPD 门控；放行时返回 ``None``。"""
        required = list(getattr(case, "required_spd_features", []) or [])
        if not required:
            return None
        if self.spd_feature_gate is None:
            self.spd_feature_gate = SpdFeatureGate(
                getprop=lambda name: self._adb_run(
                    ["shell", "getprop", name], 10, f"getprop {name}"
                )
            )
        started_at = datetime.now()
        gate_result = self.spd_feature_gate.evaluate(required)
        finished_at = datetime.now()
        duration = (finished_at - started_at).total_seconds()
        if gate_result.status == SpdGateStatus.SUPPORTED:
            logger.info("用例 %s 所需 SPD 特性均支持，继续执行", case.id)
            return None
        if gate_result.status == SpdGateStatus.UNSUPPORTED:
            logger.info("用例 %s 因机型 SPD 特性不支持而跳过", case.id)
            return CaseResult(
                case=case,
                status=CaseStatus.SKIPPED,
                step_results=[],
                duration=duration,
                started_at=started_at,
                finished_at=finished_at,
                skip_reason=gate_result.message,
            )

        safe_message = gate_result.message or "SPD 查询失败"
        error_message = f"{SPD_QUERY_ERROR_PREFIX} {safe_message}"
        logger.error("用例 %s 的 SPD 特性门控查询失败", case.id)
        return CaseResult(
            case=case,
            status=CaseStatus.ERROR,
            step_results=[
                StepResult(
                    step=TestStep(
                        action="查询当前机型的 SPD 特性支持状态",
                        assertion="用例要求的 SPD 特性均明确支持",
                        screenshot_after=False,
                    ),
                    status=StepStatus.ERROR,
                    duration=duration,
                    agent_steps=0,
                    error_message=error_message,
                )
            ],
            duration=duration,
            started_at=started_at,
            finished_at=finished_at,
        )

    def _evaluate_platform_gate(self, case: TestCase) -> CaseResult | None:
        if not case.platform_branches:
            return None
        branch = select_platform_branch(case, self._read_device_fingerprint())
        if branch is None or not branch.skip:
            return None
        now = datetime.now()
        return CaseResult(
            case=case, status=CaseStatus.SKIPPED, step_results=[], duration=0.0,
            started_at=now, finished_at=now,
            skip_reason=branch.skip_reason.strip() or "当前设备不支持此平台分支",
        )

    def _annotate_case_instance(self, result: CaseResult, case: TestCase) -> CaseResult:
        """Attach occurrence metadata to every result, including precomputed skips."""
        index = next((i for i, c in self._case_registry_by_index.items() if c is case), None)
        original_id, occurrence = self._case_instance_meta.get(index, (case.id, None))
        result.duplicate_case_id = occurrence is not None
        result.duplicate_occurrence = occurrence
        return result

    def run_case(self, case: TestCase) -> CaseResult:
        """执行单个测试用例（薄包装，实际流程见 ``_run_case_attempts``）。

        包装层负责 Crash/ANR 证据的生命周期：``_crash_ctx`` 只在本次 run_case 内、
        前置门通过后才非 None，``finally`` 一律清空（套件级步骤与下一条用例的门禁
        步骤因此不会被采样）。``DeviceConnectionError`` 原样上抛（不采集）。
        """
        self._crash_ctx = None
        self._crash_evidence = None
        try:
            result = self._run_case_attempts(case)
            result = self._apply_crash_evidence(result)   # 永不抛；无证据时原样返回
            return self._trim_case_raw_data(result)       # §4.7 预算分配；永不抛
        finally:
            self._crash_ctx = None
            self._crash_evidence = None

    def _run_case_attempts(self, case: TestCase) -> CaseResult:
        """执行单个测试用例。

        流程:
            0. 按 required_spd_features 执行 SPD 门控；不支持跳过，查询异常报错
            1. 执行用例级 setup，失败则标记 ERROR 并跳过所有步骤
            2. 按顺序执行步骤，某步骤失败则终止后续步骤
            3. 如果失败且 max_retries > 0，重置 agent 并重试
            4. 无论成功失败，始终执行 teardown
            2. 按顺序执行步骤，某步骤失败则终止后续步骤
            3. 如果失败且 max_retries > 0，重置 agent 并重试
            4. 无论成功失败，始终执行 teardown

        Args:
            case: 要执行的测试用例。

        Returns:
            CaseResult 包含用例状态、步骤结果和耗时。
        """
        # Resolve a stable output identity without changing the source case ID.
        instance_index = next((i for i, c in self._case_registry_by_index.items() if c is case), None)
        _original_id, _occurrence = self._case_instance_meta.get(instance_index, (case.id, None))
        output_case_id = (
            f"{case.id}__occurrence-{_occurrence}" if _occurrence is not None else case.id
        )
        if self.screenshot_manager:
            self.screenshot_manager.set_context(
                output_case_id, "execution", getattr(case, "module", "") or ""
            )
        platform_result = self._evaluate_platform_gate(case)
        if platform_result is not None:
            return platform_result
        spd_result = self._evaluate_spd_gate(case)
        if spd_result is not None:
            return spd_result

        # 方案 B：执行前按当前设备指纹选分支，用所选分支 steps 覆盖执行用 steps。
        # 无 platform_branches 的单平台用例 select_branch 恒返回顶层 case.steps，
        # 此时不做任何替换，既有行为 0 改变（向后兼容硬约束）。
        if getattr(case, "platform_branches", None):
            fingerprint = self._read_device_fingerprint()
            selected_steps = select_branch(case, fingerprint)
            if selected_steps is not case.steps:
                logger.info(
                    "用例 %s 按指纹(brand_os=%s, chip=%s)选分支，执行 %d 步",
                    case.id, fingerprint.brand_os, fingerprint.chip, len(selected_steps),
                )
                case = replace(case, steps=selected_steps)

        # @luma: 的相对基准按用例隔离：跨用例保留会让"变暗"判到上一条用例的画面上
        self.luma_tracker.reset()

        started_at = datetime.now()
        step_results: list[StepResult] = []
        retry_records: list[dict[str, Any]] = []
        case_status = CaseStatus.PASSED
        device_lost = False
        device_frozen = False

        # 开始录屏（每个用例一段录屏）
        if self.screen_record_manager:
            module = getattr(case, "module", "") or ""
            self.screen_record_manager.start(output_case_id, module=module)

        try:
            # 0. 用例前归位：回桌面 + 清引导弹窗（刷机开机后的教程弹窗会挡住一切操作）。
            #    setup 首步已是 @adb:home 时只跳过重复的 home，**弹窗清理照做**
            #    —— home 本身并不会关掉盖在桌面上的引导弹窗。
            if getattr(self.config, "case_home_reset", True):
                self._reset_to_home(skip_home=self._setup_starts_with_home(case))
                # 归位后检测卡死：命中 → 抓现场 + 恢复；恢复不了抛 DeviceFrozenError 停跑本套件
                self._freeze_guard_after_reset(output_case_id)

            # 0.5 前置门：判"这条用例在当前设备上该不该跑"，不成立 → SKIPPED。
            #     放在 setup 之前 —— 条件都不成立，归位/授权这些准备动作没必要做。
            #     缺省 precondition 为空时这里是空转，行为与既有完全一致。
            pre_passed, pre_results, skip_reason = self._run_precondition(case)
            if not pre_passed:
                return CaseResult(
                    case=case,
                    status=CaseStatus.SKIPPED,
                    step_results=pre_results,
                    duration=(datetime.now() - started_at).total_seconds(),
                    started_at=started_at,
                    finished_at=datetime.now(),
                    skip_reason=skip_reason,
                )

            # 0.6 Crash/ANR 证据窗口起点：前置门通过后、setup 之前（开关关 → None，零采集）
            self._crash_ctx = self._begin_crash_evidence(case, output_case_id)

            # 1. 执行用例级 setup
            # 带回 setup 步骤结果：失败时报告里要能看到是哪一步、报了什么错
            setup_passed, setup_results = self._run_setup(case)
            if not setup_passed:
                return CaseResult(
                    case=case,
                    status=CaseStatus.ERROR,
                    # 前置门的步骤结果一并带上：报告里要能看到"门是过了的"，
                    # 否则 setup 失败时看不出前置判断到底有没有执行
                    step_results=pre_results + setup_results,
                    duration=(datetime.now() - started_at).total_seconds(),
                    started_at=started_at,
                    finished_at=datetime.now(),
                )

            # 2. 逐步执行
            case_start_time = time.time()
            case_timeout_hit = False
            for step in case.steps:
                # 用例级超时预检：剩余预算不足时直接跳过剩余步骤
                elapsed = time.time() - case_start_time
                if case.timeout and elapsed >= case.timeout:
                    case_timeout_hit = True
                    break

                step_result = self._execute_step(
                    step, exec_mode=case.exec_mode, idempotent=case.idempotent_replay
                )
                step_results.append(step_result)

                # SKIPPED（幂等前置命中：目标态已成立）视为通过，继续后续步骤；
                # 仅 FAILED / ERROR 才终止用例。
                if step_result.status in (StepStatus.FAILED, StepStatus.ERROR):
                    case_status = (
                        CaseStatus.ERROR
                        if step_result.status == StepStatus.ERROR
                        else CaseStatus.FAILED
                    )
                    break

                # 步骤跑完后再核对用例累计耗时
                if case.timeout and (time.time() - case_start_time) >= case.timeout:
                    case_timeout_hit = True
                    break

            if case_timeout_hit:
                case_status = CaseStatus.ERROR
                # 为剩余未执行的步骤补 SKIPPED 结果，保证报告可观测
                executed = len(step_results)
                for skipped_step in case.steps[executed:]:
                    step_results.append(
                        StepResult(
                            step=skipped_step,
                            status=StepStatus.SKIPPED,
                            duration=0.0,
                            agent_steps=0,
                            assert_result=None,
                            error_message=f"用例超时（{case.timeout}s），跳过剩余步骤",
                            screenshots=[],
                        )
                    )

            # 3. 重试逻辑
            #
            # agent 可能为 None：未安装 Open-AutoGLM 时 __main__ 会以 agent=None 构造
            # runner（此时只有 @adb: 直通步骤 + @adb: 命令断言可跑）。这种环境下自然
            # 语言步骤必然失败并走到这里，若直接 self.agent.reset() 会抛
            # AttributeError: 'NoneType' object has no attribute 'reset'，
            # 把「缺依赖」这个真实原因盖成一个看不懂的空指针异常。
            # 没有 agent 时重试也不可能变好（同样跑不了自然语言步骤），直接跳过。
            if (
                case_status != CaseStatus.PASSED
                and self.config.max_retries > 0
                and self.agent is None
            ):
                logger.warning(
                    "未安装 Open-AutoGLM（agent 不可用），跳过用例 %s 的重试；"
                    "自然语言步骤需安装后才能执行",
                    case.id,
                )
            elif (
                case_status != CaseStatus.PASSED
                and self.config.max_retries > 0
                and self._crash_evidence_blocks_retry()
            ):
                # 首次尝试已命中被测包/system_server 的确定性崩溃证据：重试只会掩盖它（D10），
                # 保留首次尝试的 step_results，由 run_case 包装层改判。
                pass
            elif case_status != CaseStatus.PASSED and self.config.max_retries > 0:
                prev_reason, prev_idx = self._classify_attempt_failure(
                    step_results, case_status, case_timeout_hit
                )
                for _retry in range(self.config.max_retries):
                    retry_record: dict[str, Any] = {
                        "attempt": _retry + 2,          # 首次执行记 1，第一次重试记 2
                        "retry_reason": prev_reason,
                        "failed_step_index": prev_idx,
                        "relaxed_step_index": None,
                        "effective_timeout": None,
                    }
                    retry_records.append(retry_record)
                    # reset 失败不应掩盖原始失败原因（与本文件其余两处 reset 保持一致）
                    try:
                        self.agent.reset()
                    except Exception as reset_exc:  # noqa: BLE001
                        logger.warning("重试前 agent.reset() 失败: %s", reset_exc)

                    # 重试前同样归位（与首次执行第 0 步一致）：上一次尝试失败在半途，
                    # 设备可能停在任意界面。SF-202608-310476-01 在 20261004 X6878 / 20261010 LK7K
                    # 两轮都是"重试挂在第 1 步「桌面下滑进全局搜索」"、而首次尝试已跑了 ~40s；
                    # 本地复现：首次若停在设置应用里，重试那一滑落在设置页上、必败。报告只留
                    # 最后一次尝试，真正的首次失败点就被这条误导性失败盖掉。setup 不含 home 的用例
                    # 尤其依赖这一步 —— 项目约定归位是执行器职责、不写进 case 级 setup。
                    if getattr(self.config, "case_home_reset", True):
                        self._reset_to_home(skip_home=self._setup_starts_with_home(case))
                        self._freeze_guard_after_reset(output_case_id)

                    # 重新执行 setup (需求 8.4)
                    setup_passed, _ = self._run_setup(case)
                    if not setup_passed:
                        retry_record["result"] = "setup_failed"
                        prev_reason, prev_idx = "setup_failed", None
                        continue

                    step_results = []
                    case_status = CaseStatus.PASSED
                    case_start_time = time.time()
                    case_timeout_hit = False

                    for step_idx, step in enumerate(case.steps):
                        elapsed = time.time() - case_start_time
                        if case.timeout and elapsed >= case.timeout:
                            case_timeout_hit = True
                            break

                        # 上一次是"有进展的步骤超时"：只给超时的那一步放宽预算
                        run_step = step
                        relax_info: dict[str, Any] | None = None
                        if (
                            prev_reason == RETRY_REASON_PROGRESSED_TIMEOUT
                            and step_idx == prev_idx
                        ):
                            relax_info = self._relaxed_step_timeout(
                                step, case, case_start_time
                            )
                            if relax_info is not None:
                                relax_info["relaxed_step_index"] = step_idx
                                run_step = replace(
                                    step, timeout=relax_info["effective_timeout"]
                                )
                                retry_record.update(relax_info)
                                logger.warning(
                                    "用例 %s 重试：第 %d 步上次有进展超时，步骤超时 %ss → %ss"
                                    "（倍数 %.2f，用例剩余 %s）",
                                    case.id, step_idx + 1, relax_info["original_timeout"],
                                    relax_info["effective_timeout"], relax_info["scale"],
                                    relax_info["case_remaining"],
                                )

                        step_result = self._execute_step(
                            run_step,
                            exec_mode=case.exec_mode,
                            idempotent=case.idempotent_replay,
                        )
                        if run_step is not step:
                            # 报告里仍指向用例原始步骤；放宽信息写进 metadata 便于核对
                            step_result.step = step
                            step_result.metadata = {
                                **(step_result.metadata or {}),
                                "relaxed_timeout": relax_info,
                            }
                        step_results.append(step_result)
                        # SKIPPED（幂等前置命中）视为通过继续；仅 FAILED / ERROR 终止。
                        if step_result.status in (StepStatus.FAILED, StepStatus.ERROR):
                            case_status = (
                                CaseStatus.ERROR
                                if step_result.status == StepStatus.ERROR
                                else CaseStatus.FAILED
                            )
                            break

                        if case.timeout and (time.time() - case_start_time) >= case.timeout:
                            case_timeout_hit = True
                            break

                    if case_timeout_hit:
                        case_status = CaseStatus.ERROR
                        executed = len(step_results)
                        for skipped_step in case.steps[executed:]:
                            step_results.append(
                                StepResult(
                                    step=skipped_step,
                                    status=StepStatus.SKIPPED,
                                    duration=0.0,
                                    agent_steps=0,
                                    assert_result=None,
                                    error_message=f"用例超时（{case.timeout}s），跳过剩余步骤",
                                    screenshots=[],
                                )
                            )

                    retry_record["result"] = case_status.value
                    if case_status == CaseStatus.PASSED:
                        break
                    prev_reason, prev_idx = self._classify_attempt_failure(
                        step_results, case_status, case_timeout_hit
                    )

        except DeviceConnectionError:
            # 需求 12.1: ADB 断连需要传播到 run_suite 处理（设备已掉线，不再采集证据）
            device_lost = True
            raise

        except DeviceFrozenError:
            # 卡死且恢复失败：传播到 run_suite 停跑本套件。teardown 不做 ——
            # 卡死设备上 input 类命令会卡到超时，跑了也只是白等。
            device_frozen = True
            raise

        except Exception as exc:
            logger.error("用例执行异常: %s", exc)
            case_status = CaseStatus.ERROR

        finally:
            # 4. 始终执行 teardown (需求 5.3)；设备卡死时跳过（见上）
            if not device_frozen:
                self._run_teardown(case)

            # 4.5 Crash/ANR 证据最终采集：teardown 之后、录屏 stop 之前（覆盖所有退出路径）
            if not device_lost and not device_frozen:
                self._crash_evidence = self._finish_crash_evidence()
            crash_decisive = bool(self._crash_evidence and self._crash_evidence.get("decisive"))

            # 5. 停止录屏，根据用例结果决定是否保留（被测包崩溃的用例保留录屏）
            if self.screen_record_manager:
                record_info = self.screen_record_manager.stop(
                    passed=(case_status == CaseStatus.PASSED and not crash_decisive)
                )
                if record_info:
                    logger.info("录屏已保存: %s", record_info.path)

        finished_at = datetime.now()
        # Attach occurrence metadata without changing the source case ID/YAML.
        instance_index = next((i for i, c in self._case_registry_by_index.items() if c is case), None)
        original_id, occurrence = self._case_instance_meta.get(instance_index, (case.id, None))
        return CaseResult(
            case=case,
            status=case_status,
            step_results=step_results,
            duration=(finished_at - started_at).total_seconds(),
            started_at=started_at,
            finished_at=finished_at,
            duplicate_case_id=occurrence is not None,
            duplicate_occurrence=occurrence,
            retry_records=retry_records,
        )

    def _classify_attempt_failure(
        self, step_results: list[StepResult], case_status: CaseStatus, case_timeout_hit: bool,
    ) -> tuple[str, int | None]:
        """归纳一次尝试的失败原因，返回 (retry_reason, 失败步骤在 case.steps 中的索引)。

        步骤超时按超时诊断的 step_count 区分：>= progressed_timeout_min_steps 记
        progressed_step_timeout（Agent 有进展、没收敛），否则 stalled_step_timeout。
        其它失败沿用用例状态原值（failed / error），用例总超时记 case_timeout。
        """
        if case_timeout_hit:
            return RETRY_REASON_CASE_TIMEOUT, None
        failed_idx = None
        for i, sr in enumerate(step_results):
            if sr.status in (StepStatus.FAILED, StepStatus.ERROR):
                failed_idx = i
        if failed_idx is None:
            return case_status.value, None
        sr = step_results[failed_idx]
        diag = sr.diagnostic if isinstance(sr.diagnostic, dict) else None
        is_agent_timeout = sr.status == StepStatus.ERROR and (
            (diag is not None and "timeout_seconds" in diag)
            or (sr.error_message or "").startswith("步骤执行超时")
        )
        if not is_agent_timeout:
            return case_status.value, failed_idx
        min_steps = int(getattr(self.config, "progressed_timeout_min_steps", 2) or 0)
        sc = diag.get("step_count") if diag is not None else None
        if (
            min_steps > 0 and isinstance(sc, int) and not isinstance(sc, bool)
            and sc >= min_steps
        ):
            return RETRY_REASON_PROGRESSED_TIMEOUT, failed_idx
        return RETRY_REASON_STALLED_TIMEOUT, failed_idx

    def _relaxed_step_timeout(
        self, step: TestStep, case: TestCase, case_start_time: float,
    ) -> dict[str, Any] | None:
        """计算重试时"有进展超时"那一步的放宽预算；倍数 <= 1.0 返回 None（不放宽）。

        生效值 = min(原值 × 倍数, 用例剩余预算)，且不低于原值 —— 用例剩余预算不足时
        不把这一步压到比首次还短（与现行"步骤预算不受用例剩余预算截断"一致）。
        """
        scale = float(getattr(self.config, "progressed_timeout_retry_scale", 1.0) or 1.0)
        if scale <= 1.0:
            return None
        original = int(step.timeout)
        scaled = int(math.ceil(original * scale))
        remaining: float | None = None
        effective = scaled
        if case.timeout:
            remaining = case.timeout - (time.time() - case_start_time)
            if effective > remaining:
                effective = max(original, int(remaining))
        return {
            "original_timeout": original,
            "scaled_timeout": scaled,
            "effective_timeout": effective,
            "scale": scale,
            "case_remaining": round(remaining, 1) if remaining is not None else None,
            "capped_by_case_budget": effective < scaled,
        }

    def run_suite(self, suite_path: str) -> SuiteResult:
        """执行整个测试套件。

        流程:
            1. 通过 TestCaseLoader 加载套件
            2. 通过 filter_cases 过滤用例
            3. 执行套件级 setup，失败则跳过所有用例
            4. 逐个执行用例，支持 stop_on_failure
            5. 无论成功失败，始终执行套件级 teardown
            6. 构建并返回 SuiteResult

        Args:
            suite_path: YAML 套件文件路径。

        Returns:
            SuiteResult 包含所有用例结果和统计汇总。
        """
        started_at = datetime.now()
        self._freeze_guard_events = []

        # 1. 加载套件
        loader = TestCaseLoader()
        suite = loader.load_suite(suite_path)
        validation_errors = loader.validate_suite(suite)
        non_duplicate_errors = [e for e in validation_errors if "用例 ID 重复:" not in e]
        if non_duplicate_errors:
            from autoglm_test.exceptions import SuiteLoadError
            raise SuiteLoadError("套件校验失败: " + "; ".join(non_duplicate_errors))

        # 填充 @case: 注册表 & 记录套件目录（供变量替换查找凭证文件）
        self._suite_dir = os.path.dirname(os.path.abspath(suite_path))
        self._case_registry = {c.id: c for c in suite.cases}
        self._case_registry_ambiguous = {
            case_id for case_id, positions in TestCaseLoader().duplicate_ids(suite).items()
            if len(positions) > 1
        }
        self._case_registry_by_index = {i: c for i, c in enumerate(suite.cases)}
        positions: dict[str, list[int]] = {}
        for i, c in enumerate(suite.cases):
            positions.setdefault(c.id, []).append(i + 1)
        self._case_instance_meta = {
            i: (c.id, positions[c.id].index(i + 1) + 1 if len(positions[c.id]) > 1 else None)
            for i, c in enumerate(suite.cases)
        }
        self._secrets = None  # 重置，下次用时重新从当前套件目录查找

        # 2. 过滤用例
        cases = filter_cases(
            suite.cases,
            tags_filter=self.config.tags_filter,
            priority_filter=self.config.priority_filter,
        )

        case_results: list[CaseResult] = []
        suite_setup_failed = False
        suite_precondition_skip_reason: str | None = None

        # 2.5 设备就绪预检（需求 15）：未就绪 → **先尝试恢复**，恢复后仍未就绪才
        #     把全部用例标记 SKIPPED、不执行 setup。
        device_not_ready = False
        if self.device_readiness_checker is not None:
            try:
                self._device_readiness_result = self.device_readiness_checker.check()
                # 记录"这台设备本轮曾被观察到已激活"。必须在**判定之前**记，
                # 且每个套件都记 —— 它是后续套件区分"真新机"与"被用例改坏"的唯一依据
                # （见 _is_stale_oobe_state）。
                _note_provisioned_state(
                    self.config.device_id, self._device_readiness_result
                )
                if not getattr(self._device_readiness_result, "ready", False):
                    # 能恢复的先恢复：应用门禁不跑刷机插件，设备是"上一轮用完"的状态
                    # （灭屏/锁屏/停在别的应用），拦下来等于什么都没验。
                    self._device_readiness_result = self._recover_device_readiness(
                        self._device_readiness_result
                    )
                if not getattr(self._device_readiness_result, "ready", False):
                    device_not_ready = True
                    logger.warning(
                        "设备就绪预检未通过（%s），跳过全部用例",
                        getattr(self._device_readiness_result, "classification", "?"),
                    )
                elif getattr(self._device_readiness_result, "tolerated", False):
                    # 未就绪但按 AUTOGLM_READINESS_TOLERATE 容忍放行：只告警不拦截，
                    # 继续执行用例（用例自带 @adb:home 等归位步骤）。
                    logger.warning(
                        "设备就绪预检未通过（%s），已按容忍配置放行，继续执行全部用例",
                        getattr(self._device_readiness_result, "classification", "?"),
                    )
            except Exception as exc:  # noqa: BLE001 - 预检异常不应崩溃执行
                logger.warning("设备就绪预检异常: %s", type(exc).__name__)

        if device_not_ready:
            # skip_reason 必须带上分类：不写的话报告里只有"跳过"两个字，
            # 上层（插件 failure_classifier）也只能给出 "用例被跳过" 这种无信息量的
            # detail —— 实测 286 条被连带跳过时，靠报告完全查不出是设备问题。
            readiness_reason = self._describe_readiness_skip()
            for case in cases:
                case_results.append(self._annotate_case_instance(CaseResult(
                    case=case,
                    status=CaseStatus.SKIPPED,
                    step_results=[],
                    duration=0.0,
                    skip_reason=readiness_reason,
                ), case))
            finished_at = datetime.now()
            skipped_result = SuiteResult(
                suite=suite,
                case_results=case_results,
                duration=(finished_at - started_at).total_seconds(),
                total=len(case_results),
                passed=0,
                failed=0,
                error=0,
                skipped=len(case_results),
                started_at=started_at,
                finished_at=finished_at,
            )
            self._finalize_diagnostics(skipped_result)
            self._generate_report(skipped_result)
            return skipped_result

        # 3. 预先评估所有用例的 SPD 门控。必须在套件 setup 之前完成，避免当前机型
        #    不支持的用例触发无意义的 UI/ADB 准备动作。门控结果在此暂存，后续循环
        #    直接复用；支持的用例仍由 run_case 在执行前再次走实例内缓存的门控路径。
        spd_gate_results: dict[int, CaseResult] = {}
        executable_cases: list[TestCase] = []
        case_indices = {id(case): i for i, case in enumerate(cases)}
        platform_skip_count = 0
        for case in cases:
            spd_result = self._evaluate_platform_gate(case)
            if spd_result is not None:
                platform_skip_count += 1
            else:
                spd_result = self._evaluate_spd_gate(case)
            if spd_result is None:
                executable_cases.append(case)
            else:
                spd_gate_results[case_indices[id(case)]] = spd_result

        try:
            # 3.5 套件级适用性门（suite.precondition）：判"这整套在当前设备上该不该跑"。
            #     放在 setup **之前** —— 整套都不适用时，回桌面/拉起应用这些准备动作
            #     没必要做，也不该留下 UI 副作用（与 case 级 precondition 同一原则）。
            #     与 setup 的唯一区别是失败语义：这里不归环境问题，见
            #     models.TestSuite.precondition 与 _SKIP_REASON_SUITE_PRECONDITION_PREFIX。
            for index, step in enumerate(suite.precondition if executable_cases else [],
                                         start=1):
                result = self._execute_step(step)
                if result.status != StepStatus.PASSED:
                    suite_precondition_skip_reason = (
                        f"{_SKIP_REASON_SUITE_PRECONDITION_PREFIX}"
                        f"（第 {index}/{len(suite.precondition)} 条）: {step.action}"
                    )
                    if result.error_message:
                        suite_precondition_skip_reason += f" —— {result.error_message}"
                    logger.info(
                        "套件 %s 整套跳过：%s", suite.name, suite_precondition_skip_reason
                    )
                    break
            if suite.precondition and suite_precondition_skip_reason is None and executable_cases:
                logger.info(
                    "套件 %s 的前置门全部成立（%d 条）", suite.name, len(suite.precondition)
                )

            # 4. 执行套件级 setup。没有任何可执行用例时不执行 setup，避免 SPD 全量
            #    skip/query error 场景仍产生 UI 副作用；套件 teardown 仍按原约定执行。
            #    套件前置门已判不适用时同样跳过 setup。
            skip_setup = suite_precondition_skip_reason is not None or not executable_cases
            for step in [] if skip_setup else suite.setup:
                result = self._execute_step(step)
                if result.status != StepStatus.PASSED:
                    suite_setup_failed = True
                    break

            # 5. 执行用例
            if suite_precondition_skip_reason is not None or suite_setup_failed:
                # 整套未执行 → 未预先判定的用例标记为 SKIPPED；SPD 门控已有明确结果的
                # 用例保留其原始 SKIPPED/ERROR，不被套件级结果覆盖。
                # 两种原因的 skip_reason 不同：precondition=不适用（正常跳过），
                # setup=环境准备失败（带 DEVICE_NOT_READY 前缀，归 platform_failure）。
                suite_skip_reason = (
                    suite_precondition_skip_reason
                    if suite_precondition_skip_reason is not None
                    else _SKIP_REASON_SUITE_SETUP_FAILED
                )
                for case in cases:
                    precomputed = spd_gate_results.get(case_indices[id(case)])
                    case_results.append(precomputed or CaseResult(
                        case=case,
                        status=CaseStatus.SKIPPED,
                        step_results=[],
                        duration=0.0,
                        skip_reason=suite_skip_reason,
                    ))
            else:
                stopped = False
                device_lost = False
                # 设备卡死且恢复失败时的 skip_reason（带 DEVICE_NOT_READY 前缀）；None=未卡死
                device_frozen_reason: str | None = None
                for i, case in enumerate(cases):
                    if stopped or device_lost or device_frozen_reason:
                        # 剩余用例标记为 SKIPPED (需求 4.4 / 12.2)
                        # 原因要分开写：device_lost / 卡死是环境问题（需要人看设备），
                        # stopped 是主动停止（正常控制流），归因责任方不同。
                        case_results.append(CaseResult(
                            case=case,
                            status=CaseStatus.SKIPPED,
                            step_results=[],
                            duration=0.0,
                            skip_reason=(
                                device_frozen_reason if device_frozen_reason
                                else _SKIP_REASON_DEVICE_LOST if device_lost
                                else _SKIP_REASON_RUN_STOPPED
                            ),
                        ))
                        continue

                    precomputed = spd_gate_results.get(case_indices[id(case)])
                    if precomputed is not None:
                        case_result = precomputed
                    else:
                        try:
                            case_result = self.run_case(case)
                        except DeviceFrozenError as exc:
                            # 归位后检测到卡死且恢复失败：当前用例与剩余用例都不执行，
                            # 统一记 DEVICE_NOT_READY（插件按前缀归 platform_failure）。
                            logger.error("设备卡死，停跑本套件剩余用例: %s", exc.skip_reason)
                            device_frozen_reason = exc.skip_reason
                            case_results.append(CaseResult(
                                case=case,
                                status=CaseStatus.SKIPPED,
                                step_results=[],
                                duration=0.0,
                                skip_reason=device_frozen_reason,
                            ))
                            continue
                        except DeviceConnectionError as exc:
                            # 需求 12.1: ADB 设备断连 → 当前用例 ERROR
                            logger.error("ADB 设备断连: %s", exc)
                            case_result = CaseResult(
                                case=case,
                                status=CaseStatus.ERROR,
                                step_results=[],
                                duration=0.0,
                            )
                            case_results.append(case_result)

                            # 尝试重连
                            if self._reconnect_device():
                                # 重连成功，继续执行后续用例
                                continue
                            else:
                                # 需求 12.2: 重连失败 → 剩余用例 SKIPPED
                                device_lost = True
                                continue

                    case_results.append(case_result)

                    # stop_on_failure 检查
                    if (
                        self.config.stop_on_failure
                        and case_result.status in (CaseStatus.FAILED, CaseStatus.ERROR)
                    ):
                        stopped = True

        finally:
            # Explicit platform-only skips never enter the business lifecycle.
            all_platform_skipped = bool(cases) and platform_skip_count == len(cases)
            for step in [] if all_platform_skipped else suite.teardown:
                try:
                    self._execute_step(step)
                except Exception as exc:
                    logger.warning("套件 teardown 步骤执行失败: %s", exc)

        # Attach occurrence metadata in source execution order, including skipped/precomputed results.
        occurrence_counts: dict[str, int] = {}
        duplicate_ids = {case_id for case_id, positions in TestCaseLoader().duplicate_ids(suite).items()}
        for cr in case_results:
            case_id = str(cr.case.id)
            occurrence_counts[case_id] = occurrence_counts.get(case_id, 0) + 1
            if case_id in duplicate_ids:
                cr.duplicate_case_id = True
                cr.duplicate_occurrence = occurrence_counts[case_id]

        finished_at = datetime.now()
        passed = sum(1 for r in case_results if r.status == CaseStatus.PASSED)
        failed = sum(1 for r in case_results if r.status == CaseStatus.FAILED)
        error = sum(1 for r in case_results if r.status == CaseStatus.ERROR)
        skipped = sum(1 for r in case_results if r.status == CaseStatus.SKIPPED)

        suite_result = SuiteResult(
            suite=suite,
            case_results=case_results,
            duration=(finished_at - started_at).total_seconds(),
            total=len(case_results),
            passed=passed,
            failed=failed,
            error=error,
            skipped=skipped,
            started_at=started_at,
            finished_at=finished_at,
        )

        # 7. 落盘诊断产物（需求 19）+ 自动生成报告
        self._finalize_diagnostics(suite_result)
        self._generate_report(suite_result)

        return suite_result

    def _generate_report(self, suite_result: SuiteResult) -> None:
        """生成 HTML/JSON 报告（失败不致命）。"""
        try:
            from autoglm_test.reporter import TestReporter
            reporter = TestReporter(self.config.output_dir)
            for cr in suite_result.case_results:
                reporter.add_case_result(cr)
            reporter.generate(suite_result)
            logger.info("报告已生成: %s/", self.config.output_dir)
        except Exception as exc:
            logger.warning("报告生成失败: %s", exc)

    def _finalize_diagnostics(self, suite_result: SuiteResult) -> None:
        """聚合并落盘结构化诊断产物（需求 19）。

        未启用（config.diagnostic_artifact_enabled=False）时直接返回，行为与既有一致。
        落盘/同步失败时在 SuiteResult 标注 diagnostic_artifact_ok=False，供上层判定本次
        运行不应视为完全成功（需求 19.5/19.6）。
        """
        if not self.config.diagnostic_artifact_enabled:
            return
        # 聚合各步骤截图诊断到产物
        shot_diags: list[dict[str, Any]] = []
        for cr in suite_result.case_results:
            for sr in cr.step_results:
                if getattr(sr, "screenshot_diagnosis", None):
                    shot_diags.append(sr.screenshot_diagnosis)
        artifact = DiagnosticArtifact(
            device_readiness=(
                self._device_readiness_result.to_dict()
                if self._device_readiness_result is not None
                else None
            ),
            screenshot_diagnostics=shot_diags,
            api_probe=(
                self._api_probe_result.to_dict()
                if self._api_probe_result is not None
                else None
            ),
            agent_telemetry=self.telemetry.to_dict() if self.telemetry else None,
        )
        freeze_events = getattr(self, "_freeze_guard_events", None)
        if freeze_events:
            artifact.extra["freeze_guard"] = list(freeze_events)
        result = write_artifact(
            artifact, self.config.output_dir, syncer=self.artifact_syncer
        )
        suite_result.diagnostic_artifact_path = result.relative_path
        suite_result.diagnostic_artifact_hash = result.integrity_hash
        ok = result.success and (result.synced is not False)
        suite_result.diagnostic_artifact_ok = ok
        if not ok:
            suite_result.diagnostic_artifact_error = (
                result.error_type or result.sync_error_type
            )
            logger.warning(
                "诊断产物落盘/同步未完全成功: error=%s sync_error=%s",
                result.error_type, result.sync_error_type,
            )


