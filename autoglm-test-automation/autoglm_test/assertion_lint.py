"""断言写法 lint：在**生成期**拦住过度具体的断言，避免线上假失败。

真实案例（线上实测）：

    assertion: 成功进入系统设置主界面，显示网络、显示、电池等设置项列表
    → 判否 conf=0.9："当前界面是系统设置主界面，但显示的设置项列表中无'显示'和'电池'相关选项"

功能其实是好的（已进入设置主界面），只因断言要求「网络、显示、电池」三项同时可见、
而首屏滚动不到"电池"就被判失败。这类**假失败**污染稳定率、消耗研发排查时间，
而且发生在生成期就能避免 —— 所以把规则做成可执行检查，而不是写在文档里靠自觉。

设计取舍：
  - 只 **警告** 不阻断生成。断言写法是"更好/更差"而非"对/错"，硬拦会让研发绕过工具
    手写 YAML，反而失控。需要严格时用调用方的 --strict-assertions 转退出码。
  - 规则全部基于**可观测的表层特征**（并列项个数、字数、关键词），不做语义理解 ——
    lint 必须快、稳、可解释，误报要能一眼看出为什么。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from autoglm_test import cmd_assertion
from autoglm_test import luma_assertion

# ---- 规则阈值（可按需调，改动请同步 用例生成-详细设计.md）----
# 并列项个数上限：超过即认为一条断言塞了多个校验点
MAX_PARALLEL_ITEMS = 2
# 单条断言字数上限：越长条件越多，越容易因其中一项不满足而整条判否
MAX_ASSERTION_CHARS = 40
# "等"字前的枚举个数上限（「A、B等」已经是开放列举，容易要求滚动才可见的元素）
MAX_ITEMS_BEFORE_DENGLI = 1

# 规则码
RULE_TOO_MANY_PARALLEL = "too_many_parallel_items"
RULE_OPEN_ENUMERATION = "open_enumeration"
RULE_NEEDS_SCROLL = "needs_scroll"
RULE_TOO_LONG = "too_long"
RULE_UIAUTOMATOR_DUMP = "uiautomator_dump_in_assertion"
RULE_WINDOW_FOCUS = "window_focus_in_assertion"

# 断言里用窗口焦点判「当前在哪个页面/应用」
# （`dumpsys window | grep mCurrentFocus => contains XxxActivity` 那一类）。
# 与 uiautomator dump 同源的问题：把「用户看到了什么页面」偷换成
# 「系统认为哪个窗口有焦点」，绕开视觉裁判。两个具体危害：
#   ① **焦点在前台 ≠ 页面渲染正常**：Activity 白屏、内容加载失败、只出了个空壳，
#      焦点检查照样通过 → 假通过（13 号用例注释里已记过这个教训）；
#   ② 判据绑死 Activity 类名 / 包名，换品牌或重构类名即失效，
#      而失败信息只是一串窗口名，看的人无从判断页面到底哪里不对。
# 页面归属一律用 AI 自然语言断言（「页面标题为 Search Settings」
# 「已退出设置应用，当前是桌面」）。
_WINDOW_FOCUS_RE = re.compile(r"mCurrentFocus|mResumedActivity|mFocusedApp",
                              re.IGNORECASE)

# 断言里出现控件树 dump（`uiautomator dump` + grep/wc 那一类）。
# 为什么单独立一条规则、而不是当成普通 @adb: 断言放过：
#   它把「界面上看到什么」偷换成「控件树 XML 里能 grep 到什么」，等于绕开视觉裁判，
#   冒烟就不再验证"用户能看到的效果"了 —— 而这正是 AI 视觉冒烟的立身之本。
#   两个具体坑：
#   ① 控件树里有的节点未必真的画在屏幕上（被遮挡/透明/零尺寸照样出现在 dump 里），
#      也就是**能假通过**；
#   ② 计数式判据（`| wc -l => gt 8`）与界面语义没有对应关系，换机型/换语言即失效，
#      而且失败时报告只给出一个数字，看的人无从判断到底哪里不对。
# 界面语义一律交给 AI 视觉断言；确实要读系统状态就用 `settings get` /
# `dumpsys window | grep mCurrentFocus` 这类**不依赖控件树**的命令。
_UIAUTOMATOR_DUMP_RE = re.compile(r"uiautomator\s+dump", re.IGNORECASE)

SEVERITY_WARN = "warn"

# 并列分隔符：中文顿号/逗号 + 英文逗号（不含分号——分号常用于分隔完整子句而非并列项）
_SEPARATORS = "、，,"
_SEP_RE = re.compile(f"[{_SEPARATORS}]")

# 暗示"需要滚动/完整列表"的措辞：这类断言依赖首屏之外的内容，最易假失败
_SCROLL_HINT_WORDS = (
    "列表包含", "列表中包含", "列表显示", "均可见", "全部显示", "都显示",
    "完整显示", "依次显示", "各项", "所有选项", "所有设置项",
)

# 开放列举标记
_OPEN_ENUM_MARKERS = ("等设置项", "等选项", "等功能", "等入口", "等按钮", "等信息", "等内容", "等")


@dataclass
class LintIssue:
    """一条 lint 发现。"""

    rule: str
    message: str
    suggestion: str
    severity: str = SEVERITY_WARN
    case_id: str = ""
    step_index: int = -1        # 0-based；-1 表示非 steps（如 setup/teardown）
    field: str = "assertion"
    text: str = ""
    phase: str = ""
    branch_index: int | None = None
    branch_label: str = ""

    def describe(self) -> str:
        loc = self.case_id or "(未知用例)"
        if self.branch_index is not None:
            loc += f" platform_branches[{self.branch_index + 1}]({self.branch_label})"
        if self.step_index >= 0:
            loc = f"{loc} {self.phase or 'step'}[{self.step_index + 1}]"
        return f"[{self.rule}] {loc}: {self.message}\n    建议: {self.suggestion}\n    原文: {self.text}"


@dataclass
class LintReport:
    """一批断言的 lint 汇总。"""

    issues: list[LintIssue] = field(default_factory=list)
    checked: int = 0            # 实际检查过的断言条数

    @property
    def ok(self) -> bool:
        return not self.issues

    @property
    def affected_cases(self) -> list[str]:
        return sorted({i.case_id for i in self.issues if i.case_id})

    def counts_by_rule(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for issue in self.issues:
            counts[issue.rule] = counts.get(issue.rule, 0) + 1
        return counts

    def summary(self) -> str:
        if self.ok:
            return f"断言 lint 通过：检查 {self.checked} 条断言，无过度具体写法"
        parts = "、".join(
            f"{rule}×{n}" for rule, n in sorted(
                self.counts_by_rule().items(), key=lambda kv: (-kv[1], kv[0])
            )
        )
        return (
            f"断言 lint 发现 {len(self.issues)} 处可优化（检查 {self.checked} 条，"
            f"涉及 {len(self.affected_cases)} 条用例）：{parts}"
        )


def _split_parallel_items(text: str) -> list[str]:
    """按并列分隔符切分，返回非空片段。"""
    return [seg.strip() for seg in _SEP_RE.split(text) if seg.strip()]


def uses_uiautomator_dump(text: str | None) -> bool:
    """断言里是否出现 `uiautomator dump`（控件树 dump 类判据，本模块禁止）。"""
    return bool(_UIAUTOMATOR_DUMP_RE.search(str(text or "")))


def uses_window_focus(text: str | None) -> bool:
    """断言里是否用窗口焦点判页面归属（mCurrentFocus 等，本模块禁止）。"""
    return bool(_WINDOW_FOCUS_RE.search(str(text or "")))


def _strip_quoted(text: str) -> str:
    """去掉引号内的内容再数并列项。

    避免把 `显示"网络、蓝牙"入口` 这种**引号内的界面原文**当成多个校验点 ——
    引号通常是在引用界面上的一个具体文案，属于单个锚点。
    """
    return re.sub(r"[\"'“”‘’『』「」]([^\"'“”‘’『』「」]*)[\"'“”‘’『』「」]", "X", text)


def lint_assertion(
    text: str,
    *,
    case_id: str = "",
    step_index: int = -1,
    field_name: str = "assertion",
) -> list[LintIssue]:
    """检查单条断言，返回发现列表（无问题返回空列表）。

    命令断言（`@adb:` 开头，见 cmd_assertion.py）与亮度断言（`@luma:` 开头，见
    luma_assertion.py）直接跳过：本模块四条规则全是针对**视觉裁判**的
    （并列项多/开放列举/需滚动/过长 → 模型判否），这两类断言的判据是确定值、
    不存在假失败，套上来只会产生噪声 —— 一条
    `@adb:shell dumpsys window | grep mCurrentFocus => contains Launcher` 会被判 too_long，
    `@luma:0.05,0.13,0.95,0.36 => darker 15%` 的区域坐标逗号会被数成 4 个"并列校验点"，
    而它们恰恰是本模块推荐的改写方向。lint 一旦开始误报，研发就会整体忽略它的输出。

    **两个例外**（都属于"写法错误"而非"写法更差"，必须拦）：
      · 断言含 `uiautomator dump` → RULE_UIAUTOMATOR_DUMP（用控件树 grep 冒充界面判定）
      · 断言含 `mCurrentFocus` 等 → RULE_WINDOW_FOCUS（用窗口焦点冒充页面判定）
    两者都不跳过，直接报。原因分别见各自正则处的说明。
    """
    raw = str(text or "").strip()
    if not raw:
        return []
    # 控件树 dump 类断言要拦（见 _UIAUTOMATOR_DUMP_RE 处的说明）。
    # 这条检查必须放在下面 @adb:/@luma: 的整体跳过**之前**，否则永远命中不到。
    if uses_uiautomator_dump(raw):
        return [
            LintIssue(
                rule=RULE_UIAUTOMATOR_DUMP,
                message="断言用 uiautomator dump 读控件树来判定界面，绕开了 AI 视觉判断",
                suggestion=(
                    "界面语义改用自然语言断言交给视觉裁判（如「弹出选项列表，共四项」"
                    "「Text Color 一行右侧显示 White」）；"
                    "只有系统状态才用 @adb:，且改成不依赖界面的命令"
                    "（settings get / getprop）"
                ),
                case_id=case_id, step_index=step_index,
                field=field_name, text=raw,
            )
        ]
    if uses_window_focus(raw):
        return [
            LintIssue(
                rule=RULE_WINDOW_FOCUS,
                message="断言用窗口焦点（mCurrentFocus 等）判页面归属，绕开了 AI 视觉判断",
                suggestion=(
                    "页面归属改用自然语言断言交给视觉裁判（如「页面标题为 Search Settings」"
                    "「已退出设置应用，当前是桌面」）—— 焦点在前台不等于页面渲染正常，"
                    "白屏也会通过；只有系统状态才用 @adb:（settings get / getprop）"
                ),
                case_id=case_id, step_index=step_index,
                field=field_name, text=raw,
            )
        ]
    if cmd_assertion.is_cmd_assertion(raw) or luma_assertion.is_luma_assertion(raw):
        return []

    issues: list[LintIssue] = []
    stripped = _strip_quoted(raw)

    def _add(rule: str, message: str, suggestion: str) -> None:
        issues.append(
            LintIssue(
                rule=rule, message=message, suggestion=suggestion,
                case_id=case_id, step_index=step_index,
                field=field_name, text=raw,
            )
        )

    # 规则 1：并列项过多 —— 一条断言塞多个校验点，任一项不满足整条判否
    items = _split_parallel_items(stripped)
    if len(items) > MAX_PARALLEL_ITEMS:
        _add(
            RULE_TOO_MANY_PARALLEL,
            f"并列了 {len(items)} 个校验点（上限 {MAX_PARALLEL_ITEMS}），"
            "其中任一项不满足就会整条判否",
            "只保留**一个**最稳定的锚点（页面标题 / 唯一关键控件），"
            "其余校验点拆成独立步骤或删掉",
        )

    # 规则 2：开放列举（「A、B等」）—— "等"后面的内容不可枚举，模型无从判定
    for marker in _OPEN_ENUM_MARKERS:
        idx = stripped.find(marker)
        if idx < 0:
            continue
        before = stripped[:idx]
        enum_count = len(_split_parallel_items(before))
        if enum_count > MAX_ITEMS_BEFORE_DENGLI:
            _add(
                RULE_OPEN_ENUMERATION,
                f"用「…{marker}」做开放列举且前面已枚举 {enum_count} 项："
                "「等」的范围模型无从判定，且枚举项常需滚动才可见",
                "去掉「等」与多余枚举，改成断言单个必然可见的元素",
            )
        break

    # 规则 3：暗示需要滚动/完整列表 —— 依赖首屏之外的内容，最易假失败
    for word in _SCROLL_HINT_WORDS:
        if word in _positive_clauses(stripped):
            _add(
                RULE_NEEDS_SCROLL,
                f"含「{word}」，要求校验完整列表或多项同时可见；"
                "首屏滚动不到的元素会被判否（功能正常也失败）",
                "改成断言首屏必然可见的单个元素，或将明确需要的滚动操作独立成步骤",
            )
            break

    # 规则 4：过长 —— 长断言 = 多条件，且模型 explanation 也会更长、更易被截断
    if len(raw) > MAX_ASSERTION_CHARS:
        _add(
            RULE_TOO_LONG,
            f"长度 {len(raw)} 字超过 {MAX_ASSERTION_CHARS} 字：条件越多越容易假失败",
            f"精简到 {MAX_ASSERTION_CHARS} 字内，只描述一个可稳定观测的结果",
        )

    return issues


def iter_case_steps(case: dict):
    """Yield stable locations for every authored case step."""
    for phase in ("precondition", "setup", "steps", "teardown"):
        for index, step in enumerate(case.get(phase) or []):
            if isinstance(step, dict):
                yield phase, None, "", index, step
    for branch_index, branch in enumerate(case.get("platform_branches") or []):
        if isinstance(branch, dict):
            for index, step in enumerate(branch.get("steps") or []):
                if isinstance(step, dict):
                    yield "steps", branch_index, str(branch.get("label") or ""), index, step


def _positive_clauses(text: str) -> str:
    # Scope negation to a clause, not the entire instruction.
    clauses = re.split(r"[，,。；;\n]|然后|并且|但是|但|并(?=点击|返回|重启)", text)
    return "；".join(c for c in clauses if not re.search(
        r"不要|无需|不必|不得|禁止|不能|不可|未|没有|不应|不需|勿|don't|do not|without", c, re.I))


def lint_step_action(step: dict, *, case_id="", step_index=-1) -> list[LintIssue]:
    from autoglm_test.step_contract import infer_action_type

    action = str(step.get("action") or "")
    assertion = str(step.get("assertion") or "")
    positive = _positive_clauses(action)
    kind = step.get("action_type") or infer_action_type(action)
    issues = []

    def add(rule, message, suggestion, field_name="action", text=action):
        issues.append(LintIssue(rule, message, suggestion, case_id=case_id,
                                step_index=step_index, field=field_name, text=text))

    if kind == "agent":
        verbs = re.findall(r"点击|打开|关闭|返回|重启|删除|创建|输入|旋转|唤醒|回桌面", positive)
        if len(verbs) > 1 and re.search(r"然后|并点击|返回并|[；;]", action):
            add("compound_action", "action 可能包含多个业务动作", "确认均属于当前目标，否则拆成独立步骤")
        if re.search(r"回桌面|返回|旋转|重启|唤醒", positive):
            add("physical_action", "物理操作交给了 agent", "纯物理操作使用已支持的 @adb: 指令，混合操作由研发复核")
    if step.get("assertion_type") == "none" and assertion:
        add("assertion_type_mismatch", "assertion 类型与内容不一致", "核对 assertion_type", "assertion", assertion)
    if action.strip().lower() == "@adb:home" and assertion and not assertion.startswith(("@adb:", "@luma:")):
        expected = _positive_clauses(assertion)
        if re.search(r"滚动后|滑动后|已滚动|已滑动|滚动.*(?:结果|底部|顶部)|(?:进入|位于|当前是|当前为)设置(?:主)?(?:界面|页面)", expected):
            add("action_assertion_mismatch", "home 与断言要求的滚动或页面结果可能错配", "仅断言回桌面结果，业务动作另列步骤", "assertion", assertion)
    return issues


def lint_case(case: dict) -> list[LintIssue]:
    """Check all case phases and every platform branch, without selecting one."""
    issues = []
    for phase, branch, label, index, step in iter_case_steps(case or {}):
        for issue in lint_assertion(step.get("assertion", ""),
                                    case_id=str(case.get("id") or ""),
                                    step_index=index, field_name=f"{phase}[].assertion"):
            issue.phase = phase
            issue.branch_index = branch
            issue.branch_label = label
            issues.append(issue)
    return issues


def _count_assertions(cases: list) -> int:
    """统计**实际被检查**的断言条数。

    命令断言（`@adb:`）与亮度断言（`@luma:`）不在本模块检查范围内，不计入 ——
    否则"检查 N 条"会把跳过的也算进去，看报告的人会以为它们也过了体检。
    **例外**：含 `uiautomator dump`（RULE_UIAUTOMATOR_DUMP）或窗口焦点
    （RULE_WINDOW_FOCUS）的 @adb: 断言是被检查的，要计入，否则会出现
    "报告里有 issue、却说检查了 0 条"这种自相矛盾的输出。
    """
    n = 0
    for case in cases or []:
        if not isinstance(case, dict):
            continue
        for _, _, _, _, step in iter_case_steps(case):
            assertion = str(step.get("assertion") or "").strip()
            if not assertion:
                continue
            if uses_uiautomator_dump(assertion) or uses_window_focus(assertion):
                n += 1
                continue
            if cmd_assertion.is_cmd_assertion(assertion):
                continue
            if luma_assertion.is_luma_assertion(assertion):
                continue
            n += 1
    return n


def lint_cases(cases: list) -> LintReport:
    """检查一批用例（dict 列表）。"""
    report = LintReport(checked=_count_assertions(cases))
    for case in cases or []:
        if isinstance(case, dict):
            report.issues.extend(lint_case(case))
    return report


def lint_suite_dict(data: dict) -> LintReport:
    """检查整份 cases.yaml 的解析结果（支持 {cases: [...]} 与裸列表）。"""
    if isinstance(data, list):
        return lint_cases(data)
    if isinstance(data, dict):
        return lint_cases(data.get("cases") or [])
    return LintReport()


def lint_yaml_file(path) -> LintReport:
    """读 YAML 文件并检查；文件读不出/结构不对时返回空报告（不抛异常）。

    lint 是辅助能力，绝不能因为它自己出错而中断用例生成或校验主流程。
    """
    import yaml

    try:
        with open(path, "r", encoding="utf-8") as f:
            data = yaml.safe_load(f)
    except Exception:  # noqa: BLE001 - 读取/解析失败交由主流程的 loader 报错
        return LintReport()
    return lint_suite_dict(data)


def format_report(report: LintReport, *, limit: int = 20) -> str:
    """把报告渲染成可读文本（供 CLI 打印）。"""
    lines = [report.summary()]
    if report.ok:
        return lines[0]
    for issue in report.issues[:limit]:
        lines.append(issue.describe())
    if len(report.issues) > limit:
        lines.append(f"... 另有 {len(report.issues) - limit} 处未列出")
    lines.append(
        "说明：以上均为**建议**，不阻断生成。断言越具体越容易在功能正常时被判否"
        "（线上实测的假失败即由「网络、显示、电池等设置项列表」导致）。"
    )
    return "\n".join(lines)


def main(argv: list | None = None) -> int:
    """存量用例体检 CLI：`python -m autoglm_test.assertion_lint <path...>`

    path 可为 cases.yaml 文件或目录（目录递归找 cases*.y*ml）。
    退出码：0=无发现；1=有发现（便于接 CI）。
    """
    import argparse
    from pathlib import Path

    parser = argparse.ArgumentParser(
        prog="autoglm_test.assertion_lint",
        description="断言写法体检：拦过度具体的断言，避免功能正常却被判否的假失败",
    )
    parser.add_argument("paths", nargs="+", help="cases.yaml 文件或目录")
    parser.add_argument("--limit", type=int, default=20, help="最多列出多少处（默认 20）")
    parser.add_argument(
        "--quiet", action="store_true", help="只打印汇总行，不列明细"
    )
    args = parser.parse_args(argv)

    targets: list[Path] = []
    for raw in args.paths:
        p = Path(raw)
        if p.is_dir():
            targets.extend(sorted(p.rglob("cases*.y*ml")))
        elif p.is_file():
            targets.append(p)
        else:
            print(f"跳过不存在的路径: {p}")

    if not targets:
        print("未找到任何 cases.yaml")
        return 0

    total_issues = 0
    total_checked = 0
    for path in targets:
        report = lint_yaml_file(path)
        total_issues += len(report.issues)
        total_checked += report.checked
        if report.ok:
            print(f"\n== {path} ==\n{report.summary()}")
            continue
        print(f"\n== {path} ==")
        print(report.summary() if args.quiet else format_report(report, limit=args.limit))

    print(
        f"\n==== 汇总 ====\n文件 {len(targets)} 份，断言 {total_checked} 条，"
        f"发现 {total_issues} 处可优化"
    )
    return 1 if total_issues else 0


if __name__ == "__main__":
    raise SystemExit(main())
