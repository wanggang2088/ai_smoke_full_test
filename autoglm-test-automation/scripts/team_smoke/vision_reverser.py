r"""多模态 AI 双图视觉反推器（device-record-vision-ai-cases）。

把一次真机录制产物（Run_Dir：operation_sequences.json + fingerprints.json +
screenshots/）逐操作喂给多模态 AI（默认 ``glm-4.5v``），基于「前一帧 + 当前帧
（标注点击位置）」双图反推出语义化的操作描述（开关 / 滑块 / 按钮名），产出
``AIStepResult`` 列表供上层 ``record_to_yaml.py`` 拼装合规 cases.yaml。

本模块复用 ``generate_cases.AIClient`` 的 OpenAI 兼容客户端风格（智谱 BigModel
base_url），**不调用 uiautomator dump**，与 CLI（record_to_yaml.py）解耦便于单测。

> 设计依据：.kiro/specs/device-record-vision-ai-cases/design.md
> 本文件（任务 2.1）只提供：数据模型 AIStepResult、异常 AIVisionError、
> 三个 Prompt 常量（移植自 PoC 验证版 _poc_screencap_to_yaml.py）与
> VisionAIReverser 类骨架；方法体在任务 2.2 / 2.3 实现。
"""
from __future__ import annotations

import base64
import json
import math
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

import random

from PIL import Image, ImageDraw, ImageFont

# OpenAI 兼容异常分类（复用 generate_cases.py 的导入风格）。openai 未安装时降级为
# 占位异常类，保证模块在无 openai 环境下仍可 import（便于离线单测 mark_image）。
try:  # pragma: no cover - 取决于运行环境是否装了 openai
    from openai import APIError, APITimeoutError, RateLimitError  # type: ignore
except Exception:  # pragma: no cover
    class APIError(Exception):  # type: ignore
        pass

    class APITimeoutError(Exception):  # type: ignore
        pass

    class RateLimitError(Exception):  # type: ignore
        pass


# ============================================================================
# 默认配置（复用 PoC 验证值；智谱 BigModel OpenAI 兼容协议）
# ============================================================================

DEFAULT_BASE_URL = "https://open.bigmodel.cn/api/paas/v4"
# 反推默认模型：glm-4.6v-flash（已在本账号 智谱开放平台验证可用、反推 label_source=ai）。
# 注意：模型代号必须是该账号「模型广场」开通的，否则报 1211「模型不存在」→每步反推降级
# 为坐标级兜底。可选：glm-4.5v / glm-4v-plus / glm-4v-flash(免费) 等。
DEFAULT_MODEL = "glm-4.6v-flash"

# 单次 AI 调用超时（秒），与 PoC 一致。
DEFAULT_AI_TIMEOUT = 90
# 视觉模型温度（PoC 验证值）。
DEFAULT_TEMPERATURE = 0.3
# AI 失败兜底时的占位断言文案（待研发确认）。
FALLBACK_ASSERTION = "操作后界面应出现预期变化（待研发确认）"


# ============================================================================
# 429 限流重试退避配置（账号级 429/智谱1305 限流时，单步反推不应被一次打掉而降级为
# 坐标兜底）。反推是离线一次性流程，可承受较长退避以骑过限流窗口。均可经环境变量覆盖。
# ============================================================================


def _env_int(name: str, default: int) -> int:
    """读环境变量为正整数；非法/缺失回退默认，不抛异常。"""
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        val = int(raw)
    except (TypeError, ValueError):
        return default
    return val if val >= 1 else default


def _env_float(name: str, default: float) -> float:
    """读环境变量为非负浮点；非法/缺失回退默认，不抛异常。"""
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return default
    return val if val >= 0 else default


# 默认重试次数（构造参数缺省值）。429 偏多的账号可调高（如 6）。
DEFAULT_MAX_RETRIES = _env_int("AUTOGLM_REVERSE_MAX_RETRIES", 4)
# rate_limit 专用退避：base * 2**attempt，封顶 cap，再叠 ±15% 抖动（5/10/20/30…）。
RATE_LIMIT_BACKOFF_BASE = _env_float("AUTOGLM_REVERSE_RL_BACKOFF", 5.0)
RATE_LIMIT_BACKOFF_CAP = _env_float("AUTOGLM_REVERSE_RL_BACKOFF_CAP", 30.0)
# 其它可重试错误（timeout/api_error）退避基数：base**attempt（1/2/4…）。
GENERIC_BACKOFF_BASE = 2.0


# ============================================================================
# 异常
# ============================================================================


class AIVisionError(Exception):
    """多模态 AI 视觉反推调用失败（网络异常 / 限流 / 超时 / 返回内容不可用）。

    ``call_ai_vision`` 在重试耗尽后抛出本异常；``reverse_op`` 捕获后降级为
    Coord_Fallback_Step（label_source="none"），保证整次反推不中断（R3.1）。

    :ivar reason: 失败原因归类，∈ ``{"timeout", "json_parse_error", "api_error",
        "rate_limit"}``，供 ``reverse_op`` 写入 ``AIStepResult.failed_reason``（R3.2）。
    """

    def __init__(self, message: str, reason: Optional[str] = None):
        super().__init__(message)
        self.reason = reason


# ============================================================================
# 数据模型
# ============================================================================


@dataclass
class AIStepResult:
    """单 op 的 AI 反推结果。

    字段语义（对齐 design.md「Data Models」）：

    - ``label``：AI 识别出的元素 label（中文/英文按真实显示），失败为 ""。
    - ``action``：step.action 文案——AI 语义化描述、``@adb:`` 直通指令，或失败时的
      坐标级降级描述（如 ``点击屏幕坐标(360, 720)``）。
    - ``assertion``：自然语言断言；失败时为占位文案。
    - ``label_source``：``"ai"``（AI 成功）或 ``"none"``（降级兜底）。
    - ``ai_raw``：AI 原始返回 JSON；失败为 ``None``。
    - ``failed_reason``：失败原因分类，成功为 ``None``，失败 ∈
      ``{"timeout", "json_parse_error", "api_error", "rate_limit"}``。
    - ``duration_ms``：本次 AI 调用耗时（毫秒）。
    """

    label: str
    action: str
    assertion: str
    label_source: str          # "ai" | "none"
    ai_raw: Optional[dict]
    failed_reason: Optional[str]  # None | "timeout" | "json_parse_error" | "api_error" | "rate_limit"
    duration_ms: float


# ============================================================================
# Prompt 常量（移植自 PoC 验证版 _poc_screencap_to_yaml.py）
# ----------------------------------------------------------------------------
# 已包含三个关键调优修复：
#   1. 「无文字视觉控件」描述分支（颜色块 / 形状选项 / 缩略图 / 图标）。
#   2. 「立即跳页按钮」prev + curr 双图对比反推（Apply / 确定 / OK / 返回）。
#   3. op_1 用录制开始前的 initial 截图作 prev_frame（在 reverse 编排里选取）。
# 占位符通过 str.format(...) 填充：tap/longpress 用 {x} {y}；
# swipe 用 {x1} {y1} {x2} {y2} {direction}。
# ============================================================================

PROMPT_TAP = """这是 Android 手机录屏的截图，用于反推**当前这一步**用户点了什么、点完后界面变成什么样。

- **图 1（点击前一帧 + 红色十字+圆圈标记 ({x}, {y})）**：这是用户**点击前**的画面，红色标记标在本步点击的位置上。红色标记是工具叠加的、真机上并不存在。**这一帧是判断"点了哪个元素（label）与操作意图（action）"的主依据**——因为被点的目标元素在点击前仍清晰可见（点击后常已消失/跳页/被新画面覆盖）。
- **图 2（点击后当前帧 + 红色标记 ({x}, {y})）**：这是**抬手瞬间（点击完成后）**的画面，同一位置也标了红色标记。它用于看点击产生的**效果**（页面切换、选中态变化、弹窗出现）；但对"立即跳页/立即生效"的按钮，目标元素**可能已消失**，故识别点了什么**以图 1 为准**。
- **图 3（点击后当前帧，干净无标记）**：与图 2 同一时刻、但无任何红色标记的原图。**assertion 必须只依据图 3 来写**，绝不会把红色标记误当成界面内容。

**反推策略**：
1. **识别"点了什么"以图 1（点击前+标记）为主**：看图 1 标记位置上/周围有什么真实可点元素（按钮/菜单项/图标/色块/形状）——那就是用户实际点的目标。
2. 再看图 2（点击后）确认点击**效果**：页面是否切换、哪个选项变成选中态、是否弹出新面板。若图 1 标记处与图 2 效果矛盾，**以图 1 的元素 + 图 2 的效果**综合判断意图（例如图 1 标记在"展开箭头"上、图 2 面板展开了 → action 是"点击展开箭头展开面板"，**不是**滑动、也不是关闭）。
3. **选中态切换**：当一行/一组里有多个相邻可选项（风格 HiOS↔Vision Art、颜色 A↔B、形状切换），对比图 1 与图 2 中**高亮/选中边框落在哪个选项**——若选中项从图 1 的 X 变成图 2 的 Y，本步是"选择 Y / 切换到 Y"。同时参考标记坐标在该行的左/右位置佐证点的是哪一个。

请告诉我：

1. **label**：用户点击的具体 UI 元素文字标签（中文/英文按真实显示）。
   - 是 Apply / 确定 / 取消 / OK 这种确认按钮 → 给确切按钮文字
   - 是菜单项/Tab → 给文字
   - **无文字的视觉控件**（颜色块/形状选项/图标/缩略图）→ 描述其视觉特征：
     - 颜色块/色板 → 「从左数第N个 + 颜色名」（如「从左数第3个青紫双色」），单帧无文字易混，位置序号最可靠
     - 形状选项（一排无文字的灰色形状剪影：方形/圆角方形/圆形/超椭圆等，单帧极易混淆）→ 「从左数第N个 + 形状名」（如「从左数第3个圆形」），不要只写形状名
     - 缩略图/壁纸 → 内容描述（如「抽象渐变壁纸」「山景风景照」）
     - 图标 → 图标含义（如「设置图标」「相机图标」）
   - 实在无法识别具体特征 → ""（空字符串）
2. **action**：基于上下文，用一句中文描述操作目的（10-25字）。**重要**：如果是无文字视觉控件，必须把视觉特征写进 action 里，避免「点击某个颜色」「选择某个形状」这种泛化表述。例如：
   - "选择红色作为图标主题色"（**不要**写"点击颜色选择器中的某一种颜色"）
   - "选择圆角方形作为图标形状"（**不要**写"选择形状之一"）
   - "点击 Apply 应用 Vision Art 图标风格"
   - "点击壁纸进入壁纸设置页"
   - "选择 HiOS 风格图标"
   - **滑块/进度条/SeekBar 类控件（如音量条、亮度条、Icon Size 大小条、播放进度）必须用「滑动/拖动」描述、不要用「点击」**：单击滑块无法可靠调到目标档位，须写成"向左/向右滑动 XXX 滑块，将其调整为 <目标档位>"。例如标记落在大小调节条上且目标是放大，应写 "在 Icon Size 滑块上向右滑动，将图标大小调整为 big"（**不要**写"点击 Icon Size 滑块"，也**不要**机械写"拖到最右端"——按目标档位描述即可）。
   - **色块/色卡/调色板类（一排无文字的圆形或方形颜色样本）必须写「位置序号 + 颜色（含拼色）」唯一定位，禁止写"四色组合""某种颜色""某个色块"这类含糊词**：按它在该行**从左数第几个**、以及该样本的**颜色构成**（纯色写颜色名；拼色写"左X右Y/上X下Y"，如"青紫双色""蓝橙双色""蓝黄分色"）描述。例如标记落在颜色行从左数第3个、左青右紫的色块，应写 "选择颜色行从左数第3个青紫双色色块作为图标主题色"。无法判断颜色时，至少给出"从左数第N个色块"的序号定位。
   - **形状选项类（一排无文字的灰色形状剪影：方形/圆角方形/圆形/超椭圆等，单帧极易混淆，执行端常把"圆形"和相邻形状认错）必须写「从左数第N个 +（形状名）」唯一定位**，如标记落在形状行从左数第3个的圆形，应写 "选择形状行从左数第3个（圆形）作为图标形状"，**禁止只写"选择圆形"或"选择形状之一"**。
   - **通用规则——凡是「一行/一组多个并列可选项里选一个」（色块、形状、风格缩略图、壁纸样本、字体样本等无文字或外观相近的控件），action 与 assertion 都必须带「从左数第N个」（横排）或「从上数第N个」（竖排）位置序号 + 特征名，不能只靠名称/颜色识别**——这类控件单帧易混，位置序号是最可靠的唯一定位。先数出标记落点在该行/该组里是第几个，再写序号。
   - **数序起点基准**：数「第N个」时**只数同一类的并列样本本身**，跳过行首的「自定义 / 画笔 / + / Customize」按钮、竖分隔线、已选预览等非选项元素；从第一个真正的可选样本算「从左数第1个」。例如颜色行最左是画笔自定义按钮、其后有竖分隔线，则分隔线右侧第一个色块才是「从左数第1个」。
3. **assertion**：操作完成后【图 3（干净当前帧，无任何红色标记）上能直接看到的最终状态】（15-30字）。必须能被"只看一张截图"的视觉模型可靠核对，严格遵守：
   - 用【结果状态】描述，**禁止用"变为/切换为/更新为/不再/变化/恢复"等变化动词**（单帧看不到"变化过程"）；
   - 只断言【截图里肉眼可见且稳定】的元素：选项的高亮/选中边框、开关颜色（蓝/橙=开启，灰=关闭）、可见文字或标签、滑块档位文字、当前页面标题；
   - **禁止断言不可见/难分辨的内容**：发光效果、动画、渐变、"图标预览主题色"等细微视觉差异；
   - **禁止把图 2 上的红色/黄色调试标注（十字、圆圈、箭头、"TAP/LONGPRESS/SWIPE" 文字、坐标数字）当成界面元素**——它们是工具叠加上去的点击位置标记、真机运行时并不存在，绝不能写进 assertion 或 action（如"XX 位置显示红色 TAP 标记"是错的）；断言只描述标记**底下/周围真实的 UI 状态**；
   - **若本步是"进入/打开新页面"的导航点击**（进入某设置页、打开某功能页、确定后跳页）：assertion 必须描述**跳转后到达页面**的可见状态（新页面标题、新出现的分区/选项/控件）。**此类点击是上面"只依据图 3"规则的明确例外**——因为抬手瞬间的图 3 常常还停留在点击前的旧页面（跳转尚未渲染完成）。这种情况下**绝不要去描述图 3 里那个"被点的按钮"**（如"Icon Style 按钮处于选中状态""Icon Style 按钮位于底部导航栏中"都是错的——那是点击前/点击中的状态），而要按 action 的意图断言**点击后应进入的目标页标题**（如点 Icon Style → "页面顶部标题显示 Icon Style，展示图标风格与颜色等选项"）；
   - **若本步是"单选项/模式切换"点击**（在一组并列可选项中点其中一个，如 Standard Mode↔Mini Mode、Light↔Dark↔Auto、HiOS↔XOS、深色/浅色模式、字号档位、风格选择等）：assertion 必须描述**点击后**的预期选中态——即"被点的那个选项变为选中态、其他选项变为未选中"。**这也是"只依据图 3"规则的例外**——单选切换有时需要二次确认（弹窗 OK）才真正生效，抬手瞬间的图 3 可能仍显示旧选中态。这种情况下**绝不要描述图 3 里"旧选项仍选中"的画面**（如点击 Mini Mode 后写"Standard Mode 显示选中标记、Mini Mode 显示未选中标记"是**严重错误**——这是反向断言，永远不会通过），而要按 action 的意图断言**目标项被选中**（如点 Mini Mode → "Mini Mode 选项右侧显示选中标记/带蓝色描边/被勾选"，或者描述切换后即将出现的确认弹窗如"屏幕中央弹出 Mini Mode 启用说明对话框，底部带 OK 按钮"）；
   - **判定"导航点击/单选切换"两类例外的简易判据**：
     - action 含"进入/打开/跳转/查看/前往"+ 页面名 → 导航点击例外
     - action 含"选择/切换/启用/开启/关闭/设为"+ 模式/选项名 → 单选切换例外
     - action 含"确定/OK/Apply/确认"且伴随弹窗 → 通常是导航点击例外（按确认后跳转的目标页写）
     - 普通的"开关 toggle / 图标点击 / 控件聚焦"等点击 → 仍按"只依据图 3"规则写当前帧可见状态
   - 一条断言只核对【一个可见点】，**不要"A 且 B"复合**（尤其别把可见项和不可见的预览变化绑在一起）。
   正例（这样写）：
   - "颜色行从左数第3个色块带蓝色选中描边"
   - "形状选择区从左数第3个（圆形）带选中边框"
   - "Follow System Colors 开关显示为橙色开启态"
   - "页面顶部标题显示「壁纸」"
   - "Icon Size 滑块右侧显示 big"
   反例（不要这样写）：
   - "图标预览变为红色主题"（不可见 + 变化动词）
   - "Icon Style 按钮位置显示红色 TAP 标记"（把工具叠加的调试标记当成了 UI 元素）
   - "开关变为关闭，预览不再显示发光效果"（变化动词 + 不可见 + 复合）
   - "Standard Mode 选项右侧显示棕色圆形选中标记，Mini Mode 显示空心圆形未选中标记"（**反向断言**：本步 action 是点击 Mini Mode，断言却写"Standard 仍选中"，这是图 3 上点击前的旧状态——必须按 action 意图改成"Mini Mode 选项被选中/弹出 Mini Mode 启用说明对话框"）

**严格输出 JSON**（不要 markdown code fence）：
{{"label": "...", "action": "...", "assertion": "..."}}"""

PROMPT_LONGPRESS = """这是 Android 手机录屏的截图，用于反推**当前这一步**用户长按了什么。

- **图 1（长按前一帧 + 黄色长十字标记 ({x}, {y})）**：用户**长按前**的画面，黄色标记标在长按位置上。黄色标记工具叠加、真机不存在。**判断长按了哪（label/action）以这一帧为主**——长按目标在按下前清晰可见。
- **图 2（长按后当前帧 + 黄色标记 ({x}, {y})）**：抬手后的画面，同位置标黄色标记，用于看长按**效果**（如弹出菜单）。
- **图 3（长按后当前帧，干净无标记）**：与图 2 同一时刻但无标记的原图。**assertion 必须只依据图 3 来写**。

请告诉我：
1. **label**：长按命中的元素或区域（如「桌面空白处」「Chrome 图标」「某条聊天记录」），无具体元素则给「屏幕空白处」。
2. **action**：长按操作的中文描述（10-25字），如「长按桌面空白处呼出桌面菜单」「长按 Chrome 图标进入编辑模式」。
3. **assertion**：长按后【图 3（干净当前帧）可见的最终状态】（15-30字）。用结果状态、只写可见元素，禁止变化动词与不可见效果，**禁止把黄色标记当界面元素**。如「桌面底部出现含「壁纸」「图标风格」「设置」的编辑功能栏」。

**严格输出 JSON**：{{"label": "...", "action": "...", "assertion": "..."}}"""

PROMPT_SWIPE = """这是 Android 手机录屏的截图，用于反推**当前这一步**用户滑动操作的语义。

- **图 1（前一帧，干净无标记）**：上一步操作刚完成时的画面。
- **图 2（当前帧 + 红色箭头 从 ({x1},{y1}) 指向 ({x2},{y2}) 方向 {direction}）**：红色箭头是工具叠加的、**仅用于告诉你滑动方向**，真机上不存在；只用它判断滑动语义（label/action）。
- **图 3（当前帧，干净无标记）**：与图 2 同一时刻但无箭头的原图。**assertion 必须只依据图 3 来写**。

**核心识别要点（2026-06-22新增）**：
- **目标导向滑动 vs 浏览式滑动**：观察图1和图3，如果**图3中新露出某个明显的功能项/按钮/选项（如Display Size、Apply、某个分区标题）**，这通常是用户为了**找到该选项**而滑动，action应体现目的（如「向上滑动寻找Display Size选项」）；如果只是普通浏览内容，则写「向上滑动浏览设置项」。
- **判断标准**：新露出的选项如果**名称清晰、位置醒目（如列表项、分区标题）**，大概率是滑动的目标；如果只是普通文字/图片内容滚动，则是浏览。

请告诉我：
1. **label**：滑动发生在什么界面/区域（如「显示与亮度设置页面」「app drawer 主页」「壁纸预览」）。
2. **action**：滑动操作的中文描述（10-30字），保留方向，**如果新露出明显功能项则体现目的**：
   - 目标导向示例：「在显示设置页面向上滑动寻找Display Size选项」「向下滑动查找Apply按钮」
   - 浏览式示例：「在设置页面向上滑动浏览更多选项」「向上滑动浏览应用图标」
3. **assertion**：滑动后【图 3（干净当前帧）可见的最终页面状态】（15-35字）。严格遵守：
   - **必须断言"滚动后新露出/可见的页面内容"**：新出现的**关键选项名称**（如Display Size、More Settings分区）、分区标题、控件；
   - **禁止在滑动步断言任何"选中态 / 高亮 / 开关状态 / 第几个被选中"**——这些是点击步才核对的状态，滑动本身不改变选中项；**尤其不要把上一帧里某个选项的选中状态当成本步结果照抄过来**；
   - 用结果状态、禁止变化动词与不可见效果；
   - **禁止把红色箭头/调试标注当成界面元素**。
   正例：「界面下方露出Display Size和Screen Timeout选项」「页面滚动到More Settings分区，显示出Wallpapers选项」。
   反例：「Shape 区域第四个形状被选中」（滑动步不该断言选中态）、「红色箭头指向某区域」（把调试标注当UI）、「整体界面因滚动向上移动」（过程描述，应写新露出什么内容）。

**严格输出 JSON**：{{"label": "...", "action": "...", "assertion": "..."}}"""


# ============================================================================
# 模块级辅助（移植自 PoC 验证版 _poc_screencap_to_yaml.py）
# ============================================================================


def _strip_code_fence(text: str) -> str:
    """剥掉 AI 偶尔附加的 ```json ... ``` 代码围栏，返回纯 JSON 文本。

    依次尝试：(1) ```json {...} ``` 围栏内对象；(2) 裸 ``{...}`` 片段；
    (3) 原文 strip。供 :func:`json.loads` 容错解析（R3.1 JSON 解析容错）。
    """
    text = text.strip()
    m = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL)
    if m:
        return m.group(1)
    m = re.search(r"\{.*\}", text, re.DOTALL)
    if m:
        return m.group(0)
    return text


# 抢救式字段提取正则：当整体 JSON 解析失败（模型偶发返回畸形/截断 JSON）时，按字段名
# 直接抠出 label/action/assertion 的字符串值，避免一次解析失败就把整步降级为坐标兜底。
# 2026-06-22 增强：容忍内嵌未转义双引号（如 "Display & Brightness"），贪婪匹配到最后一个双引号。
_FIELD_SALVAGE_RES = {
    "label": re.compile(r'"label"\s*:\s*"(.+?)"(?=\s*[,}])'),
    "action": re.compile(r'"action"\s*:\s*"(.+?)"(?=\s*[,}])'),
    "assertion": re.compile(r'"assertion"\s*:\s*"(.+?)"(?=\s*[,}])'),
}


def _salvage_json_fields(raw: str) -> dict:
    """整体 JSON 解析失败时，正则抢救 ``label`` / ``action`` / ``assertion`` 字符串值。

    仅抠取三个已知字段的字符串字面量并还原常见转义（``\\"`` / ``\\n`` 等），中文原样保留。
    返回命中字段的 dict（可能为空）。供 :meth:`call_ai_vision` 在 ``json.loads`` 失败后
    抢救可用内容，减少 json_parse_error 兜底（R3.1）。
    """
    out: dict = {}
    for key, rx in _FIELD_SALVAGE_RES.items():
        m = rx.search(raw or "")
        if m:
            val = m.group(1)
            val = val.replace('\\"', '"').replace("\\n", "\n").replace("\\t", "\t").replace("\\\\", "\\")
            out[key] = val
    return out


def _try_load_font(size: int = 30):
    """尝试加载系统中文字体；失败回退默认字体（标记仍可见，仅文字偏小）。"""
    for font_path in (
        r"C:\Windows\Fonts\msyh.ttc",    # 微软雅黑
        r"C:\Windows\Fonts\simhei.ttf",  # 黑体
        r"C:\Windows\Fonts\arial.ttf",   # Arial 兜底
    ):
        if os.path.exists(font_path):
            try:
                return ImageFont.truetype(font_path, size)
            except Exception:  # noqa: BLE001
                continue
    return ImageFont.load_default()


# ============================================================================
# VisionAIReverser（类骨架；方法体在任务 2.2 / 2.3 实现）
# ============================================================================


class VisionAIReverser:
    """多模态 AI 双图反推器，复用 generate_cases 的 OpenAI 兼容客户端风格。

    用法（任务 2.2 / 2.3 实现后）::

        client = OpenAI(api_key=..., base_url=DEFAULT_BASE_URL)
        reverser = VisionAIReverser(client=client, model="glm-4.5v")
        steps, ai_calls = reverser.reverse(run_dir)
    """

    def __init__(self, client, model: str = DEFAULT_MODEL, max_retries: int = DEFAULT_MAX_RETRIES):
        """初始化反推器。

        :param client: OpenAI 兼容客户端实例（如 ``OpenAI(api_key, base_url)``），
            复用 ``generate_cases.AIClient`` 的调用风格；本类不负责创建客户端，
            由 CLI（record_to_yaml.py）注入，便于单测 mock。
        :param model: 多模态模型名，默认 ``glm-4.5v``，可通过参数覆盖（R2.5）。
        :param max_retries: 单次 AI 调用失败时的指数退避重试次数（R3.1）。
        """
        self.client = client
        self.model = model
        self.max_retries = max_retries

    def mark_image(self, src_path: Path, dst_path: Path, op: dict) -> None:
        """在截图上标注本次操作落点 / 方向，落盘到 ``dst_path``。

        复用 PoC 验证过的实现：tap=红十字+圆圈、longpress=黄色长十字、
        swipe=红色箭头（start→end）。

        :param src_path: 原始截图路径（未标注）。
        :param dst_path: 标注后截图输出路径（``screenshots_marked/``）。
        :param op: 操作记录 dict（含 op_type / x / y / start / end / direction）。
        """
        src_path = Path(src_path)
        dst_path = Path(dst_path)
        img = Image.open(src_path).convert("RGB")
        draw = ImageDraw.Draw(img)
        font = _try_load_font(36)

        op_type = op.get("op_type")
        if op_type == "tap":
            x, y = op["x"], op["y"]
            # 红十字 + 圆圈
            cross_len = 60
            draw.line((x - cross_len, y, x + cross_len, y), fill=(255, 0, 0), width=6)
            draw.line((x, y - cross_len, x, y + cross_len), fill=(255, 0, 0), width=6)
            draw.ellipse(
                (x - 50, y - 50, x + 50, y + 50),
                outline=(255, 0, 0),
                width=6,
            )
            draw.text((x + 60, y - 50), f"TAP\n({x},{y})", fill=(255, 0, 0), font=font)
        elif op_type == "longpress":
            x, y = op["x"], op["y"]
            # 黄色长十字（更长，区分 tap）
            cross_len = 100
            draw.line((x - cross_len, y, x + cross_len, y), fill=(255, 200, 0), width=8)
            draw.line((x, y - cross_len, x, y + cross_len), fill=(255, 200, 0), width=8)
            draw.ellipse(
                (x - 70, y - 70, x + 70, y + 70),
                outline=(255, 200, 0),
                width=8,
            )
            draw.text(
                (x + 80, y - 60), f"LONGPRESS\n({x},{y})", fill=(255, 150, 0), font=font
            )
        elif op_type == "swipe":
            start = op.get("start") or [op["x"], op["y"]]
            end = op.get("end") or [op["x"], op["y"]]
            x1, y1 = start
            x2, y2 = end
            # 红色粗线 + 终点箭头三角
            draw.line((x1, y1, x2, y2), fill=(255, 0, 0), width=10)
            # 起点圆
            draw.ellipse(
                (x1 - 25, y1 - 25, x1 + 25, y1 + 25), outline=(255, 0, 0), width=6
            )
            # 终点箭头：在 end 处画三角形指向方向
            angle = math.atan2(y2 - y1, x2 - x1)
            arrow_len = 50
            arrow_angle = math.radians(30)
            for sign in (-1, 1):
                ax = x2 - arrow_len * math.cos(angle + sign * arrow_angle)
                ay = y2 - arrow_len * math.sin(angle + sign * arrow_angle)
                draw.line((x2, y2, ax, ay), fill=(255, 0, 0), width=10)
            draw.text(
                (x2 + 20, y2 - 60),
                f"SWIPE {op.get('direction', '')}\n({x1},{y1})→({x2},{y2})",
                fill=(255, 0, 0),
                font=font,
            )

        dst_path.parent.mkdir(parents=True, exist_ok=True)
        img.save(dst_path, "PNG")

    def call_ai_vision(
        self,
        images_b64: list[str],
        prompt: str,
        max_retries: Optional[int] = None,
    ) -> dict:
        """调用一次多模态视觉 API（OpenAI 兼容 chat.completions），返回 JSON dict。

        含指数退避重试与 JSON 解析容错（剥 json 代码围栏）；重试耗尽或
        返回内容不可用时抛 :class:`AIVisionError`。

        :param images_b64: base64 图片列表，顺序 ``[prev_b64, curr_b64]``。
        :param prompt: 文本提示词（PROMPT_TAP / PROMPT_LONGPRESS / PROMPT_SWIPE 之一，已 format）。
        :param max_retries: 重试次数（默认取构造参数）。
        :returns: 含 ``label`` / ``action`` / ``assertion`` 的 dict。
        :raises AIVisionError: 调用失败或返回内容不可用（``reason`` 标注失败归类）。
        """
        if max_retries is None:
            max_retries = self.max_retries
        max_retries = max(1, int(max_retries))

        content: list[dict] = [
            {
                "type": "image_url",
                "image_url": {"url": f"data:image/png;base64,{img}"},
            }
            for img in images_b64
        ]
        content.append({"type": "text", "text": prompt})

        last_reason = "api_error"
        last_message = "unknown"
        for attempt in range(max_retries):
            try:
                resp = self.client.chat.completions.create(
                    model=self.model,
                    temperature=DEFAULT_TEMPERATURE,
                    timeout=DEFAULT_AI_TIMEOUT,
                    messages=[{"role": "user", "content": content}],
                )
                raw = resp.choices[0].message.content or ""
                try:
                    obj = json.loads(_strip_code_fence(raw))
                except json.JSONDecodeError as e:
                    # 整体解析失败 → 正则抢救三字段，命中 action/label 即视为可用（R3.1）。
                    salvaged = _salvage_json_fields(raw)
                    if salvaged.get("action") or salvaged.get("label"):
                        salvaged.setdefault("_raw", raw)
                        salvaged["_salvaged"] = True
                        return salvaged
                    last_reason = "json_parse_error"
                    last_message = f"JSON 解析失败：{e}；raw={raw!r}"
                else:
                    if isinstance(obj, dict):
                        obj.setdefault("_raw", raw)
                        return obj
                    last_reason = "json_parse_error"
                    last_message = f"AI 返回非 dict：{type(obj).__name__}"
            except APITimeoutError as e:  # type: ignore
                last_reason = "timeout"
                last_message = f"{type(e).__name__}: {e}"
            except RateLimitError as e:  # type: ignore
                last_reason = "rate_limit"
                last_message = f"{type(e).__name__}: {e}"
            except APIError as e:  # type: ignore
                # 智谱可能把 429/1305 限流包在通用 APIError 里返回，按消息识别为 rate_limit
                # 以走更长退避（否则当 api_error 短退避会很快放弃）。
                msg = f"{type(e).__name__}: {e}"
                last_reason = "rate_limit" if self._is_rate_limit_message(msg) else "api_error"
                last_message = msg
            except Exception as e:  # noqa: BLE001
                msg = f"{type(e).__name__}: {e}"
                last_reason = "rate_limit" if self._is_rate_limit_message(msg) else "api_error"
                last_message = msg

            # 退避后重试（最后一次尝试不再 sleep，直接抛出）。rate_limit 用更长退避
            # （RATE_LIMIT_BACKOFF_BASE*2**n 封顶 cap）骑过账号级限流窗口；其它错误用
            # 轻量指数退避（2**n）。叠 ±15% 抖动避免多机同步重试。
            if attempt < max_retries - 1:
                time.sleep(self._retry_backoff_seconds(attempt, last_reason))

        raise AIVisionError(last_message, reason=last_reason)

    # 限流消息特征（智谱 1305 配额/并发、HTTP 429、rate limit 文案）。
    _RATE_LIMIT_HINTS = ("429", "1305", "rate limit", "rate_limit", "too many requests", "限流", "频繁")

    @classmethod
    def _is_rate_limit_message(cls, message: str) -> bool:
        """从异常文案判断是否属于限流类错误（用于走更长退避）。"""
        low = (message or "").lower()
        return any(h in low for h in cls._RATE_LIMIT_HINTS)

    @staticmethod
    def _retry_backoff_seconds(attempt: int, reason: Optional[str]) -> float:
        """按失败原因计算重试退避秒数（含 ±15% 抖动）。

        - ``rate_limit``：``RATE_LIMIT_BACKOFF_BASE * 2**attempt`` 封顶
          ``RATE_LIMIT_BACKOFF_CAP``（默认 5/10/20/30…），骑过账号级 429 窗口；
        - 其它（timeout/api_error）：``GENERIC_BACKOFF_BASE**attempt``（1/2/4…）。
        """
        if reason == "rate_limit":
            delay = min(RATE_LIMIT_BACKOFF_BASE * (2 ** attempt), RATE_LIMIT_BACKOFF_CAP)
        else:
            delay = float(GENERIC_BACKOFF_BASE ** attempt)
        jitter = 1.0 + random.uniform(-0.15, 0.15)
        return max(0.0, delay * jitter)

    def reverse_op(
        self,
        op: dict,
        marked_curr_png: Path,
        prev_unmarked_png: Path,
        curr_unmarked_png: Optional[Path] = None,
        marked_prev_png: Optional[Path] = None,
    ) -> AIStepResult:
        """对单个 op 调 AI 反推，返回 :class:`AIStepResult`。

        根据 ``op_type`` 选取对应 prompt（tap/longpress/swipe）调用 :meth:`call_ai_vision`。

        **tap/longpress 的「点击前识别帧」策略（关键）**：抬手截图（当前帧）是点击
        *完成后* 的画面，被点元素常已消失/跳页/被覆盖，无法可靠识别"点了什么"。故对
        tap/longpress，**把点击标记打在「前一帧」（即点击前、目标元素仍在的画面）上**
        （``marked_prev_png``），作为 label/action 的**主识别图**；当前帧（标注/干净）
        仅用于看点击效果与写 assertion。swipe 不受影响（方向箭头 + 滚动后内容均在当前帧）。

        图序：
          - tap/longpress：``[marked_prev, marked_curr, curr_unmarked]``——图1=点击前+标记
            （识别点了哪个元素，主依据）、图2=点击后+标记（看效果/选中态）、图3=点击后干净
            （写 assertion）。``marked_prev`` 缺失时回退用 ``prev_unmarked``。
          - swipe：``[prev_unmarked, marked_curr, curr_unmarked]``（保持原行为）。

        AI 成功 → ``label_source="ai"``；失败 → 降级为 Coord_Fallback_Step（坐标级
        ``action`` + ``label_source="none"`` + ``failed_reason`` 归类），不抛异常（R3.1）。

        :param op: 操作记录 dict。
        :param marked_curr_png: 当前帧标注图路径。
        :param prev_unmarked_png: 前一帧未标注原图路径。
        :param curr_unmarked_png: 当前帧未标注原图路径（供 assertion 判断；缺省退回标注图）。
        :param marked_prev_png: 前一帧标注图路径（tap/longpress 的点击前识别主图；缺省回退
            ``prev_unmarked_png``）。
        :returns: 反推结果 :class:`AIStepResult`。
        """
        started = time.monotonic()

        # 选取 prompt（按 op_type 分流）；未知类型直接坐标级兜底，不调 AI。
        op_type = op.get("op_type")
        if op_type == "tap":
            prompt = PROMPT_TAP.format(x=op["x"], y=op["y"])
        elif op_type == "longpress":
            prompt = PROMPT_LONGPRESS.format(x=op["x"], y=op["y"])
        elif op_type == "swipe":
            start = op.get("start") or [op["x"], op["y"]]
            end = op.get("end") or [op["x"], op["y"]]
            prompt = PROMPT_SWIPE.format(
                x1=start[0],
                y1=start[1],
                x2=end[0],
                y2=end[1],
                direction=op.get("direction") or "未知",
            )
        else:
            duration_ms = (time.monotonic() - started) * 1000.0
            return AIStepResult(
                label="",
                action=self._coord_fallback_action(op),
                assertion=FALLBACK_ASSERTION,
                label_source="none",
                ai_raw=None,
                failed_reason="api_error",
                duration_ms=duration_ms,
            )

        # 图序与「点击前识别帧」策略（见方法 docstring）：
        #   - tap/longpress：图1 用 marked_prev（点击前+标记，识别点了哪个元素的主依据），
        #     缺失则回退 prev_unmarked；随后 marked_curr（点击后+标记）、curr_unmarked（断言）。
        #   - swipe：图1 用 prev_unmarked（保持原行为），随后 marked_curr、curr_unmarked。
        images_b64: list[str] = []
        is_tap_like = op_type in ("tap", "longpress")
        first_frame: Optional[Path] = None
        if is_tap_like and marked_prev_png is not None and Path(marked_prev_png).exists():
            first_frame = Path(marked_prev_png)
        elif prev_unmarked_png is not None and Path(prev_unmarked_png).exists():
            first_frame = Path(prev_unmarked_png)
        if first_frame is not None:
            images_b64.append(
                base64.b64encode(first_frame.read_bytes()).decode("utf-8")
            )
        images_b64.append(
            base64.b64encode(Path(marked_curr_png).read_bytes()).decode("utf-8")
        )
        curr_clean = Path(curr_unmarked_png) if curr_unmarked_png is not None else None
        if curr_clean is not None and curr_clean.exists():
            images_b64.append(
                base64.b64encode(curr_clean.read_bytes()).decode("utf-8")
            )

        try:
            ai = self.call_ai_vision(images_b64, prompt, max_retries=self.max_retries)
        except AIVisionError as exc:
            # AI 失败兜底：坐标级 action + label_source=none + failed_reason 归类（R3.1/R3.2）
            duration_ms = (time.monotonic() - started) * 1000.0
            return AIStepResult(
                label="",
                action=self._coord_fallback_action(op),
                assertion=FALLBACK_ASSERTION,
                label_source="none",
                ai_raw=None,
                failed_reason=exc.reason or "api_error",
                duration_ms=duration_ms,
            )

        duration_ms = (time.monotonic() - started) * 1000.0
        label = ai.get("label", "") or ""
        action = ai.get("action") or self._coord_fallback_action(op)
        assertion = ai.get("assertion") or FALLBACK_ASSERTION
        # action↔assertion 一致性兜底（仅对 tap 类点击有意义）：当 action 自称"关闭/收起
        # 某面板"、assertion 却描述"该面板正显示/弹出"时判为矛盾，把误判的关闭动作改写为
        # "打开/展开"语义并标注待研发确认（详见 _reconcile_action_assertion）。
        if op_type == "tap":
            action = self._reconcile_action_assertion(label, action, assertion)
            # op_type↔动作动词一致性：tap 操作不应被描述成"滑动/拖动"。命中则按点击语义
            # 改写并标注待研发确认（详见 _enforce_tap_not_swipe）。
            action = self._enforce_tap_not_swipe(label, action)
        return AIStepResult(
            label=label,
            action=action,
            assertion=assertion,
            label_source="ai",
            ai_raw=ai,
            failed_reason=None,
            duration_ms=duration_ms,
        )

    # action 中表示"关闭/收起"的动词；assertion 中表示"显示/弹出"的状态词；以及在
    # action 与 assertion 间需要共现的 UI 容器名词。三者同时命中（且容器名词在
    # action、assertion 中都出现）才判矛盾，避免"返回到含控件的另一页面"等正常导航误伤。
    _DISMISS_KEYWORDS = ("关闭", "收起", "退出", "取消", "done", "dismiss", "close")
    _APPEAR_KEYWORDS = ("显示", "弹出", "出现", "展开", "打开")
    _UI_CONTAINER_NOUNS = ("面板", "界面", "设置", "对话框", "弹框", "弹窗", "菜单")
    # 断言里出现这些"已导航离开/回到主屏"信号时，关闭动作是合法的（关掉容器→回桌面/到
    # 新页面），不应判矛盾。避免"点Done关闭面板→主屏幕显示应用图标"被误纠（主屏幕的
    # "界面"二字与 action 的"界面"共现属巧合，并非同一个容器仍显示）。
    _NAVIGATED_AWAY_KEYWORDS = ("主屏幕", "桌面", "应用图标", "launcher", "home", "主界面", "主页")

    @classmethod
    def _detect_action_assertion_conflict(cls, action: str, assertion: str) -> bool:
        """检测「动作说关闭某容器、断言却说该容器正显示」的自相矛盾。

        判定须同时成立：
          1. action 含关闭类动词（关闭/收起/退出/取消/Done/close 等）；
          2. assertion 含显示类状态词（显示/弹出/出现/展开/打开）；
          3. 存在某个 UI 容器名词（面板/界面/设置/对话框/弹框/弹窗/菜单）**同时**出现在
             action 与 assertion 中——即动作要关的、正是断言说还在显示的那个容器；
          4. 排除项：assertion 描述"已回到主屏幕/桌面/到达另一页面"（含主屏幕/桌面/
             应用图标/home 等）时，关闭动作合法（容器已关、导航离开），**不判矛盾**。

        第 3 条要求容器名词共现，避免"点返回回到设置主页"误判；第 4 条排除"点Done关面板
        →回主屏幕"这类正常关闭+导航（assertion 的"界面"指主屏幕而非被关容器）。
        """
        a_low = action.lower()
        if not any(k in action or k in a_low for k in cls._DISMISS_KEYWORDS):
            return False
        if not any(k in assertion for k in cls._APPEAR_KEYWORDS):
            return False
        s_low = assertion.lower()
        if any(k in assertion or k in s_low for k in cls._NAVIGATED_AWAY_KEYWORDS):
            return False
        return any(
            noun in action and noun in assertion for noun in cls._UI_CONTAINER_NOUNS
        )

    @classmethod
    def _reconcile_action_assertion(cls, label: str, action: str, assertion: str) -> str:
        """矛盾时把"关闭类"动作改写为"打开/展开"语义并标注待研发确认；否则原样返回。"""
        if not cls._detect_action_assertion_conflict(action, assertion):
            return action
        target = (label or "").strip() or "该元素"
        return (
            f"点击{target}，打开/展开对应面板"
            f"（反推疑似将'打开'误判为'关闭'，已按断言修正，待研发确认）"
        )

    # tap 操作绝不应被描述成滑动/拖动（录制 op_type 已确定是点击）。这些"滑动类"动词
    # 一旦出现在 tap 步的 action 里，即为反推把点击误判成了滑动。注意只匹配"滑动/拖动"
    # 等动词，不匹配名词"滑块"，避免"点击滑块"被误伤。
    _SWIPE_VERBS = ("滑动", "拖动", "滑向", "划动", "拖拽", "swipe", "drag", "向上滑", "向下滑", "向左滑", "向右滑")

    @classmethod
    def _enforce_tap_not_swipe(cls, label: str, action: str) -> str:
        """tap 步 action 含滑动类动词时按点击语义改写并标注待研发确认；否则原样返回。

        录制原始 op_type 已确定本步是 tap（点击），若 AI 反推文案出现"向右滑动/拖动…"
        则属于操作类型与动作动词不符（把点击误读成了滑动）。此处确定性纠正，避免靠反复
        调 prompt。仅按动词判定，名词"滑块"不触发（如"点击滑块"正常保留）。
        """
        a_low = action.lower()
        if not any(v in action or v in a_low for v in cls._SWIPE_VERBS):
            return action
        target = (label or "").strip() or "该元素"
        return (
            f"点击{target}"
            f"（原反推为滑动动作、与录制的点击操作类型不符已修正，待研发确认）"
        )

    @staticmethod
    def _coord_fallback_action(op: dict) -> str:
        """AI 失败时的坐标级降级 action 文案（R3.1）。"""
        op_type = op.get("op_type")
        if op_type == "longpress":
            return f'长按屏幕坐标({op.get("x")}, {op.get("y")})'
        if op_type == "swipe":
            start = op.get("start") or [op.get("x"), op.get("y")]
            end = op.get("end") or [op.get("x"), op.get("y")]
            return f"从 ({start[0]}, {start[1]}) 滑动到 ({end[0]}, {end[1]})"
        return f'点击屏幕坐标({op.get("x")}, {op.get("y")})'

    def reverse(self, run_dir: Path) -> tuple[list[AIStepResult], list[dict]]:
        """主入口：读取 Run_Dir → 逐 op 反推 → 落盘 marked 图与 ai_calls.json。

        编排：
          1. 加载 ``operation_sequences.json`` + ``fingerprints.json``。
          2. 逐 op：:meth:`mark_image` + 选取双图（op_1 prev=initial 截图、
             op_N≥2 prev=``screenshots/op_{N-1:03d}.png`` 未标注图，curr 取
             ``screenshots_marked/op_{N:03d}.png``）+ :meth:`reverse_op`。
          3. 落盘 ``screenshots_marked/`` 与 ``ai_calls.json``（含请求摘要、响应、
             耗时、failed_reason）。

        **双图选取策略（R2.2）**：op_1 的 prev 取 ``op_000_initial.png``
        （Initial_Screenshot）；op_N≥2 的 prev 取 ``screenshots/op_{N-1:03d}.png``
        （**未标注原图**），curr 恒取 ``screenshots_marked/op_{N:03d}.png``（标注图）。
        prev 截图缺失时由 :meth:`reverse_op` 退回单图模式，不抛。

        **重跑覆盖（R3.3）**：指向同一 ``run_dir`` 重跑会覆盖 ``ai_calls.json`` 与
        ``screenshots_marked/`` 下同名标注图，无需重录。

        :param run_dir: 单次录制产物目录。
        :returns: ``(steps, ai_calls)`` 元组——``steps`` 为 :class:`AIStepResult`
            列表（长度恒等于操作数，R3.1），``ai_calls`` 为每次调用的明细 dict 列表。
        :raises FileNotFoundError: ``operation_sequences.json`` 不存在（R6.1）。
        """
        run_dir = Path(run_dir)
        ops_json = run_dir / "operation_sequences.json"
        if not ops_json.exists():
            raise FileNotFoundError(
                f"Run_Dir 缺少 operation_sequences.json：{ops_json}（请先用 "
                f"record_case.py --collector screencap 完成录制）"
            )

        with open(ops_json, "r", encoding="utf-8") as f:
            ops_payload = json.load(f)

        # fingerprints.json 由 CLI（record_to_yaml.py）单独读取用于 build_case_yaml；
        # 此处仅做存在性 best-effort 加载，缺失不阻断反推（R3 容错）。
        fp_json = run_dir / "fingerprints.json"
        if fp_json.exists():
            try:
                with open(fp_json, "r", encoding="utf-8") as f:
                    json.load(f)
            except (OSError, json.JSONDecodeError):  # 损坏的指纹不影响反推
                pass

        # 取第一条序列的操作明细（单 run_dir 恒为一条序列）。
        sequences = ops_payload.get("operation_sequences") or []
        operations: list[dict] = sequences[0].get("operations", []) if sequences else []

        screenshots_dir = run_dir / "screenshots"
        marked_dir = run_dir / "screenshots_marked"
        marked_dir.mkdir(parents=True, exist_ok=True)
        initial_png = screenshots_dir / "op_000_initial.png"

        steps: list[AIStepResult] = []
        ai_calls: list[dict] = []

        total = len(operations)
        # 实时进度：让研发能在控制台看到 AI 正在逐步调用（详细日志仍写 ai_calls.json）。
        print(
            f"  开始 AI 视觉反推：共 {total} 个操作（模型 {self.model}，双图喂入）……",
            flush=True,
        )

        for idx, op in enumerate(operations):
            n = idx + 1  # op 编号从 1 起（与 screencap 落盘 op_{N:03d}.png 对齐）
            curr_src = screenshots_dir / f"op_{n:03d}.png"
            marked_curr = marked_dir / f"op_{n:03d}.png"

            # 双图选取（R2.2）：op_1 prev=Initial，op_N≥2 prev=上一步未标注原图。
            prev_png = initial_png if n == 1 else screenshots_dir / f"op_{n - 1:03d}.png"
            marked_prev: Optional[Path] = None  # tap/longpress 的点击前识别图（见下）

            if curr_src.exists():
                # 在当前帧标注落点 / 方向 → screenshots_marked/（R2.7）。
                self.mark_image(curr_src, marked_curr, op)
                # tap/longpress：额外把点击标记打在「前一帧（点击前）」上作为识别主图，
                # 解决抬手截图丢失"点击瞬间目标元素"的问题（详见 reverse_op）。
                if op.get("op_type") in ("tap", "longpress") and prev_png.exists():
                    marked_prev = marked_dir / f"op_{n:03d}_prev.png"
                    self.mark_image(prev_png, marked_prev, op)
                result = self.reverse_op(
                    op, marked_curr, prev_png, curr_src, marked_prev_png=marked_prev
                )
                curr_recorded: Optional[str] = str(marked_curr)
            else:
                # 当前帧截图缺失（screencap 失败，R1.8）→ 无图可喂，直接坐标级兜底，
                # 不调 AI（R3.1）。
                result = AIStepResult(
                    label="",
                    action=self._coord_fallback_action(op),
                    assertion=FALLBACK_ASSERTION,
                    label_source="none",
                    ai_raw=None,
                    failed_reason="api_error",
                    duration_ms=0.0,
                )
                curr_recorded = None

            steps.append(result)

            # 实时进度行：op 序号 / 总数、op 类型、label_source（失败附原因）、动作摘要。
            _tag = (
                result.label_source
                if result.failed_reason is None
                else f"none/{result.failed_reason}"
            )
            print(
                f"    [{n}/{total}] {op.get('op_type')} → {_tag}: {result.action[:46]}",
                flush=True,
            )

            # ai_calls.json 单条明细：请求摘要 + 响应 + 耗时 + failed_reason（R2.6/R3.2）。
            ai_calls.append(
                {
                    "op_index": n,
                    "op_type": op.get("op_type"),
                    "model": self.model,
                    "prev_frame": str(prev_png),
                    "prev_frame_exists": prev_png.exists(),
                    "marked_prev_frame": str(marked_prev) if marked_prev else None,
                    "curr_frame": curr_recorded,
                    "request": {
                        "op_type": op.get("op_type"),
                        "x": op.get("x"),
                        "y": op.get("y"),
                        "start": op.get("start"),
                        "end": op.get("end"),
                        "direction": op.get("direction"),
                    },
                    "response": {
                        "label": result.label,
                        "action": result.action,
                        "assertion": result.assertion,
                    },
                    "ai_raw": result.ai_raw,
                    "label_source": result.label_source,
                    "duration_ms": round(result.duration_ms, 2),
                    "failed_reason": result.failed_reason,
                }
            )

        # 落盘 ai_calls.json（覆盖前次产物，R3.3）。
        with open(run_dir / "ai_calls.json", "w", encoding="utf-8") as f:
            json.dump(ai_calls, f, ensure_ascii=False, indent=2)

        return steps, ai_calls
