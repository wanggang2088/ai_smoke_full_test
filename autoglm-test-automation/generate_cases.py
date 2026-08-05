"""
冒烟用例生成器 · CLI 脚本(方式二)

目标:将研发工程师输入的自然语言描述或标准化 CSV 转换为 17 字段完整 YAML 冒烟用例,
写入 `smoke/cases.yaml`。默认优先调用 OpenAI 兼容 API(autoglm-phone / glm-4 等),
失败时回退到本地规则引擎,保障离线可用。

对应详细设计:
  方舟1.0-研发自测冒烟/08-详细设计/01-用例生成/用例生成-详细设计.md §5.2 CLI 脚本接口
  .kiro/specs/generate-cases-cli-enhancement/design.md

用法:
  # 单条自然语言
  py generate_cases.py "打开设置,进入系统菜单,切换语言为英文" \\
      --output smoke/cases.yaml --dept-l3 系统应用一组 --dept-l2 系统应用开发部

  # 交互模式
  py generate_cases.py --interactive

  # 批量标准化 CSV
  py generate_cases.py --file testcase_standard.csv --output smoke/cases.yaml \\
      --dept-l3 系统应用一组 --dept-l2 系统应用开发部

  # 离线规则引擎
  py generate_cases.py --file testcase_standard.csv --no-ai

环境变量(从 .env 读取):
  AUTOGLM_API_KEY   OpenAI 兼容 API Key
  AUTOGLM_BASE_URL  API base_url,默认智谱 BigModel
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import random
import re
import sys
import time
from dataclasses import dataclass, field, asdict
from datetime import datetime
from pathlib import Path
from typing import Any, Literal, Optional

import yaml

try:
    from dotenv import load_dotenv
except Exception:  # pragma: no cover
    load_dotenv = None  # type: ignore

try:
    from openai import OpenAI  # type: ignore
    from openai import APIError, APITimeoutError, RateLimitError  # type: ignore
except Exception:  # pragma: no cover
    OpenAI = None  # type: ignore

    class APIError(Exception):
        pass

    class APITimeoutError(Exception):
        pass

    class RateLimitError(Exception):
        pass


# ============================================================================
# 常量区
# ============================================================================

DEFAULT_BASE_URL = "https://open.bigmodel.cn/api/paas/v4"
DEFAULT_MODEL = "autoglm-phone"
DEFAULT_OUTPUT = "smoke/cases.yaml"
# glm-5.1 渲染复杂用例(多步+可观测断言)常耗时 100~250s,30s 超时会导致大量 APITimeoutError
# 回退规则引擎,产物质量退化。放宽到 300s 并增加重试次数。
DEFAULT_TIMEOUT_SECONDS = 300.0
AI_MAX_RETRIES = 4
AI_TEMPERATURE = 0.2
PLACEHOLDER = "待填写"

# 渲染失败时,在回退规则引擎前先用 AI 重试的次数(利用采样随机性,重抽一次往往即成功)。
# 仅针对"AI 返回了内容但解析/校验失败(SchemaError)"和"API 失败(AIUnavailable)"两类回退场景。
AI_FALLBACK_RETRIES = 1
# 回退诊断日志:回退发生时把用例输入、AI 原始输出、异常类型/消息落盘到 <output>.fallback.log,
# 便于持续收集真实失败 pattern,针对性扩展 YAML 容错或调整提示词。
FALLBACK_LOG_SUFFIX = ".fallback.log"

# 列别名表,与 convert_cases.py / Excel标准化CSV格式.md 保持一致
COLUMN_ALIASES: dict[str, list[str]] = {
    "case_id": ["冒烟用例ID", "用例ID", "TestCase ID", "TC_ID", "Case ID", "ID", "id", "编号"],
    "name": ["用例名称", "TestCase Name", "Case Name", "标题", "名称"],
    "feature": ["系统特性", "特性", "feature", "功能"],
    "module": ["模块", "Module", "一级模块", "Jira模块", "所属模块"],
    "responsibility_field": ["子模块", "SubModule", "责任田", "二级模块", "sub_module"],
    "setup_raw": ["前提条件", "Precondition", "前置条件", "Setup", "前提"],
    "steps_raw": ["操作步骤", "Steps", "测试步骤", "Operation", "步骤"],
    "assertion_raw": ["预期结果", "Expected Result", "断言", "Expected", "期望结果", "预期"],
    "priority": ["优先级", "Priority", "Level", "等级", "级别"],
}
REQUIRED_CSV_FIELDS = ("case_id", "name", "module", "steps_raw", "assertion_raw", "priority")

# 关键字 → 模块 推断表(方式一/规则引擎共用)
MODULE_KEYWORDS: dict[str, str] = {
    # 注意:infer_module 按字典顺序首次命中即返回,更特定的长关键词必须排在通用短词之前
    # 例如 "SP面板" / "Smart Panel" 必须在 "面板" 前;"锁屏" 必须在 "屏" 前

    # ---------- 系统框架 / 桌面交互 ----------
    "SmartPanel": "SmartPanel",
    "Smart Panel": "SmartPanel",
    "SP面板": "SmartPanel",
    "智慧面板": "SmartPanel",
    "控制中心": "ControlCenter",
    "ControlCenter": "ControlCenter",
    "通知栏": "NotificationPanel",
    "通知中心": "NotificationPanel",
    "NotificationPanel": "NotificationPanel",
    "状态栏": "StatusBar",
    "StatusBar": "StatusBar",
    "快捷开关": "QuickSettings",
    "快捷设置": "QuickSettings",
    "QuickSettings": "QuickSettings",
    "锁屏": "LockScreen",
    "解锁": "LockScreen",
    "LockScreen": "LockScreen",
    "息屏显示": "AOD",
    "息屏": "AOD",
    "AOD": "AOD",
    "壁纸": "Wallpaper",
    "Wallpaper": "Wallpaper",
    "主题": "Theme",
    "Theme": "Theme",
    "最近任务": "Recents",
    "多任务": "Recents",
    "Recents": "Recents",
    "分屏": "SplitScreen",
    "SplitScreen": "SplitScreen",
    "小窗": "FloatingWindow",
    "悬浮窗": "FloatingWindow",
    "FloatingWindow": "FloatingWindow",
    "桌面": "Launcher",
    "Launcher": "Launcher",
    "应用抽屉": "Launcher",
    "游戏模式": "GameMode",
    "GameMode": "GameMode",
    "录屏": "ScreenRecorder",
    "屏幕录制": "ScreenRecorder",
    "ScreenRecorder": "ScreenRecorder",
    "截屏": "Screenshot",
    "截图": "Screenshot",
    "Screenshot": "Screenshot",

    # ---------- 系统应用 ----------
    "拨号": "Phone",
    "拨打": "Phone",
    "电话": "Phone",
    "Phone": "Phone",
    "Dialer": "Phone",
    "通话记录": "Phone",
    "联系人": "Contacts",
    "Contacts": "Contacts",
    "通讯录": "Contacts",
    "短信": "Messages",
    "信息": "Messages",
    "Messages": "Messages",
    "SMS": "Messages",
    "相册": "Gallery",
    "图库": "Gallery",
    "Gallery": "Gallery",
    "相机": "Camera",
    "拍照": "Camera",
    "录像": "Camera",
    "Camera": "Camera",
    "摄像头": "Camera",
    "浏览器": "Browser",
    "Browser": "Browser",
    "日历": "Calendar",
    "Calendar": "Calendar",
    "闹钟": "Clock",
    "时钟": "Clock",
    "秒表": "Clock",
    "倒计时": "Clock",
    "Clock": "Clock",
    "天气": "Weather",
    "Weather": "Weather",
    "计算器": "Calculator",
    "Calculator": "Calculator",
    "录音机": "SoundRecorder",
    "录音": "SoundRecorder",
    "SoundRecorder": "SoundRecorder",
    "文件管理": "Files",
    "文件": "Files",
    "Files": "Files",
    "FileManager": "Files",
    "便签": "Notes",
    "Notes": "Notes",
    "音乐": "Music",
    "Music": "Music",
    "视频": "Video",
    "视频播放": "Video",
    "Video": "Video",
    "收音机": "FMRadio",
    "FM": "FMRadio",
    "FMRadio": "FMRadio",
    "手电筒": "Flashlight",
    "Flashlight": "Flashlight",
    "放大镜": "Magnifier",
    "Magnifier": "Magnifier",
    "指南针": "Compass",
    "Compass": "Compass",
    "邮件": "Email",
    "Email": "Email",

    # ---------- 连接 / 网络 ----------
    "热点": "Hotspot",
    "个人热点": "Hotspot",
    "Hotspot": "Hotspot",
    "WiFi": "WiFi",
    "Wi-Fi": "WiFi",
    "无线网络": "WiFi",
    "蓝牙": "Bluetooth",
    "Bluetooth": "Bluetooth",
    "NFC": "NFC",
    "飞行模式": "Settings",
    "移动数据": "Mobile",
    "流量": "Mobile",
    "Mobile": "Mobile",
    "VPN": "Settings",

    # ---------- 输入法 / 系统服务 ----------
    "输入法": "IME",
    "IME": "IME",
    "语言和输入法": "Settings",

    # ---------- 设置(兜底,放后以免吞并上面的子模块) ----------
    "设置": "Settings",
    "Settings": "Settings",
    "系统设置": "Settings",

    # ---------- 三方 / 常用 App ----------
    "微信": "WeChat",
    "WeChat": "WeChat",
    "QQ": "QQ",
    "支付宝": "Alipay",
    "Alipay": "Alipay",
    "抖音": "Douyin",
    "Douyin": "Douyin",
    "小红书": "XHS",
    "淘宝": "Taobao",
    "美团": "Meituan",
    "滴滴": "Didi",
    "钉钉": "DingTalk",
    "Chrome": "Chrome",
    "Gmail": "Gmail",
    "Google Map": "GoogleMaps",
    "Google Maps": "GoogleMaps",
    "Play Store": "GooglePlay",
    "Google Play": "GooglePlay",
    "YouTube": "YouTube",
    "TikTok": "TikTok",
    "Instagram": "Instagram",
    "Facebook": "Facebook",
    "WhatsApp": "WhatsApp",
    "Line": "Line",
    "Telegram": "Telegram",
    "Zoom": "Zoom",
    "Spotify": "Spotify",
    "Boomplay": "Boomplay",
    "Phoenix": "PhoenixBrowser",
    "Phoenix Browser": "PhoenixBrowser",
}

# 真机关键词(项目规则 §7:命中则 device=real_device_only)
REAL_DEVICE_KEYWORDS = (
    # 通信/运营商/器件
    "WiFi", "蓝牙", "GPS", "传感器", "SIM", "信号", "通话", "拨打",
    "拍照", "录像", "NFC", "指纹", "相机", "摄像头", "运营商", "数据流量",
    "插卡", "拔卡", "热点",
    # 特定形态
    "Pad", "平板", "双系统",
    # 整机/系统流程
    "OOBE", "恢复出厂", "OTA", "T卡", "升级", "重启", "重新启动",
    "多用户", "儿童模式", "省电模式",
)

# 断言关键词模板
ASSERTION_TEMPLATES: list[tuple[str, str]] = [
    ("打开", "{target}已打开"),
    ("启动", "{target}已启动"),
    ("进入", "已进入{target}"),
    ("点击", "已点击{target}"),
    ("输入", "内容已输入"),
    ("发送", "发送成功"),
    ("搜索", "显示搜索结果"),
    ("返回", "已返回"),
    ("滑动", "页面已滑动"),
    ("滚动", "页面已滚动"),
    ("连接", "连接成功"),
    ("断开", "断开成功"),
    ("拍照", "拍照成功,照片已保存"),
    ("拨打", "拨号成功"),
    ("挂断", "通话已挂断"),
    ("切换", "切换成功"),
    ("选择", "选择成功"),
    ("确认", "确认成功"),
]

ASSERTION_LEADING_WORDS = ("检查", "验证", "确认", "查看", "确保", "检测", "应该", "应显示", "应该显示")

# AI System Prompt:对齐详细设计 §4.3
# 注意:用例最终由 autoglm-phone 视觉 Agent 逐步执行,Agent 靠"截图+动作描述"操作,
# 每个 agent 子步推理约 5~9s。提示词必须产出"AI 友好"的步骤,否则执行失败率极高
# (实测失败模式:探索型动作死循环超时、模糊断言无法判定完成、物理操作落点错误)。
SYSTEM_PROMPT = """你是 tOS 研发自测冒烟用例生成助手,负责把研发工程师输入的描述或标准化用例字段转换为符合冒烟用例规范的 YAML 格式。
生成的用例最终由 autoglm-phone 视觉 Agent 在真机上逐步自动执行,你必须产出"AI 可稳定执行"的步骤。

【基础字段规则】
1. 只输出 YAML 列表(以 "- id:" 开头),不要任何解释、前后缀、Markdown 代码围栏。
2. 每个用例必须包含以下 17 个字段:
   id, name, module, responsibility_field, dept_l3, dept_l2, level, tags,
   smoke_eligible, smoke_approved, device, priority, status, timeout, setup, steps, teardown
3. id 使用 "SF-YYYYMM-XXXXXX-NN" 占位格式(6 位随机数字 + 2 位序号)。
4. level 按 P0→L1 / P1→L1 / P2→L2 映射;未知默认 L2。
5. smoke_eligible 默认 true;smoke_approved 默认 false。
6. 前提条件拆解到 setup[].action;操作步骤按动作粒度拆到 steps[].action;预期结果对应 steps[].assertion。
7. 不出现"测试工程师""QA"字样,这是研发自测场景。
8. 如果补充了原输入未明确的断言,status 置 "pending_review";否则 "active"。

【物理操作必须用 @adb: 直通指令(关键,务必遵守)】
9. 凡是视觉 Agent 难以稳定完成、但有 adb 等价命令的物理操作,action 必须写成下列 @adb: 直通指令
   (YAML 中必须带引号,如 action: "@adb:home"),不要写自然语言交给 AI:
   - "@adb:home"            回桌面
   - "@adb:back"            返回上一级
   - "@adb:edit_mode"       长按桌面空白处进入桌面编辑模式(进入"壁纸/小部件/图标风格/设置"功能栏)
   - "@adb:rotate_landscape" 切横屏
   - "@adb:rotate_portrait"  切竖屏
   - "@adb:rotate_auto"     恢复自动旋转
   - "@adb:reboot"          整机重启
   典型映射:凡"长按桌面空白处/长按或捏合桌面/进入桌面编辑模式"一律改为 "@adb:edit_mode";
   "回到桌面/返回桌面主界面"用 "@adb:home";"返回上一页/点返回"用 "@adb:back";
   "旋转至横屏/竖屏""重启手机"分别用对应指令。
   边界:当物理操作与其它手势强耦合(如"长按某个图标/QSB""重复横竖屏切换""插卡后重启")时,
   不要强行替换,保留自然语言交给 AI。@adb: 步骤的 assertion 照常保留(由 AI 截图判断)。

【动作必须原子化且有明确终止条件(避免死循环超时)】
10. 每个 step.action 只做一个确定动作,禁止开放式/探索式描述。
    - 禁止:"左右滑动切换预装图标风格""反复滑动查看""尝试找到XX""不断切换直到XX"。
    - 改为确定次数+确定目标:"向左滑动一次""点击第2个颜色色块""点击名为'4×6'的网格选项"。
11. 动作描述用自然语言,不要写 XPath / 坐标 / 控件 ID。指明可见的目标文字/按钮名(如点击"图标风格"),
    必要时补充约束(如"不要打开系统设置App,不要使用搜索")。

【断言必须可判定(AI 能从一张截图明确判断真/假)】
12. assertion 必须描述截图上"可见的具体元素/文字/开关状态/选中态",避免"无异常""正常显示""正确切换"
    等不可量化措辞。
    - 弱:"图标显示无异常" → 强:"桌面顶部第一行可见图标且图标下方有应用名文字"。
    - 弱:"成功进入设置" → 强:"页面顶部显示标题'桌面设置'(Home Screen Settings)"。

【timeout 必须给足(autoglm-phone 单 agent 子步约 5~9s)】
13. step.timeout(秒):纯 @adb: 步骤填 15;单个 AI 操作步骤填 90。
14. case.timeout(秒)= 所有 step.timeout 之和再上浮 20%,且不小于 120;步骤多时据实加大(如 8 步约 480)。

【device 真机依赖判定(命中关键词必须 real_device_only)】
15. action/assertion/name 命中以下任一关键词,device 置 "real_device_only",否则 "any":
    SIM/运营商/数据流量/插卡/拔卡/热点、蓝牙/GPS/相机/拍照/NFC/指纹、
    Pad/平板/双系统、OOBE/恢复出厂/OTA/T卡/升级/重启/重新启动/多用户/儿童模式/省电模式。

【teardown 默认归位】
16. 每条用例 teardown 默认补一步 "@adb:home"(带引号),保证用例自包含、单独执行也能清场回桌面;
    若有特殊清理(关开关、删文件夹),在 "@adb:home" 之前补对应清理步骤,不要留空 teardown。
17. setup **不要**写"回到桌面/回桌面"这类起点归位步骤 —— 归位由执行框架自动完成
    (加载时补、每条用例执行前再清一次弹窗)。setup 只写真正的业务前提(如"确认已授予存储
    权限""确认最近30天有图片文件");没有业务前提时 setup 直接省略不写。
"""


# ============================================================================
# 数据类
# ============================================================================

@dataclass
class StdRow:
    line_no: int
    case_id: str = ""
    name: str = ""
    feature: str = ""
    module: str = ""
    responsibility_field: str = ""
    setup_raw: str = ""
    steps_raw: str = ""
    assertion_raw: str = ""
    priority: str = ""


@dataclass
class Defaults:
    dept_l3: str = PLACEHOLDER
    dept_l2: str = PLACEHOLDER
    module: Optional[str] = None
    responsibility_field: Optional[str] = None
    suite_name: Optional[str] = None
    suite_description: Optional[str] = None


@dataclass
class ValidationResult:
    ok: bool = True
    missing_required: list[str] = field(default_factory=list)
    placeholder_fields: list[str] = field(default_factory=list)
    auto_assertion_steps: list[int] = field(default_factory=list)


@dataclass
class RenderResult:
    case: Optional[dict] = None
    source_line: Optional[int] = None
    status: Literal["active", "pending_review", "skipped"] = "active"
    reason: str = ""
    used_ai: bool = False


@dataclass
class BatchReport:
    input_path: str = ""
    output_path: str = ""
    total: int = 0
    active: int = 0
    pending_review: int = 0
    skipped: list[tuple[int, str]] = field(default_factory=list)
    placeholder_summary: dict[str, int] = field(default_factory=dict)
    duration_seconds: float = 0.0
    ai_used: bool = False
    ai_failure_fallback_count: int = 0

    def emit_stdout(self) -> None:
        print()
        print("=" * 60)
        print("generate_cases.py 批量生成报告")
        print("=" * 60)
        if self.input_path:
            print(f"输入文件: {self.input_path}(共 {self.total} 条)")
        print(f"输出文件: {self.output_path}")
        print()
        total_written = self.active + self.pending_review
        print(f"✅ 成功生成: {total_written} 条")
        print(f"   - 完整字段(status: active): {self.active} 条")
        print(f"   - 部分字段缺失(status: pending_review): {self.pending_review} 条")
        if self.skipped:
            print()
            print(f"❌ 跳过: {len(self.skipped)} 条")
            # 按原因聚合
            grouped: dict[str, list[int]] = {}
            for ln, reason in self.skipped:
                grouped.setdefault(reason, []).append(ln)
            for reason, lines in grouped.items():
                lines_str = ", ".join(str(n) for n in lines[:10])
                more = "" if len(lines) <= 10 else f" ...(共 {len(lines)} 行)"
                print(f"   - {reason}(行号: {lines_str}{more})")
        if self.placeholder_summary:
            print()
            print("⚠️  需研发后续补充:")
            for key, cnt in self.placeholder_summary.items():
                print(f"   - {key}: {cnt} 条")
        if self.ai_used:
            print()
            print(f"⏱  耗时 {self.duration_seconds:.1f}s,AI 调用失败回退 {self.ai_failure_fallback_count} 次")
        else:
            print()
            print(f"⏱  耗时 {self.duration_seconds:.1f}s(未启用 AI)")
        self.emit_assertion_lint()

    def emit_assertion_lint(self) -> None:
        """对产物做断言写法体检（只提示、不阻断生成）。

        为什么放在生成期：过度具体的断言（如「显示网络、显示、电池等设置项列表」）会在
        功能正常时被判否 —— 线上实测的假失败正是这么来的。生成期改一行的成本，
        远低于线上排查一次假失败。
        """
        if not self.output_path:
            return
        try:
            from autoglm_test import assertion_lint
        except Exception:  # noqa: BLE001 - lint 不可用不该影响生成结果
            return
        report = assertion_lint.lint_yaml_file(self.output_path)
        if report.checked == 0:
            return
        print()
        if report.ok:
            print(f"✅ {report.summary()}")
            return
        print("⚠️  断言写法体检(建议优化,不影响本次生成):")
        for line in assertion_lint.format_report(report, limit=10).splitlines():
            print(f"   {line}")

    def emit_json(self, path: str) -> None:
        data = asdict(self)
        data["skipped"] = [{"line_no": ln, "reason": r} for ln, r in self.skipped]
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        print(f"📄 详细报告: {path}")


# ============================================================================
# 自定义异常
# ============================================================================

class AIUnavailable(Exception):
    """AI 调用最终失败,调用方应回退到规则引擎。

    error_type: 触发失败的底层异常类型名(如 APITimeoutError/RateLimitError),用于回退诊断聚类。
    """

    def __init__(self, message: str, error_type: str = "unknown"):
        super().__init__(message)
        self.error_type = error_type


class SchemaError(Exception):
    """YAML 解析或字段校验失败。

    raw_output: 触发失败的 AI 原始返回文本(若有),用于回退诊断与 YAML 容错回放。
    """

    def __init__(self, message: str, raw_output: Optional[str] = None):
        super().__init__(message)
        self.raw_output = raw_output


# ============================================================================
# 工具函数
# ============================================================================

_LEADING_NUMBER_RE = re.compile(r"^\s*\d+\s*[.、．)\]]\s*")


def _strip_leading_number(text: str) -> str:
    return _LEADING_NUMBER_RE.sub("", text or "").strip()


def split_numbered(text: str) -> list[str]:
    """按编号/分号/换行拆分文本,返回不含空串的有序列表"""
    if not text:
        return []
    s = str(text).strip()
    if not s:
        return []
    # 按 "1." / "1、" / "1．" / "1)" 编号切分(允许序号最前可无空格)
    parts = re.split(r"(?:^|\s|;|；|\n)\s*\d+\s*[.、．)\]]\s*", s)
    parts = [p.strip() for p in parts if p and p.strip()]
    if len(parts) >= 2:
        return parts
    # 再按分号/换行
    parts = re.split(r"[;；\n]+", s)
    parts = [p.strip() for p in parts if p and p.strip()]
    if len(parts) >= 2:
        return parts
    # 单条回退:剥离可能存在的 "1." 前缀
    return [_strip_leading_number(s) or s]


def infer_module(text: str) -> str:
    """按关键词推断 module"""
    if not text:
        return ""
    for kw, mod in MODULE_KEYWORDS.items():
        if kw in text:
            return mod
    return ""


def infer_device(text: str) -> str:
    """按关键词推断 device"""
    haystack = (text or "").lower()
    for kw in REAL_DEVICE_KEYWORDS:
        if kw.lower() in haystack:
            return "real_device_only"
    return "any"


def infer_assertion_from_action(action: str) -> str:
    """根据动作关键词生成断言,未命中返回空字符串"""
    if not action:
        return ""
    for keyword, tmpl in ASSERTION_TEMPLATES:
        idx = action.find(keyword)
        if idx >= 0:
            target = action.replace(keyword, "", 1).strip(" ,,。.、")
            if not target:
                target = "操作"
            if "{target}" in tmpl:
                return tmpl.format(target=target)
            return tmpl
    return ""


def is_assertion_statement(line: str) -> bool:
    if not line:
        return False
    return any(line.startswith(w) for w in ASSERTION_LEADING_WORDS)


def priority_to_level(priority: str) -> str:
    p = (priority or "").strip().upper()
    if p in ("P0", "P1"):
        return "L1"
    if p == "P2":
        return "L2"
    return "L2"


def normalize_priority(priority: str) -> str:
    p = (priority or "").strip().upper()
    if p in ("P0", "P1", "P2"):
        return p
    return ""


def generate_placeholder_id() -> str:
    yyyymm = datetime.now().strftime("%Y%m")
    seq = random.randint(100000, 999999)
    return f"SF-{yyyymm}-{seq}-01"


_ID_TAIL_RE = re.compile(r"-\d+$")


def dedupe_id(candidate: str, used_ids: set[str]) -> str:
    if not candidate:
        candidate = generate_placeholder_id()
    if candidate not in used_ids:
        return candidate
    # 剥离末尾 -NN 得到 base
    base = _ID_TAIL_RE.sub("", candidate)
    for n in range(2, 100):
        new_id = f"{base}-{n:02d}"
        if new_id not in used_ids:
            return new_id
    # 极端回退:4 位 hex
    while True:
        suffix = f"{random.randrange(16**4):04x}"
        new_id = f"{base}-{suffix}"
        if new_id not in used_ids:
            return new_id


def strip_code_fence(text: str) -> str:
    """剥离 Markdown 代码围栏"""
    if not text:
        return ""
    t = text.strip()
    if t.startswith("```"):
        # 去掉首行 ```lang
        t = re.sub(r"^```[a-zA-Z0-9]*\n", "", t)
        if t.endswith("```"):
            t = t[: -3]
    return t.strip()


def sanitize_error(exc: Exception) -> str:
    """异常信息脱敏,避免泄漏 API Key"""
    msg = str(exc)
    msg = re.sub(r"(sk-[a-zA-Z0-9_-]{6,})", "sk-***", msg)
    msg = re.sub(r"(Bearer\s+)\S+", r"\1***", msg, flags=re.IGNORECASE)
    return msg


# ============================================================================
# CSV 加载
# ============================================================================

def _match_header(headers: list[str], aliases: list[str]) -> int:
    for i, h in enumerate(headers):
        h_clean = (h or "").strip()
        if h_clean in aliases:
            return i
    return -1


def load_std_csv(path: str) -> list[StdRow]:
    """读取标准化 CSV,返回 StdRow 列表;表头缺失必填列时抛 SchemaError"""
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"CSV 文件不存在: {path}")
    with open(p, "r", encoding="utf-8-sig", newline="") as f:
        reader = csv.reader(f)
        all_rows = list(reader)
    if not all_rows:
        raise SchemaError(f"CSV 文件为空: {path}")
    headers = [h.strip() for h in all_rows[0]]

    # 识别列索引
    col_idx: dict[str, int] = {}
    for field_name, aliases in COLUMN_ALIASES.items():
        idx = _match_header(headers, aliases)
        if idx >= 0:
            col_idx[field_name] = idx

    # 检查必填列
    missing = [f for f in REQUIRED_CSV_FIELDS if f not in col_idx]
    if missing:
        nice = []
        for m in missing:
            nice.append(f"{m}(接受别名: {'/'.join(COLUMN_ALIASES[m])})")
        raise SchemaError(
            f"CSV 表头缺少必填列: {', '.join(nice)}。当前表头: {headers}"
        )

    rows: list[StdRow] = []
    for i, raw in enumerate(all_rows[1:], start=2):  # 从第 2 行开始(表头为 1)
        if not raw or all((c is None or str(c).strip() == "") for c in raw):
            continue

        def get(field_name: str) -> str:
            idx = col_idx.get(field_name, -1)
            if idx < 0 or idx >= len(raw):
                return ""
            return str(raw[idx]).strip() if raw[idx] is not None else ""

        rows.append(StdRow(
            line_no=i,
            case_id=get("case_id"),
            name=get("name"),
            feature=get("feature"),
            module=get("module"),
            responsibility_field=get("responsibility_field"),
            setup_raw=get("setup_raw"),
            steps_raw=get("steps_raw"),
            assertion_raw=get("assertion_raw"),
            priority=get("priority"),
        ))
    return rows


# ============================================================================
# 规则引擎
# ============================================================================

def _build_tags(*items: str) -> list[str]:
    seen: list[str] = []
    for it in items:
        if not it:
            continue
        v = it.strip()
        if not v or v in seen:
            continue
        seen.append(v)
    return seen


def _build_steps_from_row(row: StdRow) -> tuple[list[dict], list[int]]:
    """拆解步骤 + 预期,返回 (steps, auto_assertion_indices)"""
    steps_text = split_numbered(row.steps_raw)
    asserts_text = split_numbered(row.assertion_raw)

    steps: list[dict] = []
    auto_filled: list[int] = []
    n = max(len(steps_text), 1)

    for i in range(n):
        action = steps_text[i] if i < len(steps_text) else row.name
        action = (action or "").strip().rstrip("。.")
        if not action:
            action = row.name or "执行操作"

        if i < len(asserts_text):
            assertion = asserts_text[i]
        elif i == n - 1 and len(asserts_text) > n:
            # 多余 assertion 并入最后一步
            assertion = "; ".join(asserts_text[n - 1:])
        else:
            assertion = infer_assertion_from_action(action)
            if not assertion:
                assertion = f"{action}执行成功"
                auto_filled.append(i)

        steps.append({"action": action, "assertion": assertion})

    return steps, auto_filled


def parse_row_to_case(row: StdRow, defaults: Defaults) -> tuple[dict, list[int]]:
    """标准化 CSV 行 → 17 字段用例(规则引擎)"""
    steps, auto_filled = _build_steps_from_row(row)

    setup_items = split_numbered(row.setup_raw)
    setup = [{"action": s} for s in setup_items] if setup_items else []

    priority = normalize_priority(row.priority) or "P2"
    level = priority_to_level(priority)
    module = row.module or defaults.module or infer_module(row.name + " " + row.steps_raw) or "待识别"
    resp = row.responsibility_field or module
    feature = row.feature or ""
    tags = _build_tags(feature, module, resp) or ["冒烟用例"]
    device = infer_device(row.name + " " + row.steps_raw)

    case: dict[str, Any] = {
        "id": row.case_id or generate_placeholder_id(),
        "name": row.name or (steps[0]["action"] if steps else "冒烟用例"),
        "module": module,
        "responsibility_field": resp,
        "dept_l3": defaults.dept_l3,
        "dept_l2": defaults.dept_l2,
        "level": level,
        "tags": tags,
        "smoke_eligible": True,
        "smoke_approved": False,
        "device": device,
        "priority": priority,
        "status": "active",  # 会在 render 阶段依据 auto_filled / placeholders 调整
        "timeout": 60,
        "setup": setup,
        "steps": steps,
        "teardown": [{"action": "@adb:home"}],
    }
    return case, auto_filled


def parse_nl_to_case(description: str, defaults: Defaults) -> tuple[dict, list[int]]:
    """自然语言描述 → 17 字段用例(规则引擎)"""
    desc = (description or "").strip()
    if not desc:
        raise ValueError("描述不能为空")

    # 多级切分:中文逗号 → 英文逗号 → 换行 → 分号
    candidates = [desc]
    for sep in ["\n", ";", "；", ",", ","]:
        nxt: list[str] = []
        for line in candidates:
            nxt.extend(part.strip() for part in line.split(sep) if part.strip())
        if len(nxt) > len(candidates):
            candidates = nxt
    sentences = [s.rstrip("。.") for s in candidates if s.strip()]
    if not sentences:
        sentences = [desc]

    steps: list[dict] = []
    auto_filled: list[int] = []

    for line in sentences:
        if is_assertion_statement(line):
            if steps:
                steps[-1]["assertion"] = line
            else:
                steps.append({"action": line, "assertion": line})
        else:
            assertion = infer_assertion_from_action(line)
            if not assertion:
                assertion = f"{line}执行成功"
                auto_filled.append(len(steps))
            steps.append({"action": line, "assertion": assertion})

    if not steps:
        steps.append({"action": desc, "assertion": "执行成功"})
        auto_filled.append(0)

    module = defaults.module or infer_module(desc) or "待识别"
    name = desc if len(desc) <= 30 else desc[:27] + "..."

    case: dict[str, Any] = {
        "id": generate_placeholder_id(),
        "name": name,
        "module": module,
        "responsibility_field": module,
        "dept_l3": defaults.dept_l3,
        "dept_l2": defaults.dept_l2,
        "level": "L2",
        "tags": _build_tags(module, "AI生成") or ["冒烟用例"],
        "smoke_eligible": True,
        "smoke_approved": False,
        "device": infer_device(desc),
        "priority": "P2",
        "status": "active",
        "timeout": 60,
        "setup": [{"action": "@adb:home"}],
        "steps": steps,
        "teardown": [{"action": "@adb:home"}],
    }
    return case, auto_filled


# ============================================================================
# Schema 校验
# ============================================================================

REQUIRED_FIELDS = (
    "id", "name", "module", "responsibility_field",
    "dept_l3", "dept_l2", "level", "tags",
    "smoke_eligible", "steps",
)

ID_PLACEHOLDER_RE = re.compile(r"^SF-\d{6}-\d{6}-\w+$")


def _is_empty(v: Any) -> bool:
    if v is None:
        return True
    if isinstance(v, str) and v.strip() == "":
        return True
    if isinstance(v, (list, dict)) and len(v) == 0:
        return True
    return False


def validate_case(case: dict, *, auto_assertion_steps: Optional[list[int]] = None) -> ValidationResult:
    result = ValidationResult(ok=True)

    for f in REQUIRED_FIELDS:
        if f not in case or _is_empty(case.get(f)):
            result.missing_required.append(f)

    steps = case.get("steps") or []
    if isinstance(steps, list):
        for i, s in enumerate(steps):
            if not isinstance(s, dict) or _is_empty(s.get("action")):
                result.missing_required.append(f"steps[{i}].action")
    else:
        result.missing_required.append("steps")

    # level / priority 一致性
    p = case.get("priority")
    lv = case.get("level")
    if p in ("P0", "P1") and lv != "L1":
        result.missing_required.append("level_mismatch")
    if p == "P2" and lv != "L2":
        result.missing_required.append("level_mismatch")

    # 占位字段
    for f in ("dept_l3", "dept_l2"):
        if case.get(f) == PLACEHOLDER:
            result.placeholder_fields.append(f)
    cid = case.get("id", "")
    if isinstance(cid, str) and ID_PLACEHOLDER_RE.match(cid):
        result.placeholder_fields.append("id_feature_tree_pending")

    if auto_assertion_steps:
        result.auto_assertion_steps = list(auto_assertion_steps)

    result.ok = len(result.missing_required) == 0
    return result


# ============================================================================
# AI 客户端
# ============================================================================

class AIClient:
    """OpenAI 兼容客户端,含指数退避重试。"""

    def __init__(self, api_key: str, base_url: str, model: str):
        if OpenAI is None:
            raise RuntimeError("openai 包未安装,无法启用 AI 客户端")
        self.model = model
        self.base_url = base_url
        self.api_key = api_key
        self._client = OpenAI(api_key=api_key, base_url=base_url)

    def complete_yaml(
        self,
        system_prompt: str,
        user_prompt: str,
        *,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
    ) -> str:
        last_error: Optional[Exception] = None
        for attempt in range(AI_MAX_RETRIES):
            try:
                resp = self._client.chat.completions.create(
                    model=self.model,
                    messages=[
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": user_prompt},
                    ],
                    temperature=AI_TEMPERATURE,
                    timeout=timeout,
                )
                text = resp.choices[0].message.content or ""
                return strip_code_fence(text)
            except (APITimeoutError, RateLimitError, APIError) as e:  # type: ignore
                last_error = e
                if attempt == AI_MAX_RETRIES - 1:
                    break
                time.sleep(2 ** attempt)
            except Exception as e:  # pragma: no cover
                # 非预期异常不再重试,避免无限循环
                last_error = e
                break
        raise AIUnavailable(
            sanitize_error(last_error) if last_error else "unknown",
            error_type=type(last_error).__name__ if last_error else "unknown",
        )


# ============================================================================
# 渲染入口
# ============================================================================

def _normalize_tags(case: dict) -> None:
    """把 tags 归一化为非空列表(就地修改 case)。

    覆盖 AI 的多种 tags 异常:
    - 字符串型(如 "景深布局,拖拽" / "a;b" / "a、b"):按分隔符拆成列表;
    - 空列表 []、空串、None、纯分隔符:删除该键,交由后续 setdefault 兜底为 ["冒烟用例"];
    避免 `tags: []` 这种"键存在但为空"绕过 setdefault、最终被 validate 判空而跳过用例。
    非空列表保持不变。
    """
    tags = case.get("tags")
    if isinstance(tags, str):
        parts = re.split(r"[,，;；、]+", tags)
        cleaned = [p.strip() for p in parts if p.strip()]
        if cleaned:
            case["tags"] = cleaned
        else:
            case.pop("tags", None)
    elif isinstance(tags, list):
        cleaned = [str(x).strip() for x in tags if str(x).strip()]
        if cleaned:
            case["tags"] = cleaned
        else:
            case.pop("tags", None)  # 空列表 → 删键,交给 setdefault 兜底
    elif tags is None or tags == "":
        case.pop("tags", None)


def _apply_defaults_to_case(case: dict, defaults: Defaults) -> dict:
    if not case.get("dept_l3") or case.get("dept_l3") == "":
        case["dept_l3"] = defaults.dept_l3
    if not case.get("dept_l2") or case.get("dept_l2") == "":
        case["dept_l2"] = defaults.dept_l2
    if defaults.module and (not case.get("module") or case.get("module") in ("", "待识别")):
        case["module"] = defaults.module
    # responsibility_field(责任田/子模块)兜底:AI 或源表常给空值,
    # 优先用 --responsibility-field 注入值,否则回退到 module,避免 REQUIRED_FIELDS 校验失败被跳过
    if not case.get("responsibility_field") or case.get("responsibility_field") in ("", "待识别", "待填写"):
        case["responsibility_field"] = defaults.responsibility_field or case.get("module") or "待识别"
    # level 一致性修复
    p = case.get("priority")
    if p in ("P0", "P1"):
        case["level"] = "L1"
    elif p == "P2":
        case["level"] = "L2"
    # tags 归一化:AI 偶尔把 tags 写成逗号/顿号/分号分隔的字符串(如 "景深布局,拖拽")而非 YAML 列表,
    # 会导致 validate_case 判 tags 非法被跳过。此处统一拆成列表,救回这类用例。
    _normalize_tags(case)
    case.setdefault("tags", ["冒烟用例"])
    case.setdefault("smoke_eligible", True)
    case.setdefault("smoke_approved", False)
    case.setdefault("device", "any")
    # 项目规则 §6:teardown 默认 @adb:home 清场回桌面,保证用例自包含。
    # setup 起点归位**不写进 YAML**:由框架层负责(loader 加载时 setup 为空则自动补
    # @adb:home,runner 每条用例前另有"回桌面+清弹窗"兜底)。这样用例文件保持干净、
    # 只描述业务前提,归位是执行器的职责而非用例内容。
    if not case.get("teardown"):
        case["teardown"] = [{"action": "@adb:home"}]
    case.setdefault("status", "active")
    # timeout 程序化兜底:不完全依赖 AI 自觉。按执行端 autoglm-phone 实测速度强制重算,
    # 避免"功能正常却被超时掐断"的假失败(@adb 直通步约 3s,单个 AI 操作步约 30s 含多子步推理)。
    _enforce_timeouts(case)
    return case


# 执行端速度经验值(秒):用于程序化兜底计算 timeout
_ADB_STEP_TIMEOUT = 15      # 纯 @adb: 直通步骤(实测约 3s,留足余量)
_AI_STEP_TIMEOUT = 90       # 单个 AI 视觉操作步骤(可能 2~5 个 agent 子步 × 5~9s)
_AI_STEP_BUDGET = 35        # 估算 case.timeout 时单个 AI 步的预算
_ADB_STEP_BUDGET = 5        # 估算 case.timeout 时单个 @adb 步的预算
_CASE_TIMEOUT_FLOOR = 120   # case.timeout 下限


def _is_adb_action(action: Any) -> bool:
    return isinstance(action, str) and action.strip().startswith("@adb:")


def _enforce_timeouts(case: dict) -> None:
    """按步骤类型强制重算 step.timeout 与 case.timeout(执行端速度兜底)。

    - @adb: 直通步骤 → step.timeout = 15
    - AI 操作步骤     → step.timeout = 90
    - case.timeout    = 各步预算之和 × 1.2,且不小于 120
    AI 已给出的更大 timeout 予以保留(取较大值),不缩小研发显式调大的值。
    """
    steps = case.get("steps")
    if not isinstance(steps, list):
        return
    budget = 0
    for step in steps:
        if not isinstance(step, dict):
            continue
        is_adb = _is_adb_action(step.get("action"))
        floor = _ADB_STEP_TIMEOUT if is_adb else _AI_STEP_TIMEOUT
        existing = step.get("timeout")
        step["timeout"] = max(int(existing), floor) if isinstance(existing, int) else floor
        budget += _ADB_STEP_BUDGET if is_adb else _AI_STEP_BUDGET
    computed = max(_CASE_TIMEOUT_FLOOR, int(budget * 1.2))
    existing_case = case.get("timeout")
    case["timeout"] = max(int(existing_case), computed) if isinstance(existing_case, int) else computed


def _repair_inline_quotes(text: str) -> str:
    """修复 AI 生成 YAML 的常见引号语法错误。

    典型坏例(值以半角引号开头但未整体包裹,解析器当成带引号标量后报错):
        assertion: "默认"颜色选项外圈显示高亮选中态
    修复为(单引号整体包裹,内部半角双引号原样保留):
        assertion: '"默认"颜色选项外圈显示高亮选中态'

    仅处理 "key: value" 形式的标量值行;已是合法整体引号包裹(成对且无尾随内容)
    或块标量(|、>)的行不动,避免误伤。
    """
    lines = text.split("\n")
    fixed: list[str] = []
    # 匹配: 前导空白 + 可选"- " + key + ": " + value
    pat = re.compile(r"^(\s*(?:-\s+)?[A-Za-z_][\w]*:\s+)(.*\S)\s*$")
    for line in lines:
        m = pat.match(line)
        if not m:
            fixed.append(line)
            continue
        prefix, value = m.group(1), m.group(2)
        # 块标量/注释/空值跳过
        if value[:1] in ("|", ">", "#", "&", "*"):
            fixed.append(line)
            continue
        has_dq = '"' in value
        has_sq = "'" in value
        if not has_dq:
            fixed.append(line)
            continue
        # 已是合法的整体双引号包裹(首尾成对,中间无未转义双引号)→ 不动
        if (
            value.startswith('"')
            and value.endswith('"')
            and len(value) >= 2
            and value[1:-1].count('"') == 0
        ):
            fixed.append(line)
            continue
        # 含半角双引号但未整体包裹 → 用单引号整体包裹;若值本身也含单引号则按 YAML 规则转义('')
        repaired_value = "'" + value.replace("'", "''") + "'" if has_sq else "'" + value + "'"
        fixed.append(prefix + repaired_value)
    return "\n".join(fixed)


def _parse_yaml_to_cases(text: str) -> list[dict]:
    if not text or not text.strip():
        raise SchemaError("AI 返回空内容", raw_output=text)
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError:
        # AI 生成 YAML 常见引号语法错误,尝试修复后重解析一次
        try:
            data = yaml.safe_load(_repair_inline_quotes(text))
        except yaml.YAMLError as e2:
            raise SchemaError(f"YAML 解析失败: {e2}", raw_output=text)
    if isinstance(data, dict) and "cases" in data:
        data = data["cases"]
    if not isinstance(data, list):
        raise SchemaError("AI 返回格式非 YAML 列表", raw_output=text)
    out: list[dict] = []
    for item in data:
        if isinstance(item, dict):
            out.append(item)
    if not out:
        raise SchemaError("AI 返回的 YAML 列表为空", raw_output=text)
    return out


def _build_user_prompt_from_row(row: StdRow, defaults: Defaults) -> str:
    return (
        f"请把以下标准化冒烟用例字段转换为 YAML 列表(仅 1 条):\n"
        f"- 用例 ID: {row.case_id or '(未提供,请生成占位)'}\n"
        f"- 用例名称: {row.name}\n"
        f"- 系统特性: {row.feature}\n"
        f"- 模块: {row.module or defaults.module or '请推断'}\n"
        f"- 子模块/责任田: {row.responsibility_field or defaults.responsibility_field or row.module or defaults.module or '请推断'}\n"
        f"- 前提条件: {row.setup_raw}\n"
        f"- 操作步骤: {row.steps_raw}\n"
        f"- 预期结果: {row.assertion_raw}\n"
        f"- 优先级: {row.priority}\n"
        f"- dept_l3: {defaults.dept_l3}\n"
        f"- dept_l2: {defaults.dept_l2}\n"
    )


def _build_user_prompt_from_nl(description: str, defaults: Defaults) -> str:
    return (
        f"请把以下研发自测描述转换为 YAML 列表(1 条冒烟用例):\n"
        f"描述: {description}\n"
        f"- dept_l3: {defaults.dept_l3}\n"
        f"- dept_l2: {defaults.dept_l2}\n"
        f"- 默认模块: {defaults.module or '请按关键词推断'}\n"
    )


def _check_required_fields_for_row(row: StdRow) -> list[str]:
    missing: list[str] = []
    if _is_empty(row.name):
        missing.append("用例名称")
    if _is_empty(row.module):
        missing.append("模块")
    if _is_empty(row.steps_raw):
        missing.append("操作步骤")
    if _is_empty(row.priority):
        missing.append("优先级")
    else:
        if normalize_priority(row.priority) == "":
            missing.append(f"优先级(非法值: {row.priority})")
    return missing


def _log_fallback(
    *,
    output_path: Optional[str],
    source_label: str,
    user_prompt: str,
    error_type: str,
    error_message: str,
    raw_output: Optional[str],
) -> None:
    """回退发生时把诊断信息落盘到 <output>.fallback.log(追加)。

    记录:时间、来源(行号/描述)、异常类型与消息、用例输入提示词、AI 原始输出。
    用于持续收集真实失败 pattern,针对性扩展 YAML 容错或调整提示词。output_path 为空时跳过。
    """
    if not output_path:
        return
    try:
        log_p = Path(output_path).with_suffix(Path(output_path).suffix + FALLBACK_LOG_SUFFIX)
        log_p.parent.mkdir(parents=True, exist_ok=True)
        sep = "=" * 70
        with open(log_p, "a", encoding="utf-8") as f:
            f.write(f"{sep}\n")
            f.write(f"时间: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n")
            f.write(f"来源: {source_label}\n")
            f.write(f"异常类型: {error_type}\n")
            f.write(f"异常消息: {error_message}\n")
            f.write(f"--- 用例输入(user prompt) ---\n{user_prompt}\n")
            f.write(f"--- AI 原始输出 ---\n{raw_output if raw_output else '(无,API 调用失败)'}\n")
    except Exception:
        # 落盘失败不应影响主流程
        pass


def _ai_render_case_with_retry(
    *,
    ai_client: AIClient,
    user_prompt: str,
    source_label: str,
    output_path: Optional[str],
) -> Optional[dict]:
    """调用 AI 渲染单条用例,失败时先重试(利用采样随机性),仍失败则落盘诊断并返回 None。

    返回 None 表示 AI 路径彻底失败,调用方应回退规则引擎。
    重试覆盖 SchemaError(解析/校验失败) 与 AIUnavailable(API 失败) 两类。
    """
    attempts = 1 + max(0, AI_FALLBACK_RETRIES)
    last_error_type = "unknown"
    last_error_msg = ""
    last_raw: Optional[str] = None
    for i in range(attempts):
        try:
            text = ai_client.complete_yaml(SYSTEM_PROMPT, user_prompt)
            cases = _parse_yaml_to_cases(text)
            return cases[0]
        except SchemaError as e:
            last_error_type = "SchemaError"
            last_error_msg = str(e)
            last_raw = e.raw_output
        except AIUnavailable as e:
            last_error_type = f"AIUnavailable/{e.error_type}"
            last_error_msg = str(e)
            last_raw = None
        # 还有剩余重试次数则继续(不 sleep,采样本身已有随机性)
    # 所有尝试失败,落盘诊断
    _log_fallback(
        output_path=output_path,
        source_label=f"{source_label} (AI 尝试 {attempts} 次均失败)",
        user_prompt=user_prompt,
        error_type=last_error_type,
        error_message=last_error_msg,
        raw_output=last_raw,
    )
    return None


def render_row(
    row: StdRow,
    defaults: Defaults,
    ai_client: Optional[AIClient],
    output_path: Optional[str] = None,
) -> RenderResult:
    missing = _check_required_fields_for_row(row)
    if missing:
        return RenderResult(
            case=None, source_line=row.line_no,
            status="skipped", reason="缺少必填字段: " + ", ".join(missing),
        )

    case: Optional[dict] = None
    used_ai = False
    auto_filled: list[int] = []

    if ai_client is not None:
        case = _ai_render_case_with_retry(
            ai_client=ai_client,
            user_prompt=_build_user_prompt_from_row(row, defaults),
            source_label=f"CSV 行 {row.line_no}: {row.name}",
            output_path=output_path,
        )
        used_ai = case is not None

    if case is None:
        case, auto_filled = parse_row_to_case(row, defaults)

    case = _apply_defaults_to_case(case, defaults)
    validation = validate_case(case, auto_assertion_steps=auto_filled)

    if not validation.ok:
        return RenderResult(
            case=None, source_line=row.line_no,
            status="skipped",
            reason="Schema 校验失败: " + ", ".join(validation.missing_required),
            used_ai=used_ai,
        )

    # status 决策
    needs_review = (
        len(validation.auto_assertion_steps) > 0
        or len(set(validation.placeholder_fields) & {"dept_l3", "dept_l2"}) > 0
    )
    case["status"] = "pending_review" if needs_review else "active"

    return RenderResult(
        case=case, source_line=row.line_no,
        status=case["status"], used_ai=used_ai,
    )


def render_nl(
    description: str,
    defaults: Defaults,
    ai_client: Optional[AIClient],
    output_path: Optional[str] = None,
) -> RenderResult:
    desc = (description or "").strip()
    if not desc:
        return RenderResult(case=None, status="skipped", reason="描述不能为空")

    case: Optional[dict] = None
    used_ai = False
    auto_filled: list[int] = []

    if ai_client is not None:
        case = _ai_render_case_with_retry(
            ai_client=ai_client,
            user_prompt=_build_user_prompt_from_nl(desc, defaults),
            source_label=f"自然语言: {desc[:40]}",
            output_path=output_path,
        )
        used_ai = case is not None

    if case is None:
        case, auto_filled = parse_nl_to_case(desc, defaults)

    case = _apply_defaults_to_case(case, defaults)
    validation = validate_case(case, auto_assertion_steps=auto_filled)

    if not validation.ok:
        return RenderResult(
            case=None, status="skipped",
            reason="Schema 校验失败: " + ", ".join(validation.missing_required),
            used_ai=used_ai,
        )

    needs_review = (
        len(validation.auto_assertion_steps) > 0
        or len(set(validation.placeholder_fields) & {"dept_l3", "dept_l2"}) > 0
    )
    case["status"] = "pending_review" if needs_review else "active"

    return RenderResult(case=case, status=case["status"], used_ai=used_ai)


# ============================================================================
# YAML 写入
# ============================================================================

def _strip_private_fields(case: dict) -> dict:
    return {k: v for k, v in case.items() if not k.startswith("_")}


class _AdbQuotingDumper(yaml.SafeDumper):
    """自定义 Dumper:对 @adb: 直通指令用双引号输出。

    项目规则 §6 要求 YAML 中 @adb: 指令带引号(如 action: "@adb:home")。
    SafeDumper 默认对含 @ 等保留字符的字符串用单引号,此处统一改为双引号,
    与详细设计示例和既有手写用例保持一致;其它字符串保持 PyYAML 默认风格。
    """


def _adb_str_representer(dumper: yaml.SafeDumper, data: str):
    if data.startswith("@adb:"):
        return dumper.represent_scalar("tag:yaml.org,2002:str", data, style='"')
    return dumper.represent_scalar("tag:yaml.org,2002:str", data)


_AdbQuotingDumper.add_representer(str, _adb_str_representer)


def write_to_suite(
    cases: list[dict],
    output_path: str,
    *,
    suite_name: str,
    suite_description: str,
    mode: Literal["append", "replace"] = "append",
) -> int:
    out_p = Path(output_path)
    out_p.parent.mkdir(parents=True, exist_ok=True)

    suite: Optional[dict] = None
    if mode == "append" and out_p.exists():
        try:
            with open(out_p, "r", encoding="utf-8") as f:
                existing = yaml.safe_load(f)
            if isinstance(existing, dict) and "suite" in existing and "cases" in existing:
                suite = existing
        except Exception:
            suite = None

    if suite is None:
        suite = {
            "suite": {
                "name": suite_name,
                "description": suite_description,
                "setup": [{"action": "@adb:home"}],
                "teardown": [{"action": "@adb:home"}],
            },
            "cases": [],
        }

    clean_cases = [_strip_private_fields(c) for c in cases]

    existing_cases = suite.get("cases") or []
    used_ids: set[str] = set()
    for c in existing_cases:
        if isinstance(c, dict) and c.get("id"):
            used_ids.add(c["id"])

    for c in clean_cases:
        c["id"] = dedupe_id(c.get("id", ""), used_ids)
        used_ids.add(c["id"])
        existing_cases.append(c)
    suite["cases"] = existing_cases

    # 原子写
    tmp_p = out_p.with_suffix(out_p.suffix + ".tmp")
    with open(tmp_p, "w", encoding="utf-8") as f:
        f.write(f"# 自动生成于 {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n")
        f.write(f"# 工具: generate_cases.py\n\n")
        yaml.dump(suite, f, Dumper=_AdbQuotingDumper, allow_unicode=True, default_flow_style=False, sort_keys=False)
    os.replace(tmp_p, out_p)

    return len(clean_cases)


def _count_placeholders(cases: list[dict]) -> dict[str, int]:
    summary: dict[str, int] = {}
    for c in cases:
        if c.get("dept_l3") == PLACEHOLDER:
            summary["dept_l3"] = summary.get("dept_l3", 0) + 1
        if c.get("dept_l2") == PLACEHOLDER:
            summary["dept_l2"] = summary.get("dept_l2", 0) + 1
        cid = c.get("id", "")
        if isinstance(cid, str) and ID_PLACEHOLDER_RE.match(cid):
            summary["id_feature_tree_pending"] = summary.get("id_feature_tree_pending", 0) + 1
    return summary


# ============================================================================
# CLI
# ============================================================================

def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="generate_cases.py",
        description="冒烟用例生成器:自然语言 / 标准化 CSV → smoke/cases.yaml",
    )
    p.add_argument("description", nargs="?", default=None, help="单条自然语言描述")
    p.add_argument("--interactive", action="store_true", help="交互模式,持续输入持续生成")
    p.add_argument("--file", dest="file", default=None, help="标准化 CSV 文件路径")
    p.add_argument("--output", default=DEFAULT_OUTPUT, help=f"输出 YAML 路径,默认 {DEFAULT_OUTPUT}")
    p.add_argument("--model", default=DEFAULT_MODEL, help=f"模型名,默认 {DEFAULT_MODEL}")
    p.add_argument("--base-url", dest="base_url", default=None, help="OpenAI 兼容 API base_url")
    p.add_argument("--dept-l3", dest="dept_l3", default=None, help="批量填充三级部门")
    p.add_argument("--dept-l2", dest="dept_l2", default=None, help="批量填充二级部门")
    p.add_argument("--module", default=None, help="默认模块名")
    p.add_argument("--responsibility-field", dest="responsibility_field", default=None,
                   help="默认责任田(子模块);源表无子模块列时回填,避免 responsibility_field 为空导致校验跳过")
    p.add_argument("--no-ai", dest="no_ai", action="store_true", help="强制走规则引擎,不调用 AI")
    p.add_argument("--format", choices=("yaml", "gherkin"), default="yaml",
                   help="输出格式,默认 yaml")
    p.add_argument("--report", default=None, help="JSON 报告输出路径,默认 <output>.report.json")
    p.add_argument("--stop-on-error", dest="stop_on_error", action="store_true",
                   help="任何一行失败即退出")
    p.add_argument("--replace", action="store_true", help="替换而非追加到已有 YAML")
    return p


def _load_env() -> None:
    if load_dotenv is None:
        return
    # 1) 命令运行目录的 .env
    try:
        load_dotenv()
    except Exception:
        pass
    # 2) 脚本同级的 .env
    script_env = Path(__file__).resolve().parent / ".env"
    if script_env.exists():
        try:
            load_dotenv(dotenv_path=script_env, override=False)
        except Exception:
            pass


def _build_ai_client(args: argparse.Namespace) -> Optional[AIClient]:
    if args.no_ai:
        return None
    api_key = os.environ.get("AUTOGLM_API_KEY", "").strip()
    if not api_key:
        return None
    if OpenAI is None:
        print("⚠️  openai 包未安装,自动回退到规则引擎")
        return None
    base_url = args.base_url or os.environ.get("AUTOGLM_BASE_URL") or DEFAULT_BASE_URL
    try:
        return AIClient(api_key=api_key, base_url=base_url, model=args.model)
    except Exception as e:
        print(f"⚠️  AI 客户端初始化失败: {sanitize_error(e)},回退到规则引擎")
        return None


def _gherkin_from_case(case: dict) -> str:
    lines = [f"Feature: {case.get('module', '通用')}功能冒烟",
             "  As a 研发工程师",
             f"  I want to 验证{case.get('module','通用')}模块核心功能",
             "  So that 确保版本构建后核心场景可用",
             "",
             f"  Scenario: {case.get('name','冒烟场景')}"]
    for s in case.get("setup", []) or []:
        lines.append(f"    Given {s.get('action','')}")
    first = True
    for s in case.get("steps", []) or []:
        keyword = "Given" if first else "When"
        lines.append(f"    {keyword} {s.get('action','')}")
        if s.get("assertion"):
            lines.append(f"    Then {s['assertion']}")
        first = False
    return "\n".join(lines) + "\n"


def _write_gherkin(cases: list[dict], output_path: str) -> None:
    path = Path(output_path)
    if path.suffix.lower() != ".feature":
        path = path.with_suffix(".feature")
    path.parent.mkdir(parents=True, exist_ok=True)
    content = "\n\n".join(_gherkin_from_case(c) for c in cases)
    with open(path, "w", encoding="utf-8") as f:
        f.write(content)
    print(f"📝 Gherkin 输出: {path}")


def _infer_suite_meta(cases: list[dict], defaults: Defaults, source_path: str = "") -> tuple[str, str]:
    if defaults.suite_name:
        name = defaults.suite_name
    else:
        modules = sorted({c.get("module", "") for c in cases if c.get("module")})
        mod_part = "/".join(modules[:3]) if modules else "通用"
        name = f"{mod_part} 冒烟用例"
    if defaults.suite_description:
        desc = defaults.suite_description
    elif source_path:
        desc = f"从 {source_path} 自动生成,共 {len(cases)} 条"
    else:
        desc = f"研发自测冒烟,共 {len(cases)} 条"
    return name, desc


def run_batch(args: argparse.Namespace, defaults: Defaults, ai_client: Optional[AIClient]) -> int:
    try:
        rows = load_std_csv(args.file)
    except FileNotFoundError as e:
        print(f"❌ {e}", file=sys.stderr)
        return 2
    except SchemaError as e:
        print(f"❌ {e}", file=sys.stderr)
        return 2

    report = BatchReport(input_path=args.file, output_path=args.output, total=len(rows))
    report.ai_used = ai_client is not None
    cases: list[dict] = []
    used_ids: set[str] = set()
    ai_failures = 0
    t0 = time.monotonic()

    for idx, row in enumerate(rows, start=1):
        case_t0 = time.monotonic()
        print(f"[{idx}/{len(rows)}] 渲染中: {row.name[:30]} ...", file=sys.stderr, flush=True)
        result = render_row(row, defaults, ai_client, output_path=args.output)
        elapsed = time.monotonic() - case_t0
        if result.status == "skipped":
            report.skipped.append((row.line_no, result.reason))
            print(f"[{idx}/{len(rows)}] ⏭️  跳过({elapsed:.0f}s): {result.reason}", file=sys.stderr, flush=True)
            if args.stop_on_error:
                break
            continue
        case = result.case
        assert case is not None
        case["id"] = dedupe_id(case.get("id", ""), used_ids)
        used_ids.add(case["id"])
        cases.append(case)

        if result.status == "active":
            report.active += 1
        else:
            report.pending_review += 1
        if ai_client is not None and not result.used_ai:
            ai_failures += 1
        ai_flag = "AI" if result.used_ai else "规则回退"
        print(f"[{idx}/{len(rows)}] ✅ {result.status}({ai_flag},{elapsed:.0f}s) id={case['id']}",
              file=sys.stderr, flush=True)

    mode: Literal["append", "replace"] = "replace" if args.replace else "append"
    suite_name, suite_desc = _infer_suite_meta(cases, defaults, source_path=args.file)

    if cases:
        if args.format == "gherkin":
            _write_gherkin(cases, args.output)
        else:
            write_to_suite(cases, args.output, suite_name=suite_name,
                           suite_description=suite_desc, mode=mode)

    report.placeholder_summary = _count_placeholders(cases)
    report.ai_failure_fallback_count = ai_failures
    report.duration_seconds = time.monotonic() - t0
    report.emit_stdout()

    report_path = args.report or (args.output + ".report.json")
    try:
        report.emit_json(report_path)
    except Exception as e:
        print(f"⚠️  报告写入失败: {sanitize_error(e)}", file=sys.stderr)

    if report.skipped and args.stop_on_error:
        return 1
    return 0


def run_single(args: argparse.Namespace, defaults: Defaults, ai_client: Optional[AIClient]) -> int:
    result = render_nl(args.description, defaults, ai_client, output_path=args.output)
    if result.status == "skipped":
        print(f"❌ 跳过: {result.reason}", file=sys.stderr)
        return 1
    assert result.case is not None
    case = result.case

    used_ids: set[str] = set()
    # 读入已有 ID 避免冲突
    out_p = Path(args.output)
    if out_p.exists() and args.format != "gherkin" and not args.replace:
        try:
            with open(out_p, "r", encoding="utf-8") as f:
                existing = yaml.safe_load(f) or {}
            for c in existing.get("cases", []) or []:
                if isinstance(c, dict) and c.get("id"):
                    used_ids.add(c["id"])
        except Exception:
            pass
    case["id"] = dedupe_id(case.get("id", ""), used_ids)

    suite_name, suite_desc = _infer_suite_meta([case], defaults)
    if args.format == "gherkin":
        _write_gherkin([case], args.output)
    else:
        mode: Literal["append", "replace"] = "replace" if args.replace else "append"
        write_to_suite([case], args.output,
                       suite_name=suite_name, suite_description=suite_desc, mode=mode)

    # 简单统计输出
    status = case["status"]
    print(f"✅ 已生成 1 条用例(status={status}) → {args.output}")
    print(f"   ID: {case['id']}  Module: {case['module']}  Priority: {case['priority']}/{case['level']}")
    if result.used_ai:
        print("   (AI 生成)")
    else:
        print("   (规则引擎生成)")
    return 0


def run_interactive(args: argparse.Namespace, defaults: Defaults, ai_client: Optional[AIClient]) -> int:
    print("=" * 60)
    print("冒烟用例生成工具(交互模式)")
    if ai_client is None:
        print("当前模式: 本地规则引擎(未启用 AI)")
    else:
        print(f"当前模式: AI({args.model}) + 规则引擎回退")
    print("=" * 60)
    print("输入研发自测描述,回车生成;quit 或 q 退出\n")

    count = 0
    try:
        while True:
            try:
                desc = input("> ").strip()
            except EOFError:
                break
            if desc.lower() in ("quit", "q", "exit"):
                break
            if not desc:
                continue
            # 构造一个临时 args 副本,保证 output 等保持一致
            sub_args = argparse.Namespace(**vars(args))
            sub_args.description = desc
            rc = run_single(sub_args, defaults, ai_client)
            if rc == 0:
                count += 1
    except KeyboardInterrupt:
        print()
    print(f"\n本次会话共生成 {count} 条用例,再见")
    return 0


def _ensure_utf8_output() -> None:
    """Windows GBK 控制台下,确保 stdout/stderr 以 UTF-8 输出,避免 emoji/中文 print 报 UnicodeEncodeError。"""
    try:
        if sys.platform == "win32":
            import ctypes
            ctypes.windll.kernel32.SetConsoleOutputCP(65001)
    except Exception:
        pass
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def main(argv: Optional[list[str]] = None) -> int:
    _ensure_utf8_output()
    parser = _build_parser()
    args = parser.parse_args(argv)

    _load_env()

    defaults = Defaults(
        dept_l3=args.dept_l3 or PLACEHOLDER,
        dept_l2=args.dept_l2 or PLACEHOLDER,
        module=args.module,
        responsibility_field=args.responsibility_field,
    )

    ai_client = _build_ai_client(args)

    # 互斥分发(与现有行为一致:无参数 → 交互模式)
    try:
        if args.file:
            return run_batch(args, defaults, ai_client)
        if args.description:
            return run_single(args, defaults, ai_client)
        # description 为空且未显式 --interactive,默认进交互
        return run_interactive(args, defaults, ai_client)
    except KeyboardInterrupt:
        print("\n已中断", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
