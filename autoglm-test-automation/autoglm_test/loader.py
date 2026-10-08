"""YAML 用例加载器

负责从 YAML 文件加载、解析和验证测试用例定义。
"""

from __future__ import annotations

from pathlib import Path

import yaml

from autoglm_test import cmd_assertion
from autoglm_test import luma_assertion
from autoglm_test.exceptions import CaseValidationError, SuiteLoadError
from autoglm_test.models import (
    PlatformBranch,
    Priority,
    TestCase,
    TestStep,
    TestSuite,
)
from autoglm_test.spd_feature import SPD_FEATURE_CODE_RE


# 有效的优先级值集合
_VALID_PRIORITIES = {p.value for p in Priority}

# 灰度阶段合法取值与默认值（对齐 YAML用例Schema规范.md §8）。
# shadow      = 执行但失败不拦门禁（新用例默认态）
# enforcing   = 失败拦门禁（数据驱动晋级：连续 10 次有效样本 + 稳定率 ≥98%）
# quarantined = 执行但失败不拦、且不计入稳定率（抖动降级 / 人工隔离）
GATE_STAGE_SHADOW = "shadow"
GATE_STAGE_ENFORCING = "enforcing"
GATE_STAGE_QUARANTINED = "quarantined"
GATE_STAGES = frozenset({GATE_STAGE_SHADOW, GATE_STAGE_ENFORCING, GATE_STAGE_QUARANTINED})
DEFAULT_GATE_STAGE = GATE_STAGE_SHADOW

# setup 缺省归位动作：YAML 未写 setup 时由 loader 自动补这一步（项目规则 §6）。
# 与 runner 的 @adb:home 直通指令一致，不走大模型。
DEFAULT_SETUP_HOME_ACTION = "@adb:home"


class TestCaseLoader:
    """加载和解析 YAML 格式的测试用例"""

    def load_suite(self, suite_path: str) -> TestSuite:
        """加载测试套件，包含多个用例及 suite 级 setup/teardown。

        Args:
            suite_path: YAML 套件文件路径

        Returns:
            解析后的 TestSuite 对象

        Raises:
            SuiteLoadError: 文件不存在、YAML 解析失败或 schema 不符
        """
        path = Path(suite_path)
        if not path.exists():
            raise SuiteLoadError(f"套件文件不存在: {suite_path}")

        try:
            raw = yaml.safe_load(path.read_text(encoding="utf-8"))
        except yaml.YAMLError as exc:
            raise SuiteLoadError(f"YAML 解析失败: {exc}") from exc

        if not isinstance(raw, dict):
            raise SuiteLoadError("YAML 文件顶层必须是字典")

        return self._parse_suite(raw)

    def load_case(self, case_path: str) -> TestCase:
        """加载单个测试用例文件。

        Args:
            case_path: YAML 用例文件路径

        Returns:
            解析后的 TestCase 对象

        Raises:
            SuiteLoadError: 文件不存在、YAML 解析失败或 schema 不符
        """
        path = Path(case_path)
        if not path.exists():
            raise SuiteLoadError(f"用例文件不存在: {case_path}")

        try:
            raw = yaml.safe_load(path.read_text(encoding="utf-8"))
        except yaml.YAMLError as exc:
            raise SuiteLoadError(f"YAML 解析失败: {exc}") from exc

        if not isinstance(raw, dict):
            raise SuiteLoadError("YAML 文件顶层必须是字典")

        return self._parse_case(raw)

    def validate(self, case: TestCase) -> list[str]:
        """校验单个用例定义的完整性。

        Args:
            case: 待校验的 TestCase

        Returns:
            错误信息列表，空列表表示校验通过
        """
        errors: list[str] = []

        # 校验 timeout
        if case.timeout <= 0:
            errors.append(f"用例 '{case.id}' 的 timeout 必须大于 0，当前值: {case.timeout}")

        # 校验 priority
        if case.priority.value not in _VALID_PRIORITIES:
            errors.append(
                f"用例 '{case.id}' 的 priority 无效: {case.priority.value}，"
                f"必须是 {', '.join(sorted(_VALID_PRIORITIES))} 之一"
            )

        # 校验 steps 中的 action
        # precondition 一并纳入：它同样在真机上执行，写错（空 action / 命令断言语法错）
        # 的代价更高 —— 前置门本身报错会让整条用例被判 skipped，看着像"条件不成立"，
        # 实际是用例写错了，加载期不拦住会很难查。
        all_steps = case.precondition + case.setup + case.steps + case.teardown
        for i, step in enumerate(all_steps):
            if not step.action or not step.action.strip():
                errors.append(f"用例 '{case.id}' 的步骤 {i + 1} action 不能为空")
            # 命令断言（@adb: 开头）写法校验：放在加载期拦住，运行期才发现的代价太高
            # ——一条断言写错要等整轮冒烟跑到那一步才报 ERROR，且被归成平台问题。
            if cmd_assertion.is_cmd_assertion(step.assertion):
                problem = cmd_assertion.check_syntax(step.assertion or "")
                if problem:
                    errors.append(
                        f"用例 '{case.id}' 的步骤 {i + 1} 命令断言写法不合法: {problem}"
                    )
            # 亮度断言（@luma: 开头）同理：加载期就把写错的区域/matcher 拦住
            elif luma_assertion.is_luma_assertion(step.assertion):
                problem = luma_assertion.check_syntax(step.assertion or "")
                if problem:
                    errors.append(
                        f"用例 '{case.id}' 的步骤 {i + 1} 亮度断言写法不合法: {problem}"
                    )

        # 校验至少有一个 step
        if not case.steps:
            errors.append(f"用例 '{case.id}' 必须包含至少一个测试步骤")

        return errors

    def duplicate_ids(self, suite: TestSuite) -> dict[str, list[int]]:
        """返回重复用例 ID 及其在套件中的 1-based 出现位置，不修改用例顺序。"""
        positions: dict[str, list[int]] = {}
        for index, case in enumerate(suite.cases, 1):
            positions.setdefault(case.id, []).append(index)
        return {case_id: indexes for case_id, indexes in positions.items() if len(indexes) > 1}

    def validate_suite(self, suite: TestSuite) -> list[str]:
        """Validate a suite while preserving the historical list[str] contract."""
        if not suite.cases:
            return ["测试套件必须包含至少一个用例"]
        errors: list[str] = []
        seen: set[str] = set()
        for case in suite.cases:
            if case.id in seen:
                errors.append(f"用例 ID 重复: '{case.id}'")
            seen.add(case.id)
            errors.extend(self.validate(case))
        return errors

    def warnings(self, case: TestCase) -> list[str]:
        """Compatibility projection of non-blocking structured diagnostics."""
        return [issue.describe() for issue in self.warning_issues(case)]

    def warning_issues(self, case: TestCase):
        from dataclasses import asdict
        from autoglm_test.assertion_lint import lint_case, lint_step_action, iter_case_steps

        raw = asdict(case)
        issues = lint_case(raw)
        for phase, branch, label, index, step in iter_case_steps(raw):
            for issue in lint_step_action(step, case_id=case.id, step_index=index):
                issue.phase = phase
                issue.branch_index = branch
                issue.branch_label = label
                issues.append(issue)
        return issues

    # ---- 内部解析方法 ----

    def _parse_suite(self, raw: dict) -> TestSuite:
        """从原始字典解析 TestSuite。"""
        suite_info = raw.get("suite", {})
        if not isinstance(suite_info, dict):
            raise SuiteLoadError("'suite' 字段必须是字典")

        name = suite_info.get("name")
        if not name:
            raise SuiteLoadError("套件缺少 'name' 字段")

        description = suite_info.get("description", "")
        # 套件级适用性门：与 case 级 precondition 语义对称，失败不归环境问题
        # （见 models.TestSuite.precondition）。缺省为空 → 行为与既有完全一致。
        suite_precondition = self._parse_steps(suite_info.get("precondition", []))
        suite_setup = self._parse_steps(suite_info.get("setup", []))
        suite_teardown = self._parse_steps(suite_info.get("teardown", []))

        raw_cases = raw.get("cases", [])
        if not isinstance(raw_cases, list):
            raise SuiteLoadError("'cases' 字段必须是列表")

        cases = [self._parse_case(c) for c in raw_cases]

        return TestSuite(
            name=name,
            cases=cases,
            description=description,
            precondition=suite_precondition,
            setup=suite_setup,
            teardown=suite_teardown,
        )

    def _parse_case(self, raw: dict) -> TestCase:
        """从原始字典解析 TestCase。"""
        if not isinstance(raw, dict):
            raise SuiteLoadError("用例定义必须是字典")

        case_id = raw.get("id")
        if not case_id:
            raise SuiteLoadError("用例缺少 'id' 字段")

        name = raw.get("name")
        if not name:
            raise SuiteLoadError(f"用例 '{case_id}' 缺少 'name' 字段")

        # 解析 priority
        priority = self._parse_priority(raw.get("priority", "P1"))

        # 解析 tags
        tags = raw.get("tags", [])
        if not isinstance(tags, list):
            raise SuiteLoadError(f"用例 '{case_id}' 的 'tags' 必须是列表")

        # 解析 module
        module = str(raw.get("module", ""))

        # ---- 归属与追溯（可选，纯透传，不参与执行）----
        # 只做保守归一化（去空白 + 去残留引号），**不做同义词映射** ——
        # 现网责任田取值不干净（有把模块名写进责任田的、有带行内注释残留的），
        # 映射错会把缺陷挂到别的域下。脏值应在用例侧按明细表修正。
        responsibility_field = str(raw.get("responsibility_field", "") or "").strip().strip("'\"")
        feature_code = str(raw.get("feature_code", "") or "").strip()

        # 解析 timeout
        timeout = raw.get("timeout", 300)
        if not isinstance(timeout, (int, float)):
            raise SuiteLoadError(f"用例 '{case_id}' 的 'timeout' 必须是数字")

        # 解析 steps
        raw_steps = raw.get("steps", [])
        if not isinstance(raw_steps, list):
            raise SuiteLoadError(f"用例 '{case_id}' 的 'steps' 必须是列表")
        steps = self._parse_steps(raw_steps)

        # 解析 setup / teardown
        setup = self._parse_steps(raw.get("setup", []))
        teardown = self._parse_steps(raw.get("teardown", []))

        # ---- 前置门（可选；缺省 [] 时行为与既有完全一致）----
        # 与 setup 刻意分开的唯一理由是失败语义：precondition 失败判 SKIPPED，
        # setup 失败判 ERROR（会被上层归成 platform_failure）。详见 models.TestCase。
        # **不给它补 @adb:home 兜底**：它是"该不该跑"的判定，不是准备动作。
        raw_precondition = raw.get("precondition", [])
        if not isinstance(raw_precondition, list):
            raise SuiteLoadError(
                f"用例 '{case_id}' 的 'precondition' 必须是列表"
            )
        precondition = self._parse_steps(raw_precondition)

        # ---- SPD 特性门控（可选；多项为 AND）----
        raw_spd_features = raw.get("required_spd_features", [])
        if not isinstance(raw_spd_features, list):
            raise SuiteLoadError(
                f"用例 '{case_id}' 的 'required_spd_features' 必须是列表"
            )
        required_spd_features: list[str] = []
        for feature in raw_spd_features:
            if not isinstance(feature, str) or not feature.strip():
                raise SuiteLoadError(
                    f"用例 '{case_id}' 的 'required_spd_features' 每一项必须是非空字符串"
                )
            code = feature.strip()
            if not SPD_FEATURE_CODE_RE.fullmatch(code):
                raise SuiteLoadError(
                    f"用例 '{case_id}' 的 SPD 特性编码格式非法: {code}"
                    "（应为 SF-YYYYMM-XXXXXX）"
                )
            if code in required_spd_features:
                raise SuiteLoadError(
                    f"用例 '{case_id}' 的 'required_spd_features' 包含重复编码: {code}"
                )
            required_spd_features.append(code)

        # 框架层兜底：YAML 未写 setup 时自动补一步"回桌面"（项目规则 §6 起点归位）。
        # 为什么在 loader 而不是只靠生成期：存量已入库的 cases.yaml 大量没有 setup，
        # 不归位就会从上一条用例残留的界面开始执行 → 点空 / 断言判否的假失败。
        # 在这里补等于所有加载路径（执行、校验、report）看到的都是同一份归位后的用例，
        # 不用逐个仓库改 YAML。
        # 只在 setup **完全为空**时补：非空说明研发自己写了前置，不擅自改动其语义
        # （首步是否归位由生成期 _ensure_setup_home 保证；runner 另有 case 前归位兜底）。
        if not setup:
            setup = [TestStep(action=DEFAULT_SETUP_HOME_ACTION)]

        # ---- 方案 B 平台分支扩展（可选，缺省时与单平台普通用例行为完全一致）----
        # 解析 platform_branches / default_branch；缺省时分别为 [] / None，
        # 顶层 steps 解析与 validate_suite 逻辑保持不变（向后兼容硬约束）。
        platform_branches = self._parse_platform_branches(
            raw.get("platform_branches", []), case_id
        )
        default_branch = raw.get("default_branch")
        if default_branch is not None:
            default_branch = str(default_branch)

        # ---- 执行模式（缺省 agent；录制反推用例写 exec_mode: replay 走逐步回放）----
        exec_mode = str(raw.get("exec_mode", "agent")).strip().lower() or "agent"
        if exec_mode not in ("agent", "replay"):
            raise SuiteLoadError(
                f"用例 '{case_id}' 的 'exec_mode' 取值非法（仅支持 agent / replay）: {exec_mode}"
            )

        # ---- 幂等回放开关（缺省 False；动作前先判目标态是否已成立，已成立则跳过该步）----
        idempotent_replay = bool(raw.get("idempotent_replay", False))

        # ---- 灰度阶段（缺省 shadow；决定失败能否拦门禁，不影响执行行为）----
        # 拼写错误必须报错而非静默降级：写成 "enforce"/"Shadow" 之类若被悄悄当成默认值，
        # 会让用例意外失去（或获得）拦门禁能力，属于难以察觉的门禁强度漂移。
        gate_stage = str(raw.get("gate_stage", DEFAULT_GATE_STAGE)).strip() or DEFAULT_GATE_STAGE
        if gate_stage not in GATE_STAGES:
            raise SuiteLoadError(
                f"用例 '{case_id}' 的 'gate_stage' 取值非法"
                f"（仅支持 {' / '.join(sorted(GATE_STAGES))}）: {gate_stage}"
            )

        return TestCase(
            id=str(case_id),
            name=name,
            steps=steps,
            module=module,
            responsibility_field=responsibility_field,
            feature_code=feature_code,
            priority=priority,
            tags=[str(t) for t in tags],
            timeout=int(timeout),
            setup=setup,
            teardown=teardown,
            precondition=precondition,
            platform_branches=platform_branches,
            default_branch=default_branch,
            exec_mode=exec_mode,
            idempotent_replay=idempotent_replay,
            gate_stage=gate_stage,
            required_spd_features=required_spd_features,
        )

    def _parse_steps(self, raw_steps: list) -> list[TestStep]:
        """解析步骤列表。"""
        if not isinstance(raw_steps, list):
            raise SuiteLoadError("步骤定义必须是列表")

        steps: list[TestStep] = []
        for raw_step in raw_steps:
            if not isinstance(raw_step, dict):
                raise SuiteLoadError("步骤定义必须是字典")

            action = raw_step.get("action", "")
            assertion = raw_step.get("assertion")
            timeout = raw_step.get("timeout", 60)
            screenshot_before = raw_step.get("screenshot_before", False)
            screenshot_after = raw_step.get("screenshot_after", True)
            idempotent = raw_step.get("idempotent", False)
            replay_ratio = self._parse_replay_ratio(raw_step.get("replay_ratio"))
            replay_swipe = self._parse_replay_swipe(raw_step.get("replay_swipe"))
            replay_anchor = self._parse_replay_anchor(
                raw_step.get("replay_anchor"), replay_ratio, replay_swipe
            )
            try:
                from autoglm_test.step_contract import validate_contract
                contract = validate_contract(
                    str(action), str(assertion) if assertion is not None else None,
                    action_type=raw_step.get("action_type"),
                    action_params=raw_step.get("action_params"),
                    assertion_type=raw_step.get("assertion_type"),
                    assertion_params=raw_step.get("assertion_params"),
                    replay_ratio=replay_ratio, replay_swipe=replay_swipe,
                )
            except ValueError as exc:
                raise SuiteLoadError(f"步骤契约非法: {exc}") from exc

            steps.append(
                TestStep(
                    action=str(action),
                    assertion=str(assertion) if assertion is not None else None,
                    timeout=int(timeout),
                    screenshot_before=bool(screenshot_before),
                    screenshot_after=bool(screenshot_after),
                    idempotent=bool(idempotent),
                    replay_ratio=replay_ratio,
                    replay_swipe=replay_swipe,
                    replay_anchor=replay_anchor,
                    action_type=contract.action_type,
                    action_params=contract.action_params,
                    assertion_type=contract.assertion_type,
                    assertion_params=contract.assertion_params,
                )
            )
        return steps

    def _parse_replay_anchor(
        self,
        raw,
        replay_ratio: list[float] | None,
        replay_swipe: list[float] | None,
    ) -> str | None:
        """解析步骤的 ``replay_anchor``（坐标落点校验锚点）。

        形如 ``text=Classic`` / ``id=seekBar``。缺省返回 None（不校验，与既有用例兼容）。

        单独写 ``replay_anchor`` 而没写任何坐标是**无意义配置**，直接报错而不是静默忽略：
        写的人本意一定是想要校验，静默忽略会让他以为校验生效了。
        """
        if raw is None:
            return None
        if not isinstance(raw, str) or not raw.strip():
            raise SuiteLoadError(
                f"步骤 'replay_anchor' 必须是非空字符串，当前: {raw!r}"
            )
        anchor = raw.strip()
        kind, sep, value = anchor.partition("=")
        if not sep or kind.strip().lower() not in ("text", "id") or not value.strip():
            raise SuiteLoadError(
                "步骤 'replay_anchor' 必须写成 'text=<文案>' 或 'id=<resource-id 后缀>'，"
                f"当前: {raw!r}"
            )
        if replay_ratio is None and replay_swipe is None:
            raise SuiteLoadError(
                "步骤 'replay_anchor' 只能与 replay_ratio / replay_swipe 搭配使用"
                f"（当前步骤两者都没写）: {raw!r}"
            )
        return anchor

    def _parse_replay_ratio(self, raw) -> list[float] | None:
        """解析步骤的 ``replay_ratio``（A′ 归一化比例坐标）。

        缺省（None）时返回 None，步骤走原视觉/agent 路径，与既有用例完全兼容。
        非空时必须是 ``[rx, ry]`` 两元素、均为 [0,1] 区间的数字，否则报错（生成端
        写入的就是合规比例，校验保证回放时不出越界坐标）。
        """
        if raw is None:
            return None
        if not isinstance(raw, (list, tuple)) or len(raw) != 2:
            raise SuiteLoadError(
                f"步骤 'replay_ratio' 必须是 [rx, ry] 两元素列表，当前: {raw!r}"
            )
        try:
            rx, ry = float(raw[0]), float(raw[1])
        except (TypeError, ValueError) as exc:
            raise SuiteLoadError(
                f"步骤 'replay_ratio' 的元素必须是数字，当前: {raw!r}"
            ) from exc
        if not (0.0 <= rx <= 1.0 and 0.0 <= ry <= 1.0):
            raise SuiteLoadError(
                f"步骤 'replay_ratio' 取值须在 [0,1] 区间，当前: {raw!r}"
            )
        return [rx, ry]

    def _parse_replay_swipe(self, raw) -> list[float] | None:
        """解析步骤的 ``replay_swipe``（滑动坐标优先回放）。

        缺省（None）时返回 None，步骤走原视觉/agent 路径，与既有用例完全兼容。
        非空时必须是 ``[rx1, ry1, rx2, ry2]`` 或 ``[rx1, ry1, rx2, ry2, duration_ms]``，
        前四个元素为 [0,1] 区间的归一化比例坐标，duration_ms 为正整数（毫秒，缺省 300）。
        """
        if raw is None:
            return None
        if not isinstance(raw, (list, tuple)) or len(raw) not in (4, 5):
            raise SuiteLoadError(
                f"步骤 'replay_swipe' 必须是 [rx1,ry1,rx2,ry2] 或"
                f" [rx1,ry1,rx2,ry2,duration_ms] 列表，当前: {raw!r}"
            )
        try:
            vals = [float(v) for v in raw]
        except (TypeError, ValueError) as exc:
            raise SuiteLoadError(
                f"步骤 'replay_swipe' 的元素必须是数字，当前: {raw!r}"
            ) from exc

        rx1, ry1, rx2, ry2 = vals[0], vals[1], vals[2], vals[3]
        for name, v in (("rx1", rx1), ("ry1", ry1), ("rx2", rx2), ("ry2", ry2)):
            if not (0.0 <= v <= 1.0):
                raise SuiteLoadError(
                    f"步骤 'replay_swipe' 坐标 {name}={v} 须在 [0,1] 区间，当前: {raw!r}"
                )
        if len(vals) == 5 and vals[4] <= 0:
            raise SuiteLoadError(
                f"步骤 'replay_swipe' 的 duration_ms 必须为正数，当前: {raw!r}"
            )
        return vals

    def _parse_platform_branches(
        self, raw_branches: list, case_id: str
    ) -> list[PlatformBranch]:
        """解析平台分支列表（方案 B）。

        每个分支字典含 label / match / steps；steps 复用 ``_parse_steps`` 解析，
        与顶层 steps 解析方式完全一致。缺省（无 platform_branches）时返回 []，
        既有单平台用例行为不受影响。未知键（如 recorded_on）静默忽略。
        """
        if not isinstance(raw_branches, list):
            raise SuiteLoadError(
                f"用例 '{case_id}' 的 'platform_branches' 必须是列表"
            )

        branches: list[PlatformBranch] = []
        for raw_branch in raw_branches:
            if not isinstance(raw_branch, dict):
                raise SuiteLoadError(
                    f"用例 '{case_id}' 的 platform_branches 条目必须是字典"
                )

            label = str(raw_branch.get("label", ""))

            match = raw_branch.get("match", {})
            if not isinstance(match, dict):
                raise SuiteLoadError(
                    f"用例 '{case_id}' 分支 '{label}' 的 'match' 必须是字典"
                )

            skip = raw_branch.get("skip", False)
            if type(skip) is not bool:
                raise SuiteLoadError(f"用例 '{case_id}' 分支 '{label}' 的 'skip' 必须是布尔值")
            skip_reason = raw_branch.get("skip_reason", "当前设备不支持此平台分支")
            if not isinstance(skip_reason, str) or not skip_reason.strip():
                raise SuiteLoadError(f"用例 '{case_id}' 分支 '{label}' 的 'skip_reason' 必须是非空字符串")
            branch_steps = self._parse_steps(raw_branch.get("steps", []))

            branches.append(
                PlatformBranch(label=label, match=dict(match), steps=branch_steps,
                               skip=skip, skip_reason=skip_reason.strip())
            )
        return branches

    def _parse_priority(self, value: str) -> Priority:
        """解析优先级字符串为 Priority 枚举。"""
        value_str = str(value).upper()
        if not value_str.startswith("P"):
            value_str = f"P{value_str}"

        if value_str not in _VALID_PRIORITIES:
            raise SuiteLoadError(
                f"无效的优先级 '{value}'，必须是 {', '.join(sorted(_VALID_PRIORITIES))} 之一"
            )
        return Priority(value_str)
