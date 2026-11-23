"""AutoGLM 测试系统核心数据模型

定义测试用例、执行结果和配置相关的所有数据结构。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Any


class Priority(Enum):
    """用例优先级"""
    P0 = "P0"  # 冒烟级
    P1 = "P1"  # 核心功能
    P2 = "P2"  # 一般功能
    P3 = "P3"  # 边缘场景


class StepStatus(Enum):
    """步骤执行状态"""
    PASSED = "passed"
    FAILED = "failed"
    ERROR = "error"
    SKIPPED = "skipped"


class CaseStatus(Enum):
    """用例执行状态"""
    PASSED = "passed"
    FAILED = "failed"
    ERROR = "error"
    SKIPPED = "skipped"


@dataclass
class TestStep:
    __test__ = False
    """单个测试步骤"""
    action: str                          # 自然语言操作描述
    assertion: str | None = None         # 自然语言断言（可选）
    timeout: int = 60                    # 步骤超时（秒）
    screenshot_before: bool = False      # 执行前截图
    screenshot_after: bool = True        # 执行后截图
    # ---- 步级幂等开关（缺省 False）----
    # True 时：执行本步 action 前，先用 step.assertion 判断"目标态是否已成立"，
    #          已成立则跳过该 action（StepResult 标 SKIPPED），不成立才正常执行。
    #          专治 toggle 开关类（如 Glow Effect / Follow System Colors）——录制态与
    #          回放态不一致时，单纯"点击切换"会把开关反向翻转导致断言失败。
    #          只给开关/单选这类"目标态明确、可单帧判定"的步骤开，导航/选择步不要开
    #          （避免误判已达成而跳过真实操作）。与案级 idempotent_replay 取并集生效。
    idempotent: bool = False
    # ---- 坐标优先回放：A′ 归一化比例坐标（缺省 None 时仍走原视觉/agent 路径）----
    # 取值 [rx, ry]，rx = 录制点击 x / 录制屏宽、ry = 录制点击 y / 录制屏高，分辨率无关。
    # 专治"选第N个并列小目标"（色块/形状/缩略图等）——执行端 agent 估小目标坐标极不稳，
    # 点飞会破坏现场。回放策略「坐标优先 + 视觉兜底」：runner 先读当前设备 wm size 还原
    # 像素直接 adb tap（同机/同系列一次必中、不调 AI、换分辨率自动缩放、用例不用改）；
    # 仅当该步 assertion 未过，才退回让 agent 视觉补点一次。只给小目标 tap 步写入，
    # 导航/滑动/开关步不写（仍走视觉，避免坐标漂移误点）。
    replay_ratio: list[float] | None = None
    # ---- 滑动坐标优先回放：归一化比例坐标（swipe 版，缺省 None 时走视觉/agent 路径）----
    # 取值 [rx1, ry1, rx2, ry2] 或 [rx1, ry1, rx2, ry2, duration_ms]，各坐标为
    # 录制坐标 / 屏幕尺寸的归一化比例，分辨率无关。
    # 专治"从屏幕边缘触发侧边栏/手势导航"等 swipe 操作——agent 无法精确复现录制时的
    # 起始点（尤其是从边缘 px 出发）。runner 读当前设备 wm size 还原像素后直接
    # adb swipe，断言未过再视觉兜底一次（与 replay_ratio 策略对称）。
    replay_swipe: list[float] | None = None
    # ---- 坐标落点校验锚点（配合 replay_ratio / replay_swipe 使用，缺省 None 时不校验）----
    # 取值 `text=<文案>` 或 `id=<resource-id 后缀>`，如 `text=Classic` / `id=seekBar`。
    # **为什么需要它**：比例坐标只做到「分辨率无关」，做不到「布局无关」。实测 Launcher
    # 图标风格页的风格行会随「当前选中项」整体平移 0.182（相邻项间距仅 0.212，等于错开
    # 一整格）——同一个写死的比例，在选中 Classic 时点中 Colorful、在选中 Drak 时却点到
    # More（跳主题商店）。换宽高比/DPI 的机型同理会飘。
# **策略「坐标优先 + 控件树校验 + 有界自愈」**：runner 执行前 dump 一次控件树定位锚点，
    #   · 比例点已落在锚点控件内 → 就按用例写的坐标点（零改动、最快路径）；
    #   · 落在控件外、且位移在限内 → 自愈到锚点控件的真实中心并 warn
    #     （换机型/列表平移时自动纠正）；
    #   · 位移超限 → **拒绝自愈**、沿用用例坐标（位移过大更可能是匹配到同名的无关控件，
    #     跳过去点比不自愈更糟。见 runner._ANCHOR_HEAL_MAX_DIST_RATIO 的实测依据）；
    #   · 锚点控件不存在 / dump 失败 → 跳过校验、沿用用例坐标。
    # **锚点永远只是"尝试改进"，绝不制造新的失败**：最差退回"没有锚点校验"的老行为，
    # 再由断言判定 → 判否时照常走 AI 视觉兜底。早先实现是"找不到就抛错让该步 ERROR"，
    # 那会跳过视觉兜底、把框架最重要的容错能力关掉，已改掉。
    # 同名控件（如桌面编辑态下 text=Settings 同时命中桌面应用图标与编辑栏入口）
    # 靠「取离用例坐标最近的候选」消歧 —— 取第一个命中会点开设置 app。
    # 对 replay_swipe：另外把 y 强制取锚点控件的中心 y、x 夹到控件横向范围内 ——
    # 滑块这类控件的 x 是边距撑满的（比例稳定），y 才是随整页纵向布局漂移的那一维。
    replay_anchor: str | None = None
    # ---- 可选步骤契约（缺省 None，旧 YAML/构造调用保持原行为）----
    action_type: str | None = None
    action_params: dict[str, Any] = field(default_factory=dict)
    assertion_type: str | None = None
    assertion_params: dict[str, Any] = field(default_factory=dict)


@dataclass
class PlatformBranch:
    """平台分支（方案 B）：同一逻辑用例在某品牌/平台的差异步骤序列。

    与 record_case.py 的 PlatformBranch 语义一致（label / match / steps）。
    由 loader 在解析含 platform_branches 的用例时填充；执行端 runner 按当前
    设备指纹选取匹配分支执行。
    """
    label: str                                       # 品牌/平台标识，如 HIOS / XOS
    match: dict = field(default_factory=dict)        # 匹配条件，如 {"brand_os": "HIOS", "chip": "any"}
    steps: list[TestStep] = field(default_factory=list)  # 该分支的步骤序列
    skip: bool = False
    skip_reason: str = "当前设备不支持此平台分支"


@dataclass
class TestCase:
    __test__ = False
    """测试用例"""
    id: str
    name: str
    steps: list[TestStep]
    module: str = ""                     # 所属模块
    # ---- 归属与追溯（**执行行为完全不受影响**，只为下游消费）----
    # responsibility_field（责任田）：YAML Schema 的必填字段，取值以「仓库、目录明细表」为准。
    #   **缺陷自动提单插件靠它定特性树兜底节点** —— 它为空时提单插件只能记 pending、
    #   一张单也提不出来（不做模糊兜底：把不相关缺陷堆到同一特性下比不提更坏）。
    #   曾经 loader 直接丢掉这个字段，于是提单的兜底层实际是死的，故显式建模。
    responsibility_field: str = ""
    # feature_code：Jira 特性树编码（如 LOCAL-0390 / SF-YYYYMM-XXXXXX）。
    #   **用例 id 不是特性编码**（它是"当月+随机 6 位"占位符，实测按 id 查特性树命中率
    #   仅 8% 且其中 25% 撞号），所以要研发显式写明这一条对应哪个特性节点。
    #   非必填：缺省时提单插件退到「按责任田兜底」，只是特性粒度粗一层。
    #   ⚠ 加载期**绝不去打 Jira 接口校验它** —— 那会把执行框架和 Jira 的可用性绑死。
    feature_code: str = ""
    priority: Priority = Priority.P1
    tags: list[str] = field(default_factory=list)
    timeout: int = 300                   # 用例超时（秒）
    setup: list[TestStep] = field(default_factory=list)
    teardown: list[TestStep] = field(default_factory=list)
    # ---- 方案 B 平台分支扩展（可选，缺省时与单平台普通用例行为完全一致）----
    platform_branches: list[PlatformBranch] = field(default_factory=list)  # 空 = 单平台普通用例
    default_branch: str | None = None    # 无匹配分支时的降级分支 label
    # ---- 执行模式（录制反推用例逐步回放，缺省 agent 即既有自治模式）----  
    # "agent"  : 每步把 action 当高层任务交 PhoneAgent.run 自治多步执行（默认，向后兼容）。
    # "replay" : 录制类用例逐步回放——每步只让 agent 看当前屏执行一个原子动作（PhoneAgent.step）
    #            就交回 runner，不自行多步/不提前 finish，避免越权破坏录制步骤序列。
    exec_mode: str = "agent"
    # ---- 幂等回放开关（解决"用例已执行过/残留态导致 toggle 翻车"问题）----
    # True 时：执行每个主步骤的 action 前，先用 step.assertion 判断"目标态是否已成立"，
    #          已成立则跳过该 action（StepResult 标 SKIPPED），不成立才正常执行。
    #          适用于 toggle 开关、单选项、导航等已达目标态时重复操作会出错/无意义的场景。
    #          代价是每个有断言的步骤多一次视觉断言调用。缺省 False 时行为与既有完全一致。
    idempotent_replay: bool = False
    # ---- 灰度阶段（决定"失败能否拦门禁"，不影响如何执行）----
    # "shadow"      : 执行但失败不拦 MR（默认，新用例合入即此态，避免自身抖动拦住研发）
    # "enforcing"   : 失败拦 MR（连续 10 次有效样本、稳定率 ≥98% 后由数据驱动晋级）
    # "quarantined" : 执行但失败不拦、且不计入稳定率（抖动超阈值自动降级 / 研发手动隔离）
    # 与 smoke_approved 是不同维度：后者是"内容评审过了"，本字段是"运行时可信度够不够"。
    # runner 不读此字段（执行行为完全不受影响），只由上层（插件/门禁）决定结果怎么用。
    gate_stage: str = "shadow"
    # ---- 前置门（可选，缺省 [] 时行为与既有完全一致）----
    # "这条用例在当前设备上该不该跑"的判定步骤，**不满足则该用例判 SKIPPED**。
    #
    # 与 setup 的区别就是失败语义，这是它存在的全部理由：
    #   setup        失败 → CaseStatus.ERROR → 上层归成 platform_failure → status=manual（待人工复核）
    #   precondition 失败 → CaseStatus.SKIPPED → 不算失败、不拦门禁、不进有效验证率
    #
    # 典型用法：某市场 / 某形态 / 某分支才跑的用例，如
    #   precondition:
    #   - action: '@adb:shell m=$(getprop ro.tran.sw.market); [ "$m" = "op" ]'
    #     timeout: 15
    # 非 OP 市场的机器上这条命令退出码非 0，该用例记 skipped —— 那是正常分支，
    # 不该被记成"平台有问题、需人工复核"，否则每轮冒烟都在制造噪音。
    #
    # 执行时机在 setup **之前**：条件都不成立，归位/授权这些准备动作没必要做。
    precondition: list[TestStep] = field(default_factory=list)
    # ---- SPD 特性门控（可选）----
    # 填 SPD 四级特性编码；多项为 AND。框架在任何 UI 操作前动态查询当前机型：
    # 全部明确支持才执行，明确不支持记 SKIPPED，查询/认证/设备事实异常记 ERROR。
    # SPD 原始响应仅在进程内存中使用，不进入 TestCase、报告或落盘缓存。
    required_spd_features: list[str] = field(default_factory=list)


@dataclass
class TestSuite:
    __test__ = False
    """测试套件"""
    name: str
    cases: list[TestCase]
    description: str = ""
    # ---- 套件级适用性门（可选，缺省为空时行为与既有完全一致）----
    # 判"这整套用例在当前设备上**该不该跑**"，与 TestCase.precondition 语义对称：
    #   precondition 失败 → 全部用例 SKIPPED，skip_reason **不带** `DEVICE_NOT_READY:` 前缀
    #                       → 插件侧归成正常跳过（不计入"未有效验证"）
    #   setup        失败 → 全部用例 SKIPPED，skip_reason **带** `DEVICE_NOT_READY:` 前缀
    #                       → 插件侧归成 platform_failure（环境问题、需人看设备）
    #
    # **为什么必须分开**（2026-09-28 实测教训）：TranSettings 套件把"首选语言必须是英文"
    # 写在 setup 里，挂测机是 en-US 而门槛锁了 en-rGB，12 条全被判死，skip_reason 是
    # `DEVICE_NOT_READY: 套件 setup 失败` → 看板上归成环境问题、计入未有效验证。
    # 可设备是好的（同份诊断 ready=True / DEVICE_READY），只是这套用例不适用于该机器。
    # 归错因的代价是：真正的设备问题被这类"不适用"淹没，而"套件为什么没跑"要翻日志才知道。
    #
    # 用法：把只读的适用性判断（语言/市场/形态/机型能力）放这里，
    # setup 只留真正会改变设备状态的环境准备（回桌面、拉起被测应用）。
    precondition: list[TestStep] = field(default_factory=list)
    setup: list[TestStep] = field(default_factory=list)
    teardown: list[TestStep] = field(default_factory=list)


@dataclass
class Screenshot:
    """截图信息"""
    path: str                            # 截图文件路径
    label: str                           # 截图标签
    timestamp: datetime                  # 截图时间戳
    base64_content: str = ""             # base64 编码内容


@dataclass
class AssertResult:
    """断言结果"""
    passed: bool
    assertion: str                       # 原始断言描述
    explanation: str                     # 模型对判断的解释
    confidence: float                    # 置信度 0.0-1.0
    screenshot_path: str | None = None

    @dataclass
    class Screenshot:
        """截图信息"""
        path: str                            # 截图文件路径
        label: str                           # 截图标签
        timestamp: datetime                  # 截图时间戳
        base64_content: str = ""             # base64 编码内容





@dataclass
class StepResult:
    """步骤执行结果"""
    step: TestStep
    status: StepStatus
    duration: float                      # 耗时（秒）
    agent_steps: int                     # PhoneAgent 执行的步数
    assert_result: AssertResult | None = None
    error_message: str | None = None
    screenshots: list[str] = field(default_factory=list)
    # ---- 诊断扩展（需求 16/18，缺省 None 时行为与既有完全一致）----
    # 截图质量诊断结果（ScreenshotDiagnosis.to_dict()）；仅在启用截图诊断时填充。
    screenshot_diagnosis: dict[str, Any] | None = None
    # 步骤级诊断分类（如 STEP_TIMEOUT_THREAD_ALIVE / STEP_TIMEOUT_THREAD_STOPPED）；
    # 超时清理后由 runner 填入，供报告下钻区分"线程已停"与"线程仍活"。
    diagnostic: dict[str, Any] | None = None
    # Optional contract metadata for downstream diagnostics/reporting.
    metadata: dict[str, Any] | None = None
    # Stable execution classification; defaults preserve legacy StepResult construction.
    action_kind: str | None = None
    assertion_kind: str | None = None
    executor: str | None = None
    judge: str | None = None
    fallback_used: bool = False
    # ---- Agent 执行旁路（Tap Guard / Early Stop，缺省值与旧构造兼容）----
    # 本步 Tap Guard 实际拦下的点击次数（不含预算耗尽后放行）；明细见 metadata["tap_guard"]。
    tap_guard_blocked: int = 0
    # 本步 Agent 是否因"目标态已满足"被提前结束；明细见 metadata["early_stop"]。
    early_stopped: bool = False


@dataclass
class CaseResult:
    """用例执行结果"""
    case: TestCase
    status: CaseStatus
    step_results: list[StepResult]
    duration: float
    started_at: datetime | None = None
    finished_at: datetime | None = None
    # 跳过原因（仅 status=SKIPPED 时非空）。
    # **必须有这个字段**：前置门不满足会产生成批的 skipped（如"非 OP 市场 11 条全跳"），
    # 报告里只显示 skipped 数字的话，研发看不出是"条件不成立"还是"框架没跑起来"。
    skip_reason: str = ""
    # Duplicate IDs remain unchanged; these fields identify the execution instance.
    duplicate_case_id: bool = False
    duplicate_occurrence: int | None = None
    # Crash/ANR 证据（完整 dict，含片段）；未采集或开关关闭时为 None。
    crash_evidence: dict[str, Any] | None = None
    # 用例级重试记录（每次重试一条）：retry_reason / 失败步索引 / 被放宽步骤与生效超时。
    # step_results 仍只保留最后一次尝试；这里供事后核对"为什么重试、重试时给了多少预算"。
    retry_records: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class SuiteResult:
    """套件执行结果"""
    suite: TestSuite
    case_results: list[CaseResult]
    duration: float
    total: int
    passed: int
    failed: int
    error: int
    skipped: int
    started_at: datetime | None = None
    finished_at: datetime | None = None
    # ---- 诊断产物落盘结果（需求 19，缺省 None 时行为与既有完全一致）----
    # 诊断产物相对路径（写入报告目录），供 JSON 报告引用。
    diagnostic_artifact_path: str | None = None
    # 诊断产物完整性哈希（SHA256）。
    diagnostic_artifact_hash: str | None = None
    # 诊断产物落盘/同步是否成功；False 时表示本次运行不应判为完全成功（需求 19.5/19.6）。
    diagnostic_artifact_ok: bool | None = None
    # 落盘/同步失败时的原因（脱敏，仅类型/摘要）。
    diagnostic_artifact_error: str | None = None


@dataclass
class RunnerConfig:
    """执行引擎配置"""
    model_config: Any = None                  # 模型配置（复用 Open-AutoGLM）
    agent_config: Any = None                  # Agent 配置
    device_id: str | None = None              # ADB 设备 ID
    output_dir: str = "test_results"          # 输出目录
    max_retries: int = 1                      # 失败重试次数
    stop_on_failure: bool = False             # 遇到失败是否停止
    parallel: bool = False                    # 是否并行执行（预留）
    tags_filter: list[str] | None = None      # 按标签过滤用例
    priority_filter: list[Priority] | None = None  # 按优先级过滤
    record_retention: str = "failed_only"     # 录屏保留策略: all / failed_only / none
    # ---- 诊断能力开关（需求 15/16/17/19，缺省关闭时行为与既有完全一致）----
    device_readiness_check: bool = False       # 执行套件前做设备就绪只读预检（需求 15）
    api_probe_enabled: bool = False            # 首个自然语言步骤前做模型 API 预检（需求 17）
    screenshot_diagnostics_enabled: bool = False  # 对每张步骤截图做质量诊断（需求 16）
    diagnostic_artifact_enabled: bool = False  # 落盘结构化诊断产物（需求 19）
    api_key: str | None = None                 # 模型 API 密钥（仅用于预检，绝不落盘）
    api_base_url: str | None = None            # 模型 API base_url（预检用）
    api_model_name: str | None = None          # 模型名（预检用）
    # ---- 步骤级超时重试（治「模型调用卡死」）----
    # 线上实测 60% 的失败是 agent_steps=0 + 精准撞满超时，即卡在首次模型调用。
    # 原先只有 case 级 max_retries，且**立即重整条重跑、无退避**，模型侧仍堵、二次必败
    # （实测总耗时 124s/133s/179s ≈ 2×60s 全部白等）。这里加步骤级退避重试：
    # 只重跑失败的那一步、给模型侧留恢复时间，并在重试前探活以避免硬等。
    step_timeout_retries: int = 1               # 步骤超时后的额外重试次数（0=关闭）
    step_retry_backoff: float = 5.0             # 首次重试前等待秒数（指数退避基准）
    step_retry_backoff_cap: float = 30.0        # 单次退避上限
    # 步骤级重试只治"卡在模型"：超时诊断里 Agent 已走 >= 该轮数（有进展、没收敛）时
    # 不做步骤级重试，直接按超时失败交给用例级重试（实测 90 条超时 step_count 中位 13，
    # 原地重跑同一步只是再耗满一次预算）。<=0 关闭该判断（恢复"超时一律步骤重试"）。
    progressed_timeout_min_steps: int = 2
    # 用例级重试且上一次失败是"有进展的步骤超时"时，只给超时的那一步临时放大预算的倍数
    # （其它步骤、用例总超时不变；放大值不超过用例剩余预算、不低于原值）。1.0 = 不放宽。
    progressed_timeout_retry_scale: float = 2.0
    # ---- 用例前归位（治「上一条用例残留界面」与「刷机开机后的引导弹窗」）----
    # 每条用例执行前先回桌面 + 清引导弹窗。放在框架层而非各用例 YAML 里，是为了
    # 覆盖存量用例（不用逐条改 cases.yaml），且前一条用例异常退出时它的 teardown
    # 未必执行到、设备可能停在任意界面，靠用例自己归位并不可靠。
    case_home_reset: bool = True
    # 归位时额外 force-stop「最近任务」里的后台应用（白名单/桌面除外）。
    # 只杀前台不够：teardown 回桌面后应用退到后台、task 栈停在子页面，下一条用例
    # 点图标/am start 会回到旧子页面。环境变量 AUTOGLM_CASE_CLEAR_RECENTS 可覆盖（0 关闭）。
    # 仅在 case_home_reset 开启时生效（它是归位流程的一部分）。
    case_clear_recents: bool = True
    # 归位时检查超小模式残留：`system display_density_mode=2` 就经 Settings「显示大小→标准模式」切回。
    # 超小模式用例中途失败或 teardown 点歪，会把设备留在超小模式（sw>600dp 被按大屏处理，
    # Settings 变双栏、back 退回桌面），后续用例整批假失败，且标记持久化、下一轮 run 仍中招。
    # 注意：超小模式不改 wm density，`wm density reset` 复位不了（真机实测）。
    # 环境变量 AUTOGLM_CASE_DISPLAY_RESET 可覆盖（0 关闭）。仅在 case_home_reset 开启时生效。
    case_display_reset: bool = True
    # 界面路径切不回标准模式时，是否「标记置 1 + 整机重启」兜底（约 45s）。**默认关闭**，
    # 理由同 freeze_guard_reboot：无人值守机器重启有丢 USB 链路的风险。
    # 环境变量 AUTOGLM_CASE_DISPLAY_RESET_REBOOT=1 可开启。
    case_display_reset_reboot: bool = False
    # 归位后检测设备是否卡死（无焦点窗口 + sleep token 未释放 + 已 Awake），命中则抓现场、
    # 先 sleep-wake（显式允许时再重启）恢复；恢复不了就把本套件剩余用例记 DEVICE_NOT_READY 并停跑。
    # 环境变量 AUTOGLM_FREEZE_GUARD 可覆盖（0 关闭）。仅在 case_home_reset 开启时生效。
    freeze_guard: bool = True
    # 卡死恢复是否允许整机重启，**默认关闭**：只抓现场 + sleep-wake，仍卡死就直接停跑本套件。
    # 显式 AUTOGLM_FREEZE_GUARD_REBOOT=1（或此处置 True）才重启。
    # 原因：X6766 044 实测 `adb reboot` 后手机约 50s 进桌面，但 USB 数据链路 16 分钟未重新
    # 枚举（拔插后立即恢复），挂测 PC 上无人值守时重启反而把设备彻底丢掉。
    freeze_guard_reboot: bool = False
    # ---- Agent 执行旁路与失败现场证据（环境变量优先，每步/每用例读取）----
    # Agent 点击前做控件树校验（近失点空 / 点错目标时拦下并回灌提示）。AUTOGLM_AGENT_TAP_GUARD 覆盖。
    agent_tap_guard: bool = True
    # Agent 每个动作后用本步断言只读探测，目标态已满足即结束本步。AUTOGLM_AGENT_EARLY_STOP 覆盖。
    agent_early_stop: bool = True
    # 用例结束后只读采集 crash/ANR 证据，被测包命中时改判 FAILED。AUTOGLM_CRASH_EVIDENCE 覆盖。
    crash_evidence: bool = True
