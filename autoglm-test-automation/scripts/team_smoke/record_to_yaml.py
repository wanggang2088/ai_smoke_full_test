r"""真机录制产物 → 多模态 AI 视觉反推 → 合规 cases.yaml（record_to_yaml.py）。

「Vision_Inferencer」CLI 入口：离线读取一个（或多个）录制 Run_Dir，调用
:class:`vision_reverser.VisionAIReverser` 把每个操作的 (prev, curr) 双图反推为
语义化步骤，拼装为对齐 ``YAML用例Schema规范.md`` 的冒烟用例 YAML，并用既有
``autoglm_test/loader.py::validate_suite`` 校验。AI 失败可重跑本工具，无需重录。

复用既有工具链，不另起炉灶（project-rules / 禁止另起炉灶）：
  - OpenAI 兼容客户端：复用 ``generate_cases`` 的 ``OpenAI`` 构造风格（智谱
    BigModel base_url）与 ``sanitize_error`` 脱敏；
  - 双图反推：复用 ``vision_reverser.VisionAIReverser``（方法体由任务 2.2 / 2.3
    实现，本 CLI 仅按 design.md 签名编排，不实现 reverser 内部）；
  - YAML 落盘：复用 ``record_case.YamlGenerator.dump_yaml``（@adb 双引号
    ``_AdbQuotingDumper`` 风格 + 原子写入）；
  - 校验：复用 ``autoglm_test.loader.TestCaseLoader.validate_suite``。

退出码（design.md「退出码」小节，R4.5 / R4.6）：
  - ``0``：``validate_suite`` 0 错误。
  - ``1``：校验失败（保留 cases.yaml 供研发修正），stdout 含每条错误项。
  - ``2``：AI 客户端初始化失败 / 参数错误。
  - ``3``：run_dir 不存在或缺关键文件。

环境：Windows + PowerShell，Python 调用命令为 ``py``，命令分隔符 ``;``。

用法::

    # 单 run-dir 反推
    py scripts\team_smoke\record_to_yaml.py <run-dir> ^
        [--model glm-4.5v] [--base-url URL] ^
        [--module app-launcher] [--name "玻璃模式开关"] [--priority P0] ^
        [--output smoke_cases/<module>/cases.yaml]

    # 多 run-dir 合并（platform_branches）—— 合并编排由任务 5.1 完善
    py scripts\team_smoke\record_to_yaml.py <run-dir-1> <run-dir-2> --merge ...

设计依据：.kiro/specs/device-record-vision-ai-cases/design.md

> 任务 3.1 范围：CLI 入口 + 单 run-dir 反推编排骨架 + 退出码处理。
> ``build_case_yaml`` 字段映射 / @adb 直通替换 / device 关键词判定由任务 3.2 完善；
> ``--merge`` 多 run-dir 合并由任务 5.1 完善（此处仅占位）。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path
from typing import Optional

# Windows 控制台 UTF-8 输出（避免中文 step 文案 / 错误项乱码）。
for _stream in (sys.stdout, sys.stderr):
    try:  # pragma: no cover - 取决于运行环境是否支持 reconfigure
        _stream.reconfigure(encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass

# 直接运行 / 作为脚本导入时，确保能 import 既有 autoglm_test 包（包根在工程根）
# 与同目录的 vision_reverser / record_case / generate_cases。
_HERE = Path(__file__).resolve()
sys.path.insert(0, str(_HERE.parents[2]))  # 工程根（含 autoglm_test 包 + generate_cases.py）
sys.path.insert(0, str(_HERE.parent))      # scripts/team_smoke（含 vision_reverser / record_case）

# 复用 generate_cases 的 OpenAI 客户端构造风格与异常脱敏（openai 缺失时 OpenAI=None），
# 以及 .env 加载逻辑 _load_env（读 cwd 的 .env + 工程根 .env），使本 CLI 与 SOP 写的
# 「配 .env 即可」一致——不必每次在终端 export 环境变量（project-rules / 禁止另起炉灶）。
from generate_cases import OpenAI, sanitize_error, _load_env  # noqa: E402

# 复用双图反推器（方法体由任务 2.2 / 2.3 实现；本 CLI 仅调用其 reverse 接口）。
from vision_reverser import (  # noqa: E402
    DEFAULT_BASE_URL,
    DEFAULT_MODEL,
    VisionAIReverser,
)

# 复用 record_case 既有 helper（禁止另起炉灶，project-rules §2/§5/§6/§7）：
#   - YamlGenerator：dump_yaml（@adb 双引号 representer + 原子写入）+ _generate_id（id 生成）；
#   - lookup_module_ownership：明细表回填 responsibility_field / dept_l2 / dept_l3（§5）；
#   - priority_to_level：P0/P1→L1、P2→L2 映射（§2）；
#   - detect_device / REAL_DEVICE_KEYWORDS：真机依赖关键词判定（§7）；
#   - ADB_PASSTHROUGH_CMDS：合法 @adb 直通指令集合（§6，校验替换目标合法）；
#   - STEP_TIMEOUT_GESTURE / STEP_TIMEOUT_ADB / PENDING_REVIEW / DEFAULT_TEARDOWN_ADB。
from record_case import (  # noqa: E402
    ADB_PASSTHROUGH_CMDS,
    DEFAULT_TEARDOWN_ADB,
    PENDING_REVIEW,
    STEP_TIMEOUT_ADB,
    STEP_TIMEOUT_GESTURE,
    Direction,
    EnvironmentFingerprint,
    Operation,
    OperationSequence,
    OpType,
    VariantMerger,
    YamlGenerator,
    detect_device,
    lookup_module_ownership,
    priority_to_level,
)

# 复用既有校验：load_suite + validate_suite。
from autoglm_test.exceptions import SuiteLoadError  # noqa: E402
from autoglm_test.loader import TestCaseLoader  # noqa: E402


# ============================================================================
# 退出码（design.md「退出码」小节）
# ============================================================================

EXIT_OK = 0
EXIT_VALIDATION_FAILED = 1
EXIT_CLIENT_OR_ARG_ERROR = 2
EXIT_RUN_DIR_MISSING = 3

# 默认优先级（缺省 P2 → L2，对齐 project-rules §2）。
DEFAULT_PRIORITY = "P2"

# 用例标签（design.md Data Models「cases.yaml 字段映射」表：tags=["smoke", module, "auto-generated"]）。
_BASE_TAGS = ("smoke", "auto-generated")

# ----------------------------------------------------------------------------
# AI 文案 → @adb 直通指令关键词映射（R2.4，project-rules §6）
# ----------------------------------------------------------------------------
# AI 反推产出的自然语言 action 命中以下关键词时，替换为等价 @adb 直通指令（由
# runner.py 绕开大模型直接执行）。规则顺序敏感：先判 home（「返回桌面」含「返回」
# 子串，须先于 back 命中），再 rotate / reboot，最后 back。替换目标必须 ∈
# ADB_PASSTHROUGH_CMDS（record_case 维护），否则不替换（保留 AI 原文）。
# 完整 @adb 直通指令族（与 runner.py 维护的 record_case.ADB_PASSTHROUGH_CMDS 一致）：
#   "@adb:home"             回桌面
#   "@adb:back"             返回上一级
#   "@adb:edit_mode"        长按桌面空白处进入桌面编辑模式（壁纸/小部件/图标风格/设置 功能栏）
#   "@adb:rotate_landscape" 切横屏
#   "@adb:rotate_portrait"  切竖屏
#   "@adb:rotate_auto"      恢复自动旋转
#   "@adb:reboot"           整机重启
# 命中关键词即把该 step.action 改写为对应指令（YAML 落盘时由 _AdbQuotingDumper
# 加双引号，形如 action: "@adb:home"），由 runner 绕开大模型直接执行，不交 AI。
_ADB_KEYWORD_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("@adb:home", ("回桌面", "返回桌面", "回到桌面", "返回主屏", "按home", "home键", "主屏幕")),
    ("@adb:rotate_landscape", ("旋转至横屏", "旋转到横屏", "切换到横屏", "切横屏", "旋转横屏", "横屏显示")),
    ("@adb:rotate_portrait", ("旋转至竖屏", "旋转到竖屏", "切换到竖屏", "切竖屏", "旋转竖屏", "竖屏显示")),
    # rotate_auto 在 landscape/portrait 之后判定：其关键词「自动旋转」不会误命中横/竖屏。
    ("@adb:rotate_auto", ("恢复自动旋转", "开启自动旋转", "打开自动旋转", "自动旋转", "恢复旋转")),
    ("@adb:reboot", ("重启手机", "整机重启", "重新启动手机", "重启设备", "重启系统")),
    ("@adb:back", ("按返回键", "点击返回键", "返回上一", "返回键", "按back", "back键")),
)

# 「桌面编辑模式」强映射关键词：长按桌面空白处进入编辑模式正是 @adb:edit_mode 的语义，
# 故即便文案含「长按」也应映射为 @adb:edit_mode——此规则在「混合手势保守边界」之前判定，
# 是 ``长按`` guard 的唯一豁免项（其余长按图标/长按记录等仍走 guard 保留 AI 原文）。
_ADB_EDIT_MODE_KEYWORDS: tuple[str, ...] = (
    "桌面编辑模式",
    "进入编辑模式",
    "编辑模式",
    "长按桌面空白",
    "长按屏幕空白",
    "呼出桌面菜单",
    "呼出桌面编辑菜单",
    "桌面编辑菜单",
    "桌面长按菜单",
)

# 保守边界（project-rules §6）：物理操作与其它手势 / 真机插卡等混合时不强行替换，
# 保留 AI 原文交运行时 AI Agent。命中以下任一标记则跳过 @adb 替换。
_ADB_MIX_GUARDS: tuple[str, ...] = (
    "长按",
    "拖动",
    "拖拽",
    "输入",
    "重复",
    "多次",
    "插卡",
    "拔卡",
    "插入",
    "sim",
)


def to_adb_passthrough(action: str) -> Optional[str]:
    """AI 文案 → ``@adb:`` 直通指令；不命中或与其它手势混合时返回 None（R2.4 / §6）。

    判定顺序：
      1. 「桌面编辑模式」强映射（含「长按桌面空白处进编辑模式」）→ ``@adb:edit_mode``，
         优先于下方混合手势保守边界（``长按`` guard 的唯一豁免）。
      2. 混合手势 / 真机插卡等保守边界命中 → 返回 None（保留 AI 原文）。
      3. 其余关键词规则（home/back/rotate_*/reboot）。

    :param action: AI 反推产出的自然语言操作描述。
    :returns: 命中且为受支持指令时返回 ``@adb:`` 指令字符串，否则 None（保留原文）。
    """
    text = (action or "").strip()
    if not text:
        return None
    lowered = text.lower()
    # 1) 桌面编辑模式强映射（豁免 ``长按`` guard）。
    if "@adb:edit_mode" in ADB_PASSTHROUGH_CMDS:
        for kw in _ADB_EDIT_MODE_KEYWORDS:
            if kw.lower() in lowered:
                return "@adb:edit_mode"
    # 2) 保守边界：混合手势 / 真机插卡等不强行替换。
    for guard in _ADB_MIX_GUARDS:
        if guard in lowered:
            return None
    # 3) 其余关键词规则。
    for cmd, keywords in _ADB_KEYWORD_RULES:
        if cmd not in ADB_PASSTHROUGH_CMDS:
            continue  # 防御：仅替换为 runner 支持的合法指令
        for kw in keywords:
            if kw.lower() in lowered:
                return cmd
    return None

# ----------------------------------------------------------------------------
# 瞬态面板模式库（音量面板等 SystemUI Dialog）—— 确定性后处理（治本规则）
# ----------------------------------------------------------------------------
# 背景（真机实测，systemui 音量用例）：按音量键弹出的「音量面板」是 SystemUI 的
# 瞬态 Dialog（mCurrentFocus=ComponentSystemUIDialog），3~5s 无交互自动消失，且：
#   - 没有可 `am start` 直达的 Activity（无法用 @adb intent 打开展开态；
#     android.settings.SOUND_SETTINGS 打开的是「设置App→声音」页，并非该面板）；
#   - 面板/滑块位置不固定（随机型 / 音量当前值 / 展开态浮动），坐标回放不可靠。
# 因此这类「瞬态面板上的精细手势」无法纯 @adb 或坐标治本，而 AI 看图决策又慢于
# 面板存活时间。确定性处理策略（保守、不误导执行端，对齐 project-rules §6/§7）：
#   1) 物理键入口：录制抓不到音量键（非触摸事件，getevent 状态机抓不到），自动在
#      序列最前注入 @adb:volume_up（弹出音量条、验证物理键），由 runner 直通执行；
#   2) 面板内后续手势步：标 status=pending_review 并在断言追加提示，明确告知研发
#      「瞬态面板 + 坐标不固定 + AI 易超时」，由研发决定真机人工 / 移出自动集。
# 命中信号：用例 name 或任一 step 文本含下列关键词。入口指令必须 ∈
# ADB_PASSTHROUGH_CMDS（runner 支持），否则不注入（防御）。
_TRANSIENT_PANEL_ENTRY_RULES: tuple[tuple[tuple[str, ...], str], ...] = (
    (("音量", "音量条", "音量面板", "音量调节", "volume"), "@adb:volume_up"),
)

# 瞬态面板内手势步的 pending_review 提示语（追加到断言末尾，幂等不重复）。
_TRANSIENT_PANEL_REVIEW_HINT = (
    "（音量面板为瞬态 SystemUI 对话框、滑块位置不固定，AI 操作易超时致面板消失，"
    "建议真机人工确认或移出自动冒烟集）"
)

# 注入入口步的断言（音量条弹出，由断言裁判看图确认物理键生效）。
_TRANSIENT_PANEL_ENTRY_ASSERTION = "按音量键，屏幕应弹出音量调节面板（音量条）"


def _match_transient_panel_entry(case_name: str, steps: list[dict]) -> Optional[str]:
    """命中瞬态面板关键词时返回应注入的 @adb 入口指令，否则 None。

    在 ``case_name`` + 所有 step 的 ``action``/``assertion`` 文本里做大小写不敏感
    关键词匹配；命中且入口指令受 runner 支持（∈ ADB_PASSTHROUGH_CMDS）才返回。
    """
    haystack = (case_name or "").lower()
    for s in steps:
        haystack += " " + str(s.get("action", "")).lower()
        haystack += " " + str(s.get("assertion", "")).lower()
    for keywords, entry_cmd in _TRANSIENT_PANEL_ENTRY_RULES:
        if entry_cmd not in ADB_PASSTHROUGH_CMDS:
            continue  # 防御：仅注入 runner 支持的合法指令
        if any(kw.lower() in haystack for kw in keywords):
            return entry_cmd
    return None


def detect_exploratory_pattern(
    steps: list[dict], case_name: str = ""
) -> bool:
    """检测用例是否包含探索式操作（需 exec_mode: agent）。

    判据（命中任一即返回 True）：
      1. 连续 2+ 步 action 相同（典型：录制时反复滑动找元素）
      2. action/assertion 含探索关键词（"查找" "浏览" "找到" "搜索" "寻找" "定位"）
      3. case_name 含探索关键词

    :param steps: 步骤列表（action/assertion 已为字符串）
    :param case_name: 用例名（可选，空串视作无效）
    :returns: True=探索式（应标 agent），False=固定路径（保持 replay）
    """
    探索关键词 = {"查找", "浏览", "找到", "搜索", "寻找", "定位", "探索"}

    # 判据1：连续重复 action（>=2 次连续相同视作试错滑动）
    for i in range(len(steps) - 1):
        curr_act = (steps[i].get("action") or "").strip()
        next_act = (steps[i + 1].get("action") or "").strip()
        if curr_act and curr_act == next_act:
            return True

    # 判据2/3：关键词匹配（case_name + 所有步骤 action/assertion）
    all_text = case_name + " "
    for st in steps:
        all_text += (st.get("action") or "") + " " + (st.get("assertion") or "")

    return any(kw in all_text for kw in 探索关键词)


def dedupe_consecutive_taps(steps: list[dict]) -> list[dict]:
    """去除连续重复的点击步骤（同一目标元素被AI识别两遍）。

    场景：AI 第 N 次识别时屏幕已停留在目标页，但仍把当前步骤识别为
    「点击进入目标页」（沿用上一步标签），导致 op_N 与 op_(N+1) action
    高度相似（同一关键词+点击/进入）。例如：
      op_7: 点击 "Display Size" 选项，进入显示尺寸设置页面
      op_8: 点击"Display Size"设置选项，进入显示大小设置页面，页面展示...
    实际录制只点了一次 Display Size，op_8 应被视为 op_9（点击 OK）的
    误识别 → 仅保留 op_7。

    判定规则（保守，仅去 AI "同名但实际场景不同"的误识别，避免误删合法连续点击）：
      - 两步均为 tap/点击 操作；
      - 提取出的"点击目标"完全相同（去标点/空格后字符串相等）；
      - **且** 两步的 assertion 显著不同（前 8 个字符不同），表明屏幕已切换
        但 AI 仍沿用上一步标签 → 真实是误识别。如果 assertion 也完全相同，
        说明确实是合法的两次独立点击（如开关 toggle），保留。
      - 仅保留第一次。

    :param steps: 原始步骤列表
    :returns: 去重后的步骤列表（深拷贝，不就地修改入参）
    """
    if len(steps) < 2:
        return [dict(s) for s in steps]

    点击动词 = ("点击", "tap", "click", "Tap", "Click")
    result: list[dict] = []
    for step in steps:
        if not result:
            result.append(dict(step))
            continue
        prev = result[-1]
        prev_act = (prev.get("action") or "").strip()
        curr_act = (step.get("action") or "").strip()
        # 都必须是点击操作才进入去重判定
        prev_is_tap = any(v in prev_act for v in 点击动词)
        curr_is_tap = any(v in curr_act for v in 点击动词)
        if prev_is_tap and curr_is_tap:
            prev_target = _extract_tap_target_normalized(prev_act)
            curr_target = _extract_tap_target_normalized(curr_act)
            if prev_target and curr_target and prev_target == curr_target:
                # 二次校验：assertion 必须显著不同才算"AI同名误识别"。
                # 如果 assertion 也相同/相似，说明是合法的连续两次点击同一目标
                # （如开关 toggle / 测试 fixture），保留两步。
                prev_assertion = (prev.get("assertion") or "").strip()
                curr_assertion = (step.get("assertion") or "").strip()
                prev_prefix = prev_assertion[:8]
                curr_prefix = curr_assertion[:8]
                if prev_prefix and curr_prefix and prev_prefix != curr_prefix:
                    # 同目标但 assertion 显著不同 → AI 误识别 → 跳过当前
                    continue
        result.append(dict(step))
    return result


def _extract_tap_target_normalized(action: str) -> str:
    """从点击 action 提取归一化的目标元素名（去引号/空格/大小写）。

    用于 dedupe_consecutive_taps 比较两步是否点同一元素。
    """
    # 优先取引号内内容
    for pat in (r"「([^」]+)」", r"“([^”]+)”", r'"([^"]+)"', r"'([^']+)'"):
        m = re.search(pat, action)
        if m and m.group(1).strip():
            return m.group(1).strip().replace(" ", "").lower()
    # 退化为「点击/click/tap」之后的核心短语
    target = action
    for verb in ("点击", "click", "tap", "Click", "Tap"):
        if verb in target:
            target = target.split(verb, 1)[1]
            break
    target = target.strip(' 　"\'"”「』')
    # 不在空格处截断，避免"Display Size"被截成"Display"
    for stop in ("选项", "按钮", "进入", "，", ",", "、", "（", "("):
        if stop in target:
            target = target.split(stop)[0].strip()
            break
    return target.replace(" ", "").lower()


def merge_consecutive_swipes(
    steps: list[dict], case_name: str = ""
) -> list[dict]:
    """合并连续重复的滑动步骤为单步「滑动查找XXX」（方案B-步骤1）。

    合并规则：
      1. 检测连续 3+ 个相同方向滑动（action 含"向上滑动"/"向下滑动"等）
      2. 合并为 1 步，action 改为「滑动查找...」，保留最后一步的 assertion
      3. timeout 累加（保证总时长不变）
      4. 非连续或<3次不合并

    :param steps: 原始步骤列表
    :param case_name: 用例名（用于生成合并后的 action 描述）
    :returns: 合并后的步骤列表
    """
    if len(steps) < 3:
        return steps

    result: list[dict] = []
    i = 0
    while i < len(steps):
        curr = steps[i]
        curr_action = (curr.get("action") or "").strip()

        # 【修复BUG】如果是点击步骤,直接添加,不参与合并
        if "点击" in curr_action or "tap" in curr_action.lower() or "click" in curr_action.lower():
            result.append(curr)
            i += 1
            continue

        # 检测是否为滑动操作（关键词：「滑动」且含方向）
        # 对 action 做空格规范化，避免 AI 偶发返回「滑 动」时漏识别。
        if "滑动" not in curr_action.replace(" ", "").replace("　", ""):
            result.append(curr)
            i += 1
            continue

        # 向前扫描连续相同滑动
        consecutive_count = 1
        j = i + 1
        while j < len(steps):
            next_action = (steps[j].get("action") or "").strip()
            # 精确匹配：去除尾部说明后比较核心部分（「向上滑动」部分必须一致）
            if _extract_swipe_direction(next_action) == _extract_swipe_direction(curr_action):
                consecutive_count += 1
                j += 1
            else:
                break

        # 如果连续次数 >= 3，执行合并
        if consecutive_count >= 3:
            last_step = steps[j - 1]  # 最后一步（含目标 assertion）
            total_timeout = sum(
                steps[k].get("timeout", 90) for k in range(i, j)
            )

            # 提取目标描述：优先取"紧随其后的点击步骤"的目标名(术语天然一致),
            # 因为连续滑动就是为了找到下一步要点击的元素。降级到 assertion 提取。
            target_desc = _extract_target_from_next_tap(steps, j)
            if not target_desc:
                target_desc = _extract_target_from_assertion(
                    last_step.get("assertion") or "", case_name
                )

            # 生成更自然的 action / assertion（对齐老AI风格，避免畸形引号）
            merged_action = f"向上滑动浏览选项，找到「{target_desc}」"
            simplified_assertion = f"「{target_desc}」选项已显示在屏幕上"

            merged_step = {
                "action": merged_action,
                "assertion": simplified_assertion,
                "timeout": total_timeout,
            }
            # 保留最后一步的其他字段（如 status）
            if "status" in last_step:
                merged_step["status"] = last_step["status"]

            result.append(merged_step)
            i = j  # 跳过已合并的步骤
        else:
            result.append(curr)
            i += 1

    return result


def _extract_swipe_direction(action: str) -> str:
    """提取滑动方向核心部分（如「向上滑动」）。

    对action做空格规范化后再匹配。AI偶发返回「向 上 滑 动」（每字间夹空格），
    若不归一化会导致连续滑动合并失败（详见 cases.yaml op_4 案例）。
    """
    normalized = action.replace(" ", "").replace("　", "")
    for direction in ["向上滑动", "向下滑动", "向左滑动", "向右滑动"]:
        if direction in normalized:
            return direction
    return action  # 非标准滑动，返回全文


def _extract_target_from_next_tap(steps: list[dict], tap_idx: int) -> str:
    """从"连续滑动后的点击步骤"提取目标元素名，保证滑动查找与点击术语一致。

    连续向上/下滑动通常是为了找到紧随其后要点击的目标元素（如「Display Size」）。
    直接复用该点击步的元素名，可避免滑动步用中文「显示大小」、点击步用英文
    「Display Size」的术语不一致问题。

    提取优先级：
      1. 点击 action 中引号内的内容（「」/""/''/""）
      2. 「点击/click/tap」与「选项/按钮/进入」之间的核心短语
    若 tap_idx 越界、该步非点击、或提取失败 → 返回空串（由调用方降级到 assertion）。

    :param steps: 完整步骤列表
    :param tap_idx: 连续滑动结束后的下一步下标（预期为点击步）
    :returns: 目标元素名（≤20字）或空串
    """
    if tap_idx >= len(steps):
        return ""
    action = (steps[tap_idx].get("action") or "").strip()
    # 必须是点击步才取（滑动/其他动作不取）
    if not ("点击" in action or "tap" in action.lower() or "click" in action.lower()):
        return ""

    # 优先级1：引号内内容（最干净）
    for pat in (r"「([^」]+)」", r"“([^”]+)”", r'"([^"]+)"', r"'([^']+)'"):
        m = re.search(pat, action)
        if m and m.group(1).strip():
            return m.group(1).strip()[:20]

    # 优先级2：「点击/click/tap」之后、「选项/按钮/进入/，」之前的核心短语
    target = action
    for verb in ("点击", "click", "tap", "Click", "Tap"):
        if verb in target:
            target = target.split(verb, 1)[1]
            break
    target = target.strip(' 　"\'"”「』')
    # 截断到第一个结构性词/标点之前(注意:不在此处用空格切，
    # 否则会把"Display Size"截成"Display")
    for stop in ("选项", "按钮", "进入", "，", ",", "、", "（", "("):
        if stop in target:
            target = target.split(stop)[0].strip()
            break
    target = target.strip(' 　,，。、"\'"”「」')
    return target[:20] if target else ""


def _extract_target_from_assertion(assertion: str, case_name: str) -> str:
    """从 assertion 或 case_name 提取查找目标描述。

    提取优先级：
      1. 引号内的内容（支持中文「」“”、英文""''），取第一个引号对
      2. 「显示/展示/出现/找到」等关键词后的核心短语（清理噪声）
      3. 降级到 case_name 前缀
    """
    import re

    # 优先级1：提取第一个引号对内的内容（最干净、最可靠）
    # 支持：中文「」、中文""、英文 "" 和 ''
    quote_patterns = [
        r"「([^」]+)」",      # 中文方括号
        r"“([^”]+)”",        # 中文双引号
        r'"([^"]+)"',        # 英文双引号
        r"'([^']+)'",        # 英文单引号
    ]
    for pat in quote_patterns:
        m = re.search(pat, assertion)
        if m:
            target = m.group(1).strip()
            if target:
                return target[:20]

    # 优先级2：从关键词后提取核心短语
    for keyword in ["显示出", "显示", "展示", "出现", "找到"]:
        if keyword in assertion:
            idx = assertion.index(keyword) + len(keyword)
            target = assertion[idx:].strip()
            if target:
                # 清理首尾噪声词与标点
                target = target.lstrip(' 　"\'"”「』')
                for noise in ["了", "成功", "页面", "界面", "分区", "选项"]:
                    target = target.replace(noise, "")
                target = target.strip(' 　,，。、"\'"”「」')
                # 截断到第一个分隔符（及/和/与/，）之前
                for sep in ["及", "和", "与", "，", ",", "、"]:
                    if sep in target:
                        target = target.split(sep)[0].strip()
                        break
                if target:
                    return target[:20]

    # 优先级3：降级到 case_name 前缀
    for prefix in ["显示大小", "设置", "测试"]:
        if prefix in case_name:
            return prefix

    return "目标选项"


def filter_noise_steps(
    steps: list[dict], case_name: str = ""
) -> list[dict]:
    """过滤噪声步骤（方案B-步骤2）：录制时误操作的无关步骤。

    噪声判定规则（保守边界，避免误删导航类点击）：
      1. action 含「亮度/音量/截图/通知/下拉」噪声关键词，**且为非点击操作**
         （滑动/拖拽手势），且 case_name 不含该关键词 → 噪声。
         排除点击：进入「Display & Brightness」「亮度调节」入口的 tap 是合法导航，
         不应被吞。
      2. action 含「返回」「退出」但非最后一步 → 可能是误操作。

    :param steps: 原始步骤列表
    :param case_name: 用例名（用于判断是否相关）
    :returns: 过滤后的步骤列表
    """
    噪声关键词 = {"亮度", "音量", "截图", "通知", "下拉"}
    # 点击/导航类动词：命中即视为合法导航步，不参与噪声判定
    点击动词 = ("点击", "tap", "click", "Tap", "Click", "选择", "打开", "进入")
    result: list[dict] = []

    for i, step in enumerate(steps):
        action = (step.get("action") or "").strip()

        # 规则1：action 含噪声关键词 + 非点击操作 + case_name 不含 → 噪声
        if any(kw in action for kw in 噪声关键词):
            is_tap_action = any(verb in action for verb in 点击动词)
            if not is_tap_action and not any(kw in case_name for kw in 噪声关键词):
                # 噪声步骤（手势误触亮度/音量条等），跳过
                continue

        # 规则2：中途的「返回」「退出」（非最后一步）→ 可能噪声
        if i < len(steps) - 1:  # 非最后一步
            if any(kw in action for kw in ["返回", "退出", "关闭"]):
                # 噪声步骤，跳过
                continue

        result.append(step)

    return result


def enhance_last_step_business_verification(
    steps: list[dict], case_name: str = ""
) -> list[dict]:
    """增强最后一步的业务验证（方案B-步骤6）：确保最后一步验证用例的核心业务目标。

    背景问题（参考 cases_old.yaml vs cases.yaml 对比分析）：
      - 老AI推导最后一步："在设置界面下方的导航条位置进行向上滑动回到桌面" → "桌面图标和字体都变小"
      - 新版本最后一步："在桌面应用列表向上滑动" → "应用列表向上滚动..."
      - 问题：新版本丢失了业务目标验证（超小模式是否生效）

    核心原则：
      1. 识别"回桌面"意图：最后一步的 action 含"回桌面/返回桌面/导航条/底部上滑"
      2. 业务目标追踪：从 case_name 提取核心业务目标（如"超小模式/显示大小/深色模式"）
      3. 重写 assertion：从"操作过程描述"改为"业务结果验证"

    :param steps: 原始步骤列表
    :param case_name: 用例名（提取业务目标）
    :returns: 最后一步增强后的步骤列表
    """
    if not steps or len(steps) == 0:
        return steps

    result = [dict(s) for s in steps]  # 深拷贝，不修改原列表
    last_step = result[-1]
    last_action = (last_step.get("action") or "").strip()
    last_assertion = (last_step.get("assertion") or "").strip()

    # 判定1：是否为"回桌面"或"最后滑动"终结性动作(2026-06-22扩展)
    回桌面关键词 = {
        "回桌面", "返回桌面", "回到桌面", "返回主屏", "回主屏幕",
        "导航条", "底部上滑", "屏幕底部向上", "从底部向上滑动",
        "@adb:home"  # 直通指令也需要业务验证
    }
    is_return_home = any(kw in last_action for kw in 回桌面关键词)
    
    # 扩展判定: 最后一步是滑动 + case_name含业务目标 → 也需要业务验证
    # 场景: 设置类用例最后滑动回桌面但AI识别为"app drawer滑动"
    is_last_swipe = any(kw in last_action for kw in ["滑动", "swipe", "滚动"])
    has_business_goal = bool(_extract_business_goal(case_name, steps))

    # 判定2：assertion 是否已经是业务验证（组合关键词判断 - 方案A）
    # 必须同时包含"目标对象"和"效果变化"才算业务验证,避免误判
    业务验证模式 = [
        # (目标对象, 必须同时包含的效果词)
        ("图标", ["变小", "变大", "缩小", "放大", "样式", "尺寸"]),
        ("字体", ["变小", "变大", "缩小", "放大", "尺寸"]),
        ("布局", ["变化", "调整", "切换", "改变"]),
        ("显示", ["变化", "调整", "模式", "切换", "改变"]),
    ]
    
    # 单独出现即为业务验证的明确关键词
    明确业务关键词 = {
        "超小模式", "mini mode", "迷你模式", "显示大小", "display size",
        "字体大小", "font size", "缩放", "zoom",
        "深色模式", "dark mode", "浅色模式", "light mode", "主题", "theme",
        "壁纸", "wallpaper", "动态效果", "动画",
        "自动亮度", "护眼模式", "夜间模式", "省电模式", "飞行模式",
        "蓝牙", "wifi", "定位", "位置", "数据流量",
    }

    # 检查组合模式（目标 + 效果）
    已有业务验证 = False
    for 目标, 效果词列表 in 业务验证模式:
        if 目标 in last_assertion:
            if any(效果 in last_assertion for 效果 in 效果词列表):
                已有业务验证 = True
                break
    
    # 或者包含明确业务关键词
    if not 已有业务验证:
        已有业务验证 = any(kw in last_assertion for kw in 明确业务关键词)

    # 触发条件: (回桌面 OR 最后滑动+有业务目标) AND 未有业务验证
    should_enhance = (is_return_home or (is_last_swipe and has_business_goal)) and not 已有业务验证
    
    if not should_enhance:
        return result

    # 提取业务目标（从 case_name 或前序步骤的关键操作）
    business_goal = _extract_business_goal(case_name, steps)
    
    if business_goal:
        # 重写 assertion 为业务验证
        enhanced_assertion = f"桌面显示已应用{business_goal}效果，相关UI元素（图标/字体/布局）已按预期变化"
        result[-1]["assertion"] = enhanced_assertion
        # 同时改写 action：当 AI 把"回桌面验证"误识别为 app drawer 滑动等场景时，
        # 改用 @adb:home 直通指令(由 runner 绕开大模型直接执行 home 键)，避免误执行。
        # 仅在 is_last_swipe + has_business_goal 触发分支重写;is_return_home 已是
        # 准确语义,保持原样。
        if is_last_swipe and has_business_goal and not is_return_home:
            result[-1]["action"] = "@adb:home"
            # 调整 timeout 到 @adb 直通指令的标准值(15s,见 STEP_TIMEOUT_ADB)
            result[-1]["timeout"] = STEP_TIMEOUT_ADB

    return result


def _extract_business_goal(case_name: str, steps: list[dict]) -> str:
    """从用例名和步骤序列提取核心业务目标。

    优先级：
      1. case_name 直接命中业务目标关键词
      2. 步骤中的"开启/启用/切换"动作后的目标
      3. 降级：返回空串（不强行修改）

    :returns: 业务目标描述（如"超小模式"/"深色主题"），空串表示未识别
    """
    # 业务目标关键词映射（原始词 → 标准描述）
    目标映射 = {
        # 显示模式
        "超小模式": "超小模式",
        "mini mode": "超小模式",
        "迷你模式": "超小模式",
        "显示大小": "显示大小调整",
        "display size": "显示大小调整",
        "字体大小": "字体大小调整",
        # 主题外观
        "深色模式": "深色模式",
        "dark mode": "深色模式",
        "浅色模式": "浅色模式",
        "light mode": "浅色模式",
        "壁纸": "壁纸设置",
        "主题": "主题设置",
        # 功能开关
        "自动亮度": "自动亮度",
        "护眼模式": "护眼模式",
        "夜间模式": "夜间模式",
        "省电模式": "省电模式",
        "飞行模式": "飞行模式",
    }

    # 1. 从 case_name 提取（大小写不敏感）
    case_lower = case_name.lower()
    for keyword, standard_name in 目标映射.items():
        if keyword.lower() in case_lower:
            return standard_name

    # 2. 从步骤中"开启/启用/选择"动作提取
    开启动作关键词 = {"开启", "启用", "选择", "切换", "打开", "确定", "确认"}
    for step in steps:
        action = (step.get("action") or "").strip()
        action_lower = action.lower()
        
        # 检查是否为开启动作
        if any(kw in action for kw in 开启动作关键词):
            # 在该 action 中查找业务目标
            for keyword, standard_name in 目标映射.items():
                if keyword.lower() in action_lower:
                    return standard_name

    # 3. 降级：未识别，返回空串
    return ""


# ----------------------------------------------------------------------------
# 生成阶段「点击 → 弹确认对话框 → 点确定」两步合并（消除 agent 越过中间态假负）
# ----------------------------------------------------------------------------
# 背景（真机实测，超小模式用例）：exec_mode==agent 时走 PhoneAgent.run 自治多步，
# agent 拿到「点击 Mini Mode」指令后会一口气把弹出的确认对话框、点「确定」都做完
# （agent_steps=2）。但用例把「点 Mini Mode → 断言弹出对话框」和「点确定 → 断言选中」
# 拆成两个独立 step 各配中间态断言；等第一步结束截图做断言时，对话框已被 agent 关掉，
# 断言「弹出对话框」必然 FAIL —— 这是假负（功能其实成功）。
# 治本：把这一对「点击目标 + 瞬态确认态断言」与随后的「点确定/OK 确认」两步合并为
# 一步，action 兼容性描述为「点击X，如弹出确认对话框则点击确定」，assertion 取最终态。
# 保守优先：只做相邻两步一对一合并，命中任一保守边界即不合并、原样保留（宁漏勿错）。

# prev 点击类动词（不区分大小写；@adb 直通步单独在 ADB_PASSTHROUGH_CMDS 判定排除）。
_DIALOG_TAP_VERBS: tuple[str, ...] = ("点击", "tap", "click", "选择")

# prev.assertion 命中「瞬态确认态」关键词（任一即认为该步只验证一个会被 agent
# 顺手关掉的临时对话框 / 预览态）。
_DIALOG_TRANSIENT_KEYWORDS: tuple[str, ...] = (
    "对话框", "弹出", "确认框", "弹窗", "预览", "dialog", "确认对话",
)

# curr.action 命中「确认动作」关键词（任一即认为 curr 是「点确定/OK 确认」这一步）。
_DIALOG_CONFIRM_KEYWORDS: tuple[str, ...] = ("确定", "确认", "ok")

# curr.action 若含以下「新导航 / 新页面」动词，说明 curr 不是单纯确认（可能还带新
# 跳转），命中即不合并（保守边界）。
_DIALOG_CONFIRM_NAV_GUARDS: tuple[str, ...] = ("返回", "进入", "打开", "滑动")


def _extract_tap_target_display(action: str) -> str:
    """从点击 action 提取「展示用」目标名（保留大小写，仅取第一个引号对内容）。

    与 :func:`_extract_tap_target_normalized`（归一化去空格小写、用于比较）不同，
    本函数用于拼接合并后的可读 action，故保留原样。取不到引号目标时返回空串，由
    调用方降级为「直接沿用 prev.action 全文 + 确认从句」。
    """
    for pat in (r"「([^」]+)」", r"“([^”]+)”", r'"([^"]+)"', r"'([^']+)'"):
        m = re.search(pat, action or "")
        if m and m.group(1).strip():
            return m.group(1).strip()
    return ""


def _is_dialog_confirm_pair(prev: dict, curr: dict) -> bool:
    """判断相邻两步 (prev, curr) 是否为「点击→弹确认框 / 点确定确认」可合并对。

    同时满足才返回 True（保守优先，任一不满足即不合并）：
      1. prev / curr 都不是 @adb 直通指令；
      2. prev.action 为点击类操作（含点击/tap/click/选择）；
      3. prev.assertion 命中瞬态确认态关键词（对话框/弹出/预览等）；
      4. curr.action 命中确认动作关键词（确定/确认/OK）；
      5. curr.action 不含新导航/新页面动词（返回/进入/打开/滑动）。
    """
    prev_action = (prev.get("action") or "").strip()
    curr_action = (curr.get("action") or "").strip()
    prev_assertion = (prev.get("assertion") or "").strip()
    if not prev_action or not curr_action:
        return False
    # 1) @adb 直通步不参与合并（物理指令由 runner 直接执行，无自治多步越界问题）。
    if prev_action in ADB_PASSTHROUGH_CMDS or curr_action in ADB_PASSTHROUGH_CMDS:
        return False
    # 2) prev 必须是点击类操作。
    prev_lower = prev_action.lower()
    if not any(v.lower() in prev_lower for v in _DIALOG_TAP_VERBS):
        return False
    # 3) prev.assertion 必须含瞬态确认态关键词。
    prev_assert_lower = prev_assertion.lower()
    if not any(kw.lower() in prev_assert_lower for kw in _DIALOG_TRANSIENT_KEYWORDS):
        return False
    # 4) curr 必须是确认动作。
    curr_lower = curr_action.lower()
    if not any(kw in curr_lower for kw in _DIALOG_CONFIRM_KEYWORDS):
        return False
    # 5) curr 不得含新导航/新页面动词（否则 curr 非单纯确认，保守不合并）。
    if any(nav in curr_action for nav in _DIALOG_CONFIRM_NAV_GUARDS):
        return False
    return True


def merge_dialog_confirm_steps(steps: list[dict], case_name: str = "") -> list[dict]:
    """合并「点击目标→弹确认对话框」+「点确定/OK 确认」两步为一步（agent 假负治本）。

    仅对相邻两步做一对一合并，命中 :func:`_is_dialog_confirm_pair` 才合并：
      - action：改写为兼容性描述「点击X，如弹出确认对话框则点击「确定」（OK）确认」，
        X 取自 prev.action 引号内目标名；取不到则沿用 prev.action 全文再拼确认从句
        （保证 action 非空）；
      - assertion：取 curr.assertion（最终态断言，如「选项变为选中状态」）；curr.assertion
        为空时保留 prev.assertion；
      - timeout：两步 timeout 之和（保证总预算不变）；
      - 其它字段：以 prev 为基底保留（status/idempotent/replay_ratio 等），仅覆盖
        action/assertion/timeout。

    保守边界（宁漏勿错，命中即不合并、原样保留两步）：
      - 只做相邻两步一对一合并，合并结果不再参与后续链式合并（不吞三步以上）；
      - prev 或 curr 任一为 @adb 直通指令 → 不合并；
      - curr.action 除确认语义外还含新导航/新页面动词（返回/进入/打开/滑动）→ 不合并。

    深拷贝入参、不就地修改；空列表 / 单步安全返回。

    :param steps: :func:`_build_yaml_steps` 产出的 YAML step dict 列表。
    :param case_name: 用例名（当前仅用于日志/未来扩展，判定不依赖它）。
    :returns: 合并后的新 step 列表（原列表与其元素不被修改）。
    """
    if len(steps) < 2:
        return [dict(s) for s in steps]

    result: list[dict] = []
    i = 0
    n = len(steps)
    while i < n:
        if i + 1 < n and _is_dialog_confirm_pair(steps[i], steps[i + 1]):
            prev = steps[i]
            curr = steps[i + 1]
            merged = dict(prev)  # 以 prev 为基底，保留 status/idempotent/replay_ratio 等
            prev_action = (prev.get("action") or "").strip()
            target = _extract_tap_target_display(prev_action)
            if target:
                merged_action = f"点击「{target}」，如弹出确认对话框则点击「确定」（OK）确认"
            else:
                base = prev_action.rstrip("，,。 、")
                merged_action = (
                    f"{base}，如弹出确认对话框则点击「确定」（OK）确认"
                    if base
                    else "点击目标，如弹出确认对话框则点击「确定」（OK）确认"
                )
            merged["action"] = merged_action
            curr_assertion = (curr.get("assertion") or "").strip()
            prev_assertion = (prev.get("assertion") or "").strip()
            merged["assertion"] = curr_assertion if curr_assertion else prev_assertion
            merged["timeout"] = (
                prev.get("timeout", STEP_TIMEOUT_GESTURE)
                + curr.get("timeout", STEP_TIMEOUT_GESTURE)
            )
            result.append(merged)
            i += 2  # 跳过被合并的两步，合并结果不再参与链式合并（保守）
        else:
            result.append(dict(steps[i]))
            i += 1
    return result


def apply_transient_panel_rule(steps: list[dict], case_name: str = "") -> list[dict]:
    """瞬态面板（音量等）确定性后处理：注入物理键入口 + 面板内步骤标 pending_review。

    命中音量类关键词时：
      1. 若序列首步不是对应 @adb 入口指令，则在最前注入（如 @adb:volume_up），
         补上录制抓不到的物理键入口；
      2. 其余非 @adb 手势步标 ``status=pending_review``，断言追加瞬态提示（幂等，
         重复调用不会叠加提示），明确交研发确认。
    未命中时原样返回（深拷贝，不影响其它用例 / 不就地修改入参）。

    :param steps: :func:`_build_yaml_steps` 产出的 YAML step dict 列表。
    :param case_name: 用例名（参与关键词命中）。
    :returns: 处理后的新 step 列表（原列表与其元素不被修改）。
    """
    if not steps:
        return list(steps)
    entry_cmd = _match_transient_panel_entry(case_name, steps)
    if entry_cmd is None:
        return [dict(s) for s in steps]

    new_steps = [dict(s) for s in steps]

    # 1) 入口注入（首步已是该入口则不重复注入，保证幂等）。
    first_action = str(new_steps[0].get("action", "")).strip()
    if first_action != entry_cmd:
        new_steps.insert(0, {
            "action": entry_cmd,
            "assertion": _TRANSIENT_PANEL_ENTRY_ASSERTION,
            "timeout": STEP_TIMEOUT_ADB,
        })

    # 2) 面板内非 @adb 手势步标 pending_review + 追加提示（幂等）。
    for s in new_steps:
        if str(s.get("action", "")).strip() in ADB_PASSTHROUGH_CMDS:
            continue
        s["status"] = PENDING_REVIEW
        assertion = str(s.get("assertion", ""))
        if _TRANSIENT_PANEL_REVIEW_HINT not in assertion:
            s["assertion"] = assertion + _TRANSIENT_PANEL_REVIEW_HINT
    return new_steps


# Run_Dir 关键文件清单（缺任一即视为缺文件 → 退出码 3，R6.1）。
_REQUIRED_RUN_DIR_FILES = ("operation_sequences.json", "fingerprints.json")
_REQUIRED_RUN_DIR_DIRS = ("screenshots",)


# ============================================================================
# 自定义异常（仅 CLI 内部用于映射退出码）
# ============================================================================


class ClientInitError(Exception):
    """AI 客户端初始化失败（缺凭据 / openai 未安装 / 构造异常）→ 退出码 2。"""


# ============================================================================
# 参数解析
# ============================================================================


def parse_args(argv: list[str]) -> argparse.Namespace:
    """构造 argparse 入口并解析参数。

    位置参数 ``run_dirs``（≥1 个），可选 ``--model`` / ``--base-url`` /
    ``--module`` / ``--name`` / ``--priority`` / ``--output`` / ``--merge``。
    凭据从环境变量 ``AUTOGLM_API_KEY`` / ``AUTOGLM_BASE_URL`` 读取（不作为
    命令行参数，避免泄漏）。
    """
    parser = argparse.ArgumentParser(
        prog="record_to_yaml.py",
        description="真机录制产物 → 多模态 AI 视觉反推 → 合规 cases.yaml（Vision_Inferencer）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "环境变量：\n"
            "  AUTOGLM_API_KEY   OpenAI 兼容 API Key（必填）\n"
            "  AUTOGLM_BASE_URL  API base_url，默认智谱 BigModel\n\n"
            "退出码：0=成功 1=校验失败(保留YAML) 2=客户端/参数错误 3=run_dir缺文件"
        ),
    )
    parser.add_argument(
        "run_dirs",
        nargs="+",
        metavar="run-dir",
        help="单次录制产物目录（可传多个配合 --merge 做跨平台合并）",
    )
    parser.add_argument(
        "--model",
        default=DEFAULT_MODEL,
        help=f"多模态模型名，默认 {DEFAULT_MODEL}",
    )
    parser.add_argument(
        "--base-url",
        dest="base_url",
        default=None,
        help="OpenAI 兼容 API base_url（缺省取 AUTOGLM_BASE_URL 或智谱默认）",
    )
    parser.add_argument(
        "--module",
        default=None,
        help="责任模块（对齐明细表「责任模块」，如 app-launcher），用于回填字段与默认输出路径",
    )
    parser.add_argument(
        "--name",
        default=None,
        help="用例名称，缺省取 run-dir 目录名",
    )
    parser.add_argument(
        "--priority",
        default=None,
        help="优先级 P0/P1/P2（决定 level；缺省 P2→L2）",
    )
    parser.add_argument(
        "--output",
        default=None,
        help="输出 YAML 路径，缺省落在录制 run-dir 自身目录下：<run-dir>/cases.yaml",
    )
    parser.add_argument(
        "--merge",
        action="store_true",
        help="多 run-dir 跨平台合并为 platform_branches（合并编排由任务 5.1 完善）",
    )
    return parser.parse_args(argv)


# ============================================================================
# Run_Dir 校验 / 加载
# ============================================================================


def check_run_dir(run_dir: Path) -> Optional[str]:
    """校验 Run_Dir 是否存在且含关键文件；缺失返回错误信息，正常返回 None（R6.1）。"""
    if not run_dir.exists():
        return f"run_dir 不存在: {run_dir}"
    if not run_dir.is_dir():
        return f"run_dir 不是目录: {run_dir}"
    missing: list[str] = []
    for fname in _REQUIRED_RUN_DIR_FILES:
        if not (run_dir / fname).is_file():
            missing.append(fname)
    for dname in _REQUIRED_RUN_DIR_DIRS:
        if not (run_dir / dname).is_dir():
            missing.append(f"{dname}/")
    if missing:
        return f"run_dir 缺关键文件: {run_dir} 缺少 {', '.join(missing)}"
    return None


def load_operations(run_dir: Path) -> list[dict]:
    """加载 operation_sequences.json 的操作列表（供 build_case_yaml 使用）。

    兼容两种结构：顶层为 list[op]，或顶层 dict 含 ``operations`` 键。
    """
    raw = json.loads((run_dir / "operation_sequences.json").read_text(encoding="utf-8"))
    if isinstance(raw, dict):
        sequences = raw.get("operation_sequences")
        if isinstance(sequences, list) and sequences:
            ops = sequences[0].get("operations", [])
        else:
            ops = raw.get("operations", raw.get("ops", []))
    else:
        ops = raw
    return list(ops) if isinstance(ops, list) else []


def load_fingerprint(run_dir: Path) -> EnvironmentFingerprint:
    """加载 fingerprints.json 第一条指纹 → :class:`EnvironmentFingerprint`（R5.2/5.4）。

    兼容结构：顶层 dict 含 ``fingerprints`` 列表（record_case 落盘格式），或顶层
    直接为 list[dict]。缺失 / 损坏时返回全 ``unknown`` 指纹，不抛（合并仍可继续）。
    """
    fp_path = run_dir / "fingerprints.json"
    if not fp_path.is_file():
        return EnvironmentFingerprint()
    try:
        raw = json.loads(fp_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return EnvironmentFingerprint()
    if isinstance(raw, dict):
        fps = raw.get("fingerprints", [])
    else:
        fps = raw
    if not isinstance(fps, list) or not fps:
        return EnvironmentFingerprint()
    d = fps[0] if isinstance(fps[0], dict) else {}
    return EnvironmentFingerprint(
        brand_os=d.get("brand_os", "unknown") or "unknown",
        brand=d.get("brand", "unknown") or "unknown",
        chip=d.get("chip", "unknown") or "unknown",
        resolution=d.get("resolution", "unknown") or "unknown",
        serial=d.get("serial", "unknown") or "unknown",
    )


def _deserialize_operation(d: dict) -> Operation:
    """JSON op dict → :class:`Operation`（供 VariantMerger 对齐 / default_branch 选取）。

    枚举字段（op_type / direction）按 value 还原；坐标元组从 list 还原。未知
    op_type 退回 ``TAP``、未知方向退回 ``None``，不抛（合并鲁棒）。
    """
    op_type_val = d.get("op_type")
    try:
        op_type = OpType(op_type_val)
    except ValueError:
        op_type = OpType.TAP
    direction = None
    dv = d.get("direction")
    if dv:
        try:
            direction = Direction(dv)
        except ValueError:
            direction = None
    start = tuple(d["start"]) if d.get("start") else None
    end = tuple(d["end"]) if d.get("end") else None
    bounds = tuple(d["bounds"]) if d.get("bounds") else None
    return Operation(
        op_type=op_type,
        x=d.get("x", -1),
        y=d.get("y", -1),
        start=start,
        end=end,
        direction=direction,
        timestamp=d.get("timestamp", 0.0) or 0.0,
        label=d.get("label"),
        label_source=d.get("label_source", "none") or "none",
        bounds=bounds,
        adb_cmd=d.get("adb_cmd"),
        screenshot=d.get("screenshot"),
    )


def load_operation_sequence(run_dir: Path) -> OperationSequence:
    """加载 operation_sequences.json 第一条序列 → :class:`OperationSequence`。

    供 :class:`VariantMerger` 复用其对齐键（操作序号 + op_type + 坐标区域）与
    default_branch 选取逻辑（R5.2）。其 ``steps`` 在合并后会被各平台 AI 文案覆盖
    （不归一化，R5.3），故此处操作明细仅用于 merger 内部对齐 / 默认分支评分。
    """
    ops = load_operations(run_dir)
    operations = [_deserialize_operation(o) for o in ops if isinstance(o, dict)]
    fp = load_fingerprint(run_dir)
    return OperationSequence(operations=operations, fingerprint=fp)


# ============================================================================
# AI 客户端构造（复用 generate_cases 的 OpenAI 风格）
# ============================================================================


def build_client(args: argparse.Namespace):
    """从环境变量读凭据并构造 OpenAI 兼容客户端；失败抛 :class:`ClientInitError`。

    读取凭据前先调用 :func:`generate_cases._load_env` 加载 ``.env``（cwd 的 .env +
    工程根 .env，``override=False`` 不覆盖已存在的真实环境变量），使「在 .env 里
    填 AUTOGLM_API_KEY 即可直接跑」与 SOP 一致，无需每次在终端 export。
    """
    _load_env()
    if OpenAI is None:
        raise ClientInitError("openai 包未安装，无法构造多模态 AI 客户端（pip install openai）")
    api_key = os.environ.get("AUTOGLM_API_KEY", "").strip()
    if not api_key:
        raise ClientInitError("未设置环境变量 AUTOGLM_API_KEY，无法调用多模态 AI")
    base_url = args.base_url or os.environ.get("AUTOGLM_BASE_URL") or DEFAULT_BASE_URL
    try:
        return OpenAI(api_key=api_key, base_url=base_url)
    except Exception as exc:  # noqa: BLE001
        raise ClientInitError(f"AI 客户端初始化失败: {sanitize_error(exc)}") from exc


# ============================================================================
# build_case_yaml —— 完整字段映射实现（任务 3.2）
# ============================================================================


def _step_action_text(step) -> tuple[str, str]:
    """从 AIStepResult 取 (action, assertion) 文本，兼容 dataclass / dict。"""
    if isinstance(step, dict):
        return str(step.get("action", "")), str(step.get("assertion", ""))
    return str(getattr(step, "action", "")), str(getattr(step, "assertion", ""))


# ----------------------------------------------------------------------------
# 坐标优先回放（A′ 归一化比例坐标，replay_ratio）—— 小目标 tap 步专用
# ----------------------------------------------------------------------------
# 「选第N个并列小目标」（色块 / 形状 / 缩略图 / 配色样式）这类 tap 步，执行端 agent
# 估小目标坐标极不稳（常点到画笔按钮 / 点飞回桌面）。对这类步写入归一化比例坐标
# replay_ratio=[录制x/录制宽, 录制y/录制高]（分辨率无关），runner 回放时坐标优先直接
# adb tap、断言未过再视觉兜底（详见 models.TestStep.replay_ratio / runner._run_replay_tap）。
# 导航 / 滑动 / 开关步不写（仍走视觉），避免坐标漂移误点。

# 「第N个 / 从左数」序号定位（命中即判小目标）——这是"选第N个并列小目标"最精确的信号。
_NTH_TARGET_RE = re.compile(r"(从左数|从右数|左数第|右数第|第\s*[0-9一二三四五六七八九十两]+\s*个)")

# 真·并列小目标网格名词（配合在 action 文本中独立命中）。只保留强信号词，避免
# "颜色/样式/风格"等描述性词出现在导航/开关/按钮步的文案里造成误判。
_SMALL_TARGET_KEYWORDS: tuple[str, ...] = ("色块", "缩略图")


def _is_small_target_tap(action: str, assertion: str = "") -> bool:
    """判断该 tap 步是否为"选第N个并列小目标"（需坐标优先回放）。

    只看 **action**（操作本身的描述），不看 assertion——assertion 常含"颜色/样式/
    风格"等描述性词，会把导航/开关/Apply 按钮等大目标误判为小目标。判定优先级：
      1. action 命中序号定位（从左数第N个 / 第N个）→ 是；
      2. action 命中真·小目标网格名词（色块 / 缩略图）→ 是；
      3. 否则不是（导航/滑动/开关/普通按钮步仍走视觉）。
    """
    text = action or ""
    if _NTH_TARGET_RE.search(text):
        return True
    return any(kw in text for kw in _SMALL_TARGET_KEYWORDS)


def _parse_resolution(resolution: str) -> Optional[tuple[int, int]]:
    """解析 "WxH"（如 "1208x2644"）→ (width, height)；不可解析返回 None。"""
    m = re.search(r"(\d+)\s*[xX*]\s*(\d+)", resolution or "")
    if not m:
        return None
    w, h = int(m.group(1)), int(m.group(2))
    if w <= 0 or h <= 0:
        return None
    return w, h


def _replay_ratio_for_op(op: Optional[dict], resolution: str) -> Optional[list[float]]:
    """从录制 tap 操作 + 录制分辨率算归一化比例坐标 ``[rx, ry]``（A′）。

    仅对有有效坐标的 ``tap`` 操作生效；非 tap / 无坐标 / 分辨率不可解析时返回 None。
    比例 = 录制坐标 ÷ 录制分辨率，clamp 到 [0,1]，保留 4 位小数（分辨率无关）。
    """
    if not isinstance(op, dict):
        return None
    if str(op.get("op_type", "")).lower() != "tap":
        return None
    dims = _parse_resolution(resolution)
    if dims is None:
        return None
    w, h = dims
    try:
        x = float(op.get("x", -1))
        y = float(op.get("y", -1))
    except (TypeError, ValueError):
        return None
    if x < 0 or y < 0:
        return None
    rx = round(min(max(x / w, 0.0), 1.0), 4)
    ry = round(min(max(y / h, 0.0), 1.0), 4)
    return [rx, ry]


def _build_yaml_steps(
    steps: list, ops: list[dict], resolution: str = "unknown"
) -> tuple[list[dict], list[dict]]:
    """把 AIStepResult 列表映射为 YAML step dict 列表 + 供 device 判定的原文 step 列表。

    - @adb 直通替换（R2.4）：命中关键词 → ``action`` 改为 ``@adb:`` 指令；
    - 失败步（``label_source=="none"``）对应 step 置 ``status: pending_review``；
    - device 判定（R4.4）须用 **AI 原文**（替换前），否则 ``@adb:reboot`` 会丢失
      「重启」关键词导致误判 ``any``（project-rules §7：单纯 reboot 仍 real_device_only）。

    :returns: ``(yaml_steps, device_probe_steps)``。
    """
    yaml_steps: list[dict] = []
    device_probe_steps: list[dict] = []

    for i, s in enumerate(steps):
        raw_action, raw_assertion = _step_action_text(s)
        op = ops[i] if i < len(ops) and isinstance(ops[i], dict) else None
        label_source = (
            s.get("label_source") if isinstance(s, dict) else getattr(s, "label_source", "ai")
        ) or "ai"

        # device 判定用 AI 原文（替换前），保留 reboot / rotate 等关键词。
        device_probe_steps.append({"action": raw_action, "assertion": raw_assertion})

        # @adb 直通替换（命中则改写 action，未命中保留 AI 原文）。
        adb_cmd = to_adb_passthrough(raw_action)
        action = adb_cmd if adb_cmd else raw_action
        if not (action or "").strip():
            # 防御：AI 原文为空时给坐标级兜底，保证 validate_suite「action 非空」。
            action = "点击屏幕坐标(0,0)"

        is_adb = action in ADB_PASSTHROUGH_CMDS
        assertion_text = (raw_assertion or "").strip() or "操作后界面应出现预期变化（待研发确认）"
        step: dict = {
            "action": action,
            "assertion": assertion_text,
            "timeout": STEP_TIMEOUT_ADB if is_adb else STEP_TIMEOUT_GESTURE,
        }
        # 开关/toggle 类步骤自动标步级幂等（idempotent: true）：断言里出现「开关」即判定
        # 为开关态核对步（如「Glow Effect 开关显示为灰色关闭态」）。这类"点击切换"动作
        # 强依赖点击前状态，录制态与回放态不一致时会被反向翻转；标幂等后 runner 在执行
        # 前先判目标态、已达成则跳过点击，避免误翻转。仅开关步开，导航/选择步不受影响。
        if not is_adb and "开关" in assertion_text:
            step["idempotent"] = True
        # 「选第N个并列小目标」（色块/形状/缩略图/配色样式）类 tap 步：写归一化比例坐标
        # replay_ratio（A′，分辨率无关）。runner 回放时坐标优先直接 adb tap、断言未过
        # 再视觉兜底——治执行端 agent 估小目标坐标极不稳、点飞破坏现场的问题。仅 tap 步
        # 且命中小目标关键词时写；@adb / 导航 / 滑动 / 开关步不写（仍走视觉）。
        if not is_adb and _is_small_target_tap(raw_action, raw_assertion):
            ratio = _replay_ratio_for_op(op, resolution)
            if ratio is not None:
                step["replay_ratio"] = ratio
        # 失败步（坐标级兜底）对应断言置 pending_review（R3.1 / 6.4）。
        if label_source == "none":
            step["status"] = PENDING_REVIEW
        yaml_steps.append(step)

    return yaml_steps, device_probe_steps


def build_case_yaml(
    args: argparse.Namespace,
    ops: list[dict],
    steps: list,
    resolution: str = "unknown",
) -> dict:
    """把反推 steps 拼装为合规 cases.yaml suite dict（完整字段映射，任务 3.2）。

    复用 record_case 既有 helper（禁止另起炉灶，project-rules §2/§5/§6/§7）：
      - ``YamlGenerator._generate_id``：生成 ``SF-YYYYMM-XXXXXX-NN`` 合规 id；
      - ``lookup_module_ownership``：按明细表回填 responsibility_field / dept_l2 / dept_l3；
      - ``priority_to_level``：P0/P1→L1、P2→L2 映射；
      - ``detect_device``：name + step 文本命中真机依赖关键词 → real_device_only。

    本函数额外实现 @adb 直通替换（:func:`to_adb_passthrough`，R2.4）：AI 文案命中
    回桌面 / 返回 / 横竖屏旋转 / 重启等关键词时改写为 ``@adb:`` 指令（双引号由
    dump_yaml 阶段 ``_AdbQuotingDumper`` 处理）。

    :param args: 解析后的命令行参数（module / name / priority）。
    :param ops: ``operation_sequences.json`` 操作列表（保留参数，便于后续坐标兜底）。
    :param steps: :class:`vision_reverser.AIStepResult` 列表。
    :returns: 顶层含 ``suite`` 与 ``cases`` 的 dict（可交 dump_yaml / validate_suite）。
    """
    # ---- steps 映射 + @adb 替换 + device 判定原文 ----
    yaml_steps, device_probe_steps = _build_yaml_steps(steps, ops, resolution)
    if not yaml_steps:
        # 防御：空序列时给一个 pending_review 占位步骤，保证 validate_suite「steps≥1」。
        yaml_steps = [
            {
                "action": DEFAULT_TEARDOWN_ADB,
                "assertion": "录制未捕获到有效操作，请研发确认补录（待研发确认）",
                "timeout": STEP_TIMEOUT_ADB,
                "status": PENDING_REVIEW,
            }
        ]
        device_probe_steps = []

    # ---- 名称 / 模块 / 优先级 / level ----
    case_name = (args.name or "").strip() or Path(args.run_dirs[0]).name
    # ---- 瞬态面板确定性后处理（音量等 SystemUI Dialog）：注入物理键入口 +
    #      面板内手势步标 pending_review（详见 apply_transient_panel_rule）----
    yaml_steps = apply_transient_panel_rule(yaml_steps, case_name)
    # ---- 连续重复点击去重(2026-06-22新增):AI偶发把同一元素识别两次 ----
    yaml_steps = dedupe_consecutive_taps(yaml_steps)
    # ---- 连续滑动合并（方案B-步骤1）：连续3+次相同滑动 → 合并为「滑动查找XXX」----
    yaml_steps = merge_consecutive_swipes(yaml_steps, case_name)
    # ---- 噪声步骤过滤（方案B-步骤2）：删除录制时的误操作（亮度/音量/截图等）----
    yaml_steps = filter_noise_steps(yaml_steps, case_name)
    # ---- 最后一步业务验证增强（方案B-步骤6）：回桌面步骤自动补充业务目标验证----
    yaml_steps = enhance_last_step_business_verification(yaml_steps, case_name)
    # ---- 生成阶段「点击→弹确认框 / 点确定」两步合并（仅 agent 模式）----
    #      exec_mode==agent 时走自治多步，会一口气把确认框点掉、越过中间态断言致假负。
    #      先算 is_agent，命中则合并弹框确认步；再用同一 is_agent 结果写 exec_mode，
    #      避免顺序错乱 / 重复计算（replay 模式逐步停靠、不越中间态，故不合并）。
    is_agent = detect_exploratory_pattern(yaml_steps, case_name)
    if is_agent:
        yaml_steps = merge_dialog_confirm_steps(yaml_steps, case_name)
    module = (args.module or "").strip()
    prio = (args.priority or DEFAULT_PRIORITY).strip().upper()
    level = priority_to_level(prio)

    # ---- 责任田 / 部门回填（project-rules §5，明细表为权威来源，不留「待填写」）----
    ownership = lookup_module_ownership(module)

    # ---- id 生成（复用 record_case._generate_id，SF-YYYYMM-XXXXXX-NN）----
    case_id = YamlGenerator()._generate_id(set())

    # ---- tags：["smoke", module, "auto-generated"]（design.md 字段映射表）----
    tags: list[str] = []
    seen: set[str] = set()
    for t in (_BASE_TAGS[0], module, _BASE_TAGS[1]):
        s = str(t).strip()
        if s and s not in seen:
            seen.add(s)
            tags.append(s)

    # ---- device 自动判定（用 AI 原文，§7：reboot/rotate 关键词不因 @adb 替换丢失）----
    device = detect_device(case_name, device_probe_steps)

    case: dict = {
        "id": case_id,
        "name": case_name,
        "module": module,
        "responsibility_field": ownership.responsibility_field,
        "dept_l3": ownership.dept_l3,
        "dept_l2": ownership.dept_l2,
        "level": level,
        "tags": tags,
        "smoke_eligible": True,
        "smoke_approved": False,
        "device": device,
        "priority": prio,
        "status": PENDING_REVIEW,
        # 录制反推用例默认 replay；探索式操作（连续重复滑动/关键词命中）自动改 agent。
        "exec_mode": "agent" if is_agent else "replay",
        # 幂等回放开关（默认关闭）。幂等前置检查对 toggle/单选项有用，但会误判导航类
        # 步骤（看到目标页入口按钮就以为"已在目标页"）从而错跳导航导致连锁失败，
        # 故默认关。确有 toggle 残留态需求时，手动把对应用例改为 true（详见 runner._precheck_idempotent）。
        "idempotent_replay": False,
        "steps": yaml_steps,
        # case 级 teardown 默认归位（project-rules §6）。
        "teardown": [{"action": DEFAULT_TEARDOWN_ADB, "timeout": STEP_TIMEOUT_ADB}],
    }
    return {"suite": {"name": case_name}, "cases": [case]}


# ============================================================================
# build_case_yaml_with_branches —— 跨平台合并（VariantMerger 串联，任务 5.1）
# ============================================================================


def _merge_tags(module: str) -> list[str]:
    """构造合并用例 tags：["smoke", module, "auto-generated"]（去空去重保序）。"""
    tags: list[str] = []
    seen: set[str] = set()
    for t in (_BASE_TAGS[0], module, _BASE_TAGS[1]):
        s = str(t).strip()
        if s and s not in seen:
            seen.add(s)
            tags.append(s)
    return tags


def build_case_yaml_with_branches(
    args: argparse.Namespace,
    per_run: "list[tuple[EnvironmentFingerprint, OperationSequence, list[dict], list]]",
) -> dict:
    """多平台录制 → 单一用例的 ``platform_branches`` suite dict（方案 B，R5.1~5.5）。

    复用既有组件（禁止另起炉灶，project-rules / R7.2）：
      - :class:`record_case.VariantMerger`：把各 ``(fingerprint, OperationSequence)``
        对齐为 ``PlatformBranch`` 列表 + 选取 ``default_branch``（同 brand_os 去重、
        后录覆盖告警）；
      - :meth:`record_case.YamlGenerator.build_case`：复用其 ``platform_branches`` +
        ``recorded_on`` 产出能力 + id / tags / 责任田回填 / 顶层 steps 选取；
      - :func:`_build_yaml_steps`：把各平台 AIStepResult 映射为 YAML step（含 @adb
        直通替换 + pending_review），各分支保留本平台 AI 文案 **不归一化**（R5.3）。

    串联方式：先用 merger 完成「对齐 + 默认分支选取」（其分支 steps 由 Operation
    序列产出），随后把每个分支的 ``steps`` 覆盖为该平台 AI 反推产出的 step（AI 文案
    入分支），从而既复用 merger 的对齐逻辑、又保留各平台语义化 AI 文案。

    :param args: 命令行参数（module / name / priority）。
    :param per_run: 每个 run-dir 的 ``(fingerprint, OperationSequence, ops, steps)``，
        其中 ``steps`` 为该平台 :class:`vision_reverser.AIStepResult` 列表。
    :returns: 顶层含 ``suite`` 与 ``cases`` 的 dict（含单一用例 + platform_branches）。
    """
    case_name = (args.name or "").strip() or Path(args.run_dirs[0]).name
    module = (args.module or "").strip()
    prio = (args.priority or DEFAULT_PRIORITY).strip().upper()

    # 1) 各平台 AIStepResult → YAML step（保留本平台 AI 文案不归一化，R5.3）。  
    #    按 brand_os(label) 归集；同 label 多次录制后录覆盖先录（与 merger 一致）。
    ai_steps_by_label: dict[str, list[dict]] = {}
    probe_steps_by_label: dict[str, list[dict]] = {}
    for fp, _seq, ops, steps in per_run:
        label = (fp.brand_os if fp is not None else "") or "unknown"
        resolution = (getattr(fp, "resolution", "unknown") if fp is not None else "unknown") or "unknown"
        yaml_steps, probe_steps = _build_yaml_steps(steps, ops, resolution)
        # 瞬态面板确定性后处理（与单 run-dir 路径一致；各平台分支独立应用）。
        yaml_steps = apply_transient_panel_rule(yaml_steps, case_name)
        # 连续重复点击去重（与单 run-dir 路径一致；2026-06-22）。
        yaml_steps = dedupe_consecutive_taps(yaml_steps)
        # 连续滑动合并（与单 run-dir 路径一致；方案B-步骤1）。
        yaml_steps = merge_consecutive_swipes(yaml_steps, case_name)
        # 噪声步骤过滤（方案B-步骤2）。
        yaml_steps = filter_noise_steps(yaml_steps, case_name)
        # 最后一步业务验证增强（方案B-步骤6）。
        yaml_steps = enhance_last_step_business_verification(yaml_steps, case_name)
        ai_steps_by_label[label] = yaml_steps
        probe_steps_by_label[label] = probe_steps

    # 2) 复用 VariantMerger 完成对齐 + default_branch 选取（R5.2）。
    merger = VariantMerger()
    sequences = [(fp, seq) for fp, seq, _ops, _steps in per_run]
    branches, default_label = merger.merge(sequences)

    # 3) 把每个分支 steps 覆盖为该平台 AI 文案 step（AI 文案入分支，R5.3）。
    for branch in branches:
        if branch.label in ai_steps_by_label:
            branch.steps = ai_steps_by_label[branch.label]

    fp_list = [fp for fp, _seq, _ops, _steps in per_run]

    # 4) 复用 build_case 产出 platform_branches + recorded_on + 字段回填（R5.4）。
    case = YamlGenerator().build_case(
        branches,
        default_label,
        fp_list,
        module,
        name=case_name,
        priority=prio,
        tags=_merge_tags(module),
    )
    # 录制反推用例默认 replay；探索式（连续重复滑动/关键词）自动改 agent（R5.2）。
    # 用 main_steps（主分支 steps，已完成 @adb 替换）做探索检测（与单平台版逻辑一致）。
    main_steps = case.get("steps") or []
    is_agent = detect_exploratory_pattern(main_steps, case_name)
    case["exec_mode"] = "agent" if is_agent else "replay"
    # agent 模式：主分支 + 各平台分支 steps 同样做「点击→弹确认框 / 点确定」两步合并
    #（与单 run-dir 路径逻辑一致）。agent 自治多步会一口气点掉确认框、越过中间态断言致假负，
    # 故合并为一步；replay 逐步停靠不越中间态，故不合并。
    if is_agent:
        if case.get("steps"):
            case["steps"] = merge_dialog_confirm_steps(case["steps"], case_name)
        for entry in case.get("platform_branches", []) or []:
            if entry.get("steps"):
                entry["steps"] = merge_dialog_confirm_steps(entry["steps"], case_name)
    # 幂等回放默认关闭（与单 run-dir 路径一致；会误跳导航步骤，按需手动改 true）。
    case["idempotent_replay"] = False

    # 5) recorded_on 增补「品牌」字段（R5.4：品牌/OS/芯片平台/分辨率/序列号齐全）。
    #    既有 _branches_to_yaml 的 recorded_on 为 {brand_os, chip, resolution, serial}，
    #    缺 brand；此处按 label/序号回填补齐 brand，并固定字段顺序便于研发核对。
    fp_by_label: dict[str, EnvironmentFingerprint] = {}
    for fp in fp_list:
        if fp is not None and getattr(fp, "brand_os", None):
            fp_by_label.setdefault(fp.brand_os, fp)
    branch_entries = case.get("platform_branches", []) or []
    for idx, entry in enumerate(branch_entries):
        if "recorded_on" not in entry:
            continue
        fp = fp_by_label.get(entry.get("label"))
        if fp is None and idx < len(fp_list):
            fp = fp_list[idx]
        if fp is not None:
            entry["recorded_on"] = {
                "brand": fp.brand,
                "brand_os": fp.brand_os,
                "chip": fp.chip,
                "resolution": fp.resolution,
                "serial": fp.serial,
            }

    # 6) device 判定用各平台 AI 原文（替换前），避免 @adb 替换丢失「重启」等关键词
    #    （project-rules §7）；跨平台合并取所有分支原文并集参与判定。
    all_probe_steps: list[dict] = []
    for probe in probe_steps_by_label.values():
        all_probe_steps.extend(probe)
    case["device"] = detect_device(case_name, all_probe_steps)

    return {"suite": {"name": case_name}, "cases": [case]}


def validate_yaml(out_path: Path) -> list[str]:
    """加载并校验生成的 cases.yaml，返回错误项列表（空列表=0 错误）。"""
    loader = TestCaseLoader()
    try:
        suite = loader.load_suite(str(out_path))
    except SuiteLoadError as exc:
        return [f"套件加载失败: {exc}"]
    return loader.validate_suite(suite)


def print_errors(out_path: Path, errors: list[str]) -> None:
    """把校验错误项打印到 stdout，并提示 cases.yaml 已保留供修正（R4.6）。"""
    print(f"❌ 校验失败（{len(errors)} 项错误）：{out_path}")
    for i, err in enumerate(errors, 1):
        print(f"  {i}. {err}")
    print(f"ℹ️  已保留 {out_path}，请修正后重跑校验。")


def print_assertion_lint(out_path: Path) -> None:
    """对反推产物做断言写法体检（只提示、不改退出码）。

    AI 反推出的断言常把看到的界面元素一股脑列进去（「显示A、B、C等」），
    这类断言在功能正常时也会被判否 —— 线上实测的假失败正是此类。
    退出码语义保持不变（只有 validate_suite 决定成败），避免打破既有 CI 约定。
    """
    try:
        from autoglm_test import assertion_lint
    except Exception:  # noqa: BLE001 - lint 不可用不该影响反推结果
        return
    report = assertion_lint.lint_yaml_file(out_path)
    if report.checked == 0 or report.ok:
        if report.checked:
            print(f"✅ {report.summary()}")
        return
    print("⚠️  断言写法体检（建议优化，不影响本次校验结论）：")
    for line in assertion_lint.format_report(report, limit=10).splitlines():
        print(f"   {line}")


# ============================================================================
# 默认输出路径
# ============================================================================


def default_output_path(args: argparse.Namespace, run_dir: Path) -> Path:
    """计算默认输出路径：不带 --output 时，产物落在**录制 run-dir 自身目录**下，
    即 ``<run-dir>/cases.yaml``（与 screenshots/ / ai_calls.json 放一起，自包含、
    跟着 run-dir 走，工具迁移也不依赖固定 smoke_cases 目录）。

    要落到模块仓库 ``smoke/cases.yaml`` 或 ``smoke_cases/<module>/`` 时，显式传
    ``--output <路径>`` 指定。
    """
    return run_dir / "cases.yaml"


# ============================================================================
# 主编排
# ============================================================================


def _fallback_retry_hint(steps, run_dir) -> str:
    """有坐标级降级步时，生成"建议重试 AI 反推"提示文案；无降级返回空串。

    降级（``label_source != "ai"``）多由限流(rate_limit)/超时(timeout)/模型偶发畸形
    JSON(json_parse_error) 等**瞬时**失败引起，对同一 run-dir 重跑反推（覆盖产物、无需
    重录）大概率即可恢复。提示里列出降级步序号与失败原因，便于研发判断。
    """
    degraded = [
        (i + 1, getattr(s, "failed_reason", None))
        for i, s in enumerate(steps)
        if getattr(s, "label_source", "") != "ai"
    ]
    if not degraded:
        return ""
    detail = "、".join(f"第{n}步({reason or '未知'})" for n, reason in degraded)
    return (
        f"  ⚠ {len(degraded)} 步为坐标级降级(pending_review)：{detail}\n"
        f"  ↻ 这些多为限流/超时/JSON 抖动等瞬时失败，建议直接对该 run-dir 重试 AI 反推"
        f"（覆盖产物、无需重录）：{run_dir}"
    )


def _orchestrate_single(args: argparse.Namespace, reverser: VisionAIReverser) -> int:
    """单 run-dir 反推编排：reverse → build_case_yaml → dump_yaml → validate_suite。"""
    run_dir = Path(args.run_dirs[0])
    steps, _ai_calls = reverser.reverse(run_dir)
    ops = load_operations(run_dir)
    fp = load_fingerprint(run_dir)
    case_yaml = build_case_yaml(args, ops, steps, resolution=fp.resolution)

    out_path = Path(args.output) if args.output else default_output_path(args, run_dir)
    YamlGenerator().dump_yaml(case_yaml, str(out_path))

    # 反推汇总：AI 成功 / 坐标级降级条数 + 详细日志位置（便于研发核对“是否真调了 AI”）。
    ai_ok = sum(1 for s in steps if getattr(s, "label_source", "") == "ai")
    fallback = len(steps) - ai_ok
    print(
        f"  AI 反推完成：{ai_ok}/{len(steps)} 步成功语义化"
        f"{('，' + str(fallback) + ' 步坐标级降级(pending_review)') if fallback else ''}。"
        f"调用明细见 {Path(run_dir) / 'ai_calls.json'}",
        flush=True,
    )
    # 有坐标级降级时，直接提示研发重试 AI 反推（限流/超时/JSON 抖动多为瞬时，重跑大概率恢复）。
    hint = _fallback_retry_hint(steps, run_dir)
    if hint:
        print(hint, flush=True)

    errors = validate_yaml(out_path)
    if errors:
        print_errors(out_path, errors)
        print_assertion_lint(out_path)
        return EXIT_VALIDATION_FAILED
    print(f"✅ 校验通过（0 错误）：{out_path.resolve()}")
    print_assertion_lint(out_path)
    return EXIT_OK


def _orchestrate_merge(args: argparse.Namespace, reverser: VisionAIReverser) -> int:
    """多 run-dir 跨平台合并编排（platform_branches，任务 5.1，R5.1~5.5）。

    流程：各 run-dir 独立 ``reverse`` → 收集 ``(fingerprint, OperationSequence,
    ops, AIStepResult[])`` → :func:`build_case_yaml_with_branches`（复用
    VariantMerger 对齐 + build_case 落盘 platform_branches/recorded_on）→ dump_yaml
    → validate_suite。退出码语义与单 run-dir 路径一致。
    """
    per_run: list[tuple] = []
    for rd in args.run_dirs:
        run_dir = Path(rd)
        steps, _ai_calls = reverser.reverse(run_dir)
        fp = load_fingerprint(run_dir)
        seq = load_operation_sequence(run_dir)
        ops = load_operations(run_dir)
        per_run.append((fp, seq, ops, steps))

    case_yaml = build_case_yaml_with_branches(args, per_run)

    out_path = (
        Path(args.output)
        if args.output
        else default_output_path(args, Path(args.run_dirs[0]))
    )
    YamlGenerator().dump_yaml(case_yaml, str(out_path))

    errors = validate_yaml(out_path)
    if errors:
        print_errors(out_path, errors)
        print_assertion_lint(out_path)
        return EXIT_VALIDATION_FAILED
    n_branches = len(case_yaml["cases"][0].get("platform_branches", []))
    print(f"✅ 跨平台合并校验通过（0 错误，platform_branches={n_branches}）：{out_path}")
    print_assertion_lint(out_path)
    return EXIT_OK


def main(argv: Optional[list[str]] = None) -> int:
    """CLI 主入口，返回进程退出码。"""
    argv = list(sys.argv[1:] if argv is None else argv)
    args = parse_args(argv)  # 参数错误 / --help 由 argparse 直接 sys.exit

    # 1) Run_Dir 校验（缺文件 → 退出码 3）。
    for rd in args.run_dirs:
        err = check_run_dir(Path(rd))
        if err:
            print(f"错误: {err}", file=sys.stderr)
            return EXIT_RUN_DIR_MISSING

    # 2) 构造 AI 客户端（凭据 / openai 缺失 → 退出码 2）。
    try:
        client = build_client(args)
    except ClientInitError as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return EXIT_CLIENT_OR_ARG_ERROR

    reverser = VisionAIReverser(client=client, model=args.model)

    # 3) 分流：单 run-dir / 多 run-dir 合并。
    if args.merge and len(args.run_dirs) >= 2:
        return _orchestrate_merge(args, reverser)
    return _orchestrate_single(args, reverser)


if __name__ == "__main__":
    sys.exit(main())
