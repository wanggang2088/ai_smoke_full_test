"""YAML 用例加载器

负责从 YAML 文件加载、解析和验证测试用例定义。
"""

from __future__ import annotations

from pathlib import Path

import yaml

from autoglm_test.exceptions import CaseValidationError, SuiteLoadError
from autoglm_test.models import (
    PlatformBranch,
    Priority,
    TestCase,
    TestStep,
    TestSuite,
)


# 有效的优先级值集合
_VALID_PRIORITIES = {p.value for p in Priority}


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
        all_steps = case.setup + case.steps + case.teardown
        for i, step in enumerate(all_steps):
            if not step.action or not step.action.strip():
                errors.append(f"用例 '{case.id}' 的步骤 {i + 1} action 不能为空")

        # 校验至少有一个 step
        if not case.steps:
            errors.append(f"用例 '{case.id}' 必须包含至少一个测试步骤")

        return errors

    def validate_suite(self, suite: TestSuite) -> list[str]:
        """校验整个测试套件。

        检查重复 ID、空套件，并逐个校验每个用例。

        Args:
            suite: 待校验的 TestSuite

        Returns:
            错误信息列表，空列表表示校验通过
        """
        errors: list[str] = []

        # 校验套件不能为空
        if not suite.cases:
            errors.append("测试套件必须包含至少一个用例")
            return errors

        # 校验重复 ID
        seen_ids: set[str] = set()
        for case in suite.cases:
            if case.id in seen_ids:
                errors.append(f"用例 ID 重复: '{case.id}'")
            seen_ids.add(case.id)

        # 逐个校验用例
        for case in suite.cases:
            errors.extend(self.validate(case))

        return errors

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

        return TestCase(
            id=str(case_id),
            name=name,
            steps=steps,
            module=module,
            priority=priority,
            tags=[str(t) for t in tags],
            timeout=int(timeout),
            setup=setup,
            teardown=teardown,
            platform_branches=platform_branches,
            default_branch=default_branch,
            exec_mode=exec_mode,
            idempotent_replay=idempotent_replay,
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

            steps.append(
                TestStep(
                    action=str(action),
                    assertion=str(assertion) if assertion is not None else None,
                    timeout=int(timeout),
                    screenshot_before=bool(screenshot_before),
                    screenshot_after=bool(screenshot_after),
                    idempotent=bool(idempotent),
                    replay_ratio=replay_ratio,
                )
            )
        return steps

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

            branch_steps = self._parse_steps(raw_branch.get("steps", []))

            branches.append(
                PlatformBranch(label=label, match=dict(match), steps=branch_steps)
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
