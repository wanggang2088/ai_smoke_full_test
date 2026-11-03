"""测试报告生成器

生成 HTML 和 JSON 格式的测试报告，包含套件统计、用例详情、
失败步骤截图和断言模型解释。
"""

from __future__ import annotations

import json
import logging
import os
from datetime import datetime
from pathlib import Path

from jinja2 import Environment, FileSystemLoader

from autoglm_test.models import (
    AssertResult,
    CaseResult,
    CaseStatus,
    StepResult,
    StepStatus,
    SuiteResult,
    TestCase,
    TestStep,
)

logger = logging.getLogger(__name__)


class TestReporter:
    __test__ = False
    """测试报告生成器"""

    def __init__(self, output_dir: str) -> None:
        self.output_dir = output_dir
        self._case_results: list[CaseResult] = []

    def add_case_result(self, result: CaseResult) -> None:
        """添加单个用例结果"""
        self._case_results.append(result)

    def generate(self, suite_result: SuiteResult) -> None:
        """生成最终报告（HTML + JSON）"""
        os.makedirs(self.output_dir, exist_ok=True)
        self._generate_html(suite_result)
        self._generate_json(suite_result)

    def _generate_html(self, suite_result: SuiteResult) -> None:
        """生成 HTML 报告"""
        template_dir = Path(__file__).parent / "templates"
        env = Environment(
            loader=FileSystemLoader(str(template_dir)),
            autoescape=True,
        )
        template = env.get_template("report.html")

        html_content = template.render(
            suite_name=suite_result.suite.name,
            total=suite_result.total,
            passed=suite_result.passed,
            failed=suite_result.failed,
            error=suite_result.error,
            skipped=suite_result.skipped,
            duration=suite_result.duration,
            started_at=suite_result.started_at.isoformat() if suite_result.started_at else None,
            finished_at=suite_result.finished_at.isoformat() if suite_result.finished_at else None,
            case_results=suite_result.case_results,
        )

        html_path = os.path.join(self.output_dir, "report.html")
        with open(html_path, "w", encoding="utf-8") as f:
            f.write(html_content)

    def _generate_json(self, suite_result: SuiteResult) -> None:
        """生成 JSON 报告"""
        data = self._suite_result_to_dict(suite_result)
        json_path = os.path.join(self.output_dir, "report.json")
        with open(json_path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2, default=self._json_serializer)

    @staticmethod
    def _json_serializer(obj: object) -> str:
        """处理 datetime 等不可直接序列化的类型"""
        if isinstance(obj, datetime):
            return obj.isoformat()
        raise TypeError(f"Object of type {type(obj).__name__} is not JSON serializable")

    @staticmethod
    def _suite_result_to_dict(suite_result: SuiteResult) -> dict:
        """将 SuiteResult 转换为可序列化的字典"""
        return {
            "suite_name": suite_result.suite.name,
            "suite_description": suite_result.suite.description,
            "total": suite_result.total,
            "passed": suite_result.passed,
            "failed": suite_result.failed,
            "error": suite_result.error,
            "skipped": suite_result.skipped,
            "duration": suite_result.duration,
            "started_at": suite_result.started_at,
            "finished_at": suite_result.finished_at,
            "case_results": [
                TestReporter._case_result_to_dict(cr)
                for cr in suite_result.case_results
            ],
        }

    @staticmethod
    def _case_result_to_dict(case_result: CaseResult) -> dict:
        """将 CaseResult 转换为可序列化的字典"""
        return {
            "case_id": case_result.case.id,
            "case_name": case_result.case.name,
            "module": case_result.case.module,
            # ---- 用例元信息（嵌套对象）----
            # 扁平的 case_id / case_name / module **保留不动**：批量报告、HTML 模板、
            # 平台回调都在读它们，改结构等于把下游全打断。这里是**新增**一份完整元信息，
            # 给需要归属/追溯字段的消费者（缺陷自动提单插件要 responsibility_field 定
            # 特性树兜底节点、要 feature_code 定精确节点、要 priority 定 Jira 优先级）。
            # 恒定输出该键、每个子键都给默认值，下游不必做存在性判断。
            "case": TestReporter._case_meta_to_dict(case_result.case),
            "status": case_result.status.value,
            "duration": case_result.duration,
            "started_at": case_result.started_at,
            "finished_at": case_result.finished_at,
            # 跳过原因（仅 skipped 时非空）：前置门不满足会成批产生 skipped，
            # 报告里必须能看出是"条件不成立"还是"框架没跑起来"。
            # 恒定输出该键（空串而非省略），插件/平台侧解析时不必判键是否存在。
            "skip_reason": getattr(case_result, "skip_reason", "") or "",
            "duplicate_case_id": bool(getattr(case_result, "duplicate_case_id", False)),
            "duplicate_occurrence": getattr(case_result, "duplicate_occurrence", None),
            "step_results": [
                TestReporter._step_result_to_dict(sr)
                for sr in case_result.step_results
            ],
            # Crash/ANR 证据摘要：恒定输出（未采集/开关关闭为 null）；≤768B、不含日志片段，
            # artifact 为相对 report.json 所在目录的正斜杠路径（完整证据在该产物文件里）。
            "crash_evidence": TestReporter._crash_evidence_summary(case_result),
            # 用例级重试记录：恒定输出（无重试为空列表）。step_results 口径不变（只留最后一次）。
            "retry_records": list(getattr(case_result, "retry_records", None) or []),
        }

    @staticmethod
    def _crash_evidence_summary(case_result: CaseResult) -> dict | None:
        evidence = getattr(case_result, "crash_evidence", None)
        if not isinstance(evidence, dict):
            return None
        # 兜底：摘要生成失败不能拖垮整份 report.json，降级为与"无证据"相同的 null
        try:
            from autoglm_test.crash_evidence import report_summary

            return report_summary(evidence)
        except Exception as exc:  # noqa: BLE001 - 报告生成必须 fail-open
            logger.warning(
                "[%s] crash_evidence 摘要生成失败，降级为 null: %s",
                getattr(getattr(case_result, "case", None), "id", "?"), exc,
            )
            return None

    @staticmethod
    def _case_meta_to_dict(case: TestCase) -> dict:
        """用例元信息。**只输出归属/追溯类字段，不输出执行开关。**

        不用 `dataclasses.asdict(case)`：那会把 platform_branches / precondition /
        required_spd_features 等执行细节整棵倒进报告，报告体积翻倍且大部分没人读。
        """
        return {
            "id": case.id,
            "name": case.name,
            "module": case.module,
            "responsibility_field": getattr(case, "responsibility_field", "") or "",
            "feature_code": getattr(case, "feature_code", "") or "",
            # priority 是枚举，取 .value 才是 "P0"/"P1"/"P2" 这种下游能直接用的字面量
            "priority": getattr(case.priority, "value", str(case.priority)),
            "tags": list(case.tags or []),
            "gate_stage": getattr(case, "gate_stage", "") or "",
            # case 级 setup 会被 loader 自动补 @adb:home，原样输出即可 ——
            # 提单插件把它渲染成工单的「前置条件」
            "setup": [{"action": s.action} for s in (case.setup or [])],
            "precondition": [{"action": s.action} for s in (case.precondition or [])],
        }

    @staticmethod
    def _step_result_to_dict(step_result: StepResult) -> dict:
        """将 StepResult 转换为可序列化的字典"""
        try:
            from autoglm_test.step_contract import validate_contract
            contract = validate_contract(
                step_result.step.action,
                step_result.step.assertion,
                replay_ratio=getattr(step_result.step, "replay_ratio", None),
                replay_swipe=getattr(step_result.step, "replay_swipe", None),
            )
            default_action_kind = contract.action_type
            default_assertion_kind = contract.assertion_type
        except (AttributeError, ValueError, TypeError):
            default_action_kind = None
            default_assertion_kind = None
        result: dict = {
            "action": step_result.step.action,
            "assertion": step_result.step.assertion,
            "status": step_result.status.value,
            "duration": step_result.duration,
            "agent_steps": step_result.agent_steps,
            "error_message": step_result.error_message,
            "screenshots": step_result.screenshots,
            "metadata": step_result.metadata,
            "action_kind": getattr(step_result, "action_kind", None) or getattr(step_result.step, "action_type", None) or default_action_kind,
            "assertion_kind": getattr(step_result, "assertion_kind", None) or getattr(step_result.step, "assertion_type", None) or default_assertion_kind,
            "executor": getattr(step_result, "executor", None),
            "judge": getattr(step_result, "judge", None),
            "fallback_used": bool(getattr(step_result, "fallback_used", False)),
            # Agent 执行旁路（Tap Guard / Early Stop）：恒定输出，明细在 metadata 子键
            "tap_guard_blocked": int(getattr(step_result, "tap_guard_blocked", 0) or 0),
            "early_stopped": bool(getattr(step_result, "early_stopped", False)),
        }
        if step_result.assert_result is not None:
            result["assert_result"] = {
                "passed": step_result.assert_result.passed,
                "assertion": step_result.assert_result.assertion,
                "explanation": step_result.assert_result.explanation,
                "confidence": step_result.assert_result.confidence,
                "screenshot_path": step_result.assert_result.screenshot_path,
            }
        else:
            result["assert_result"] = None
        return result
