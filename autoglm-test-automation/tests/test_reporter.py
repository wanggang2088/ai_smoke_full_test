"""TestReporter 单元测试"""

import json
import os
from datetime import datetime

import pytest

from autoglm_test.models import (
    AssertResult,
    CaseResult,
    CaseStatus,
    Priority,
    StepResult,
    StepStatus,
    SuiteResult,
    TestCase,
    TestStep,
    TestSuite,
)
from autoglm_test.reporter import TestReporter


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_step_result(
    action: str = "点击按钮",
    status: StepStatus = StepStatus.PASSED,
    duration: float = 1.5,
    assertion: str | None = None,
    assert_result: AssertResult | None = None,
    error_message: str | None = None,
    screenshots: list[str] | None = None,
) -> StepResult:
    step = TestStep(action=action, assertion=assertion)
    return StepResult(
        step=step,
        status=status,
        duration=duration,
        agent_steps=3,
        assert_result=assert_result,
        error_message=error_message,
        screenshots=screenshots or [],
    )


def _make_case_result(
    case_id: str = "TC001",
    name: str = "搜索功能测试",
    status: CaseStatus = CaseStatus.PASSED,
    step_results: list[StepResult] | None = None,
    duration: float = 5.0,
) -> CaseResult:
    case = TestCase(
        id=case_id,
        name=name,
        steps=[TestStep(action="dummy")],
        priority=Priority.P0,
        tags=["搜索"],
    )
    return CaseResult(
        case=case,
        status=status,
        step_results=step_results or [_make_step_result()],
        duration=duration,
        started_at=datetime(2025, 1, 1, 10, 0, 0),
        finished_at=datetime(2025, 1, 1, 10, 0, 5),
    )


def _make_suite_result(case_results: list[CaseResult] | None = None) -> SuiteResult:
    cases = case_results or [_make_case_result()]
    suite = TestSuite(name="示例测试套件", cases=[], description="测试描述")
    passed = sum(1 for c in cases if c.status == CaseStatus.PASSED)
    failed = sum(1 for c in cases if c.status == CaseStatus.FAILED)
    error = sum(1 for c in cases if c.status == CaseStatus.ERROR)
    skipped = sum(1 for c in cases if c.status == CaseStatus.SKIPPED)
    return SuiteResult(
        suite=suite,
        case_results=cases,
        duration=10.0,
        total=len(cases),
        passed=passed,
        failed=failed,
        error=error,
        skipped=skipped,
        started_at=datetime(2025, 1, 1, 10, 0, 0),
        finished_at=datetime(2025, 1, 1, 10, 0, 10),
    )


# ---------------------------------------------------------------------------
# Tests: add_case_result collects results
# ---------------------------------------------------------------------------

class TestAddCaseResult:
    def test_collects_single_result(self, tmp_path):
        reporter = TestReporter(str(tmp_path))
        cr = _make_case_result()
        reporter.add_case_result(cr)
        assert len(reporter._case_results) == 1
        assert reporter._case_results[0] is cr

    def test_collects_multiple_results(self, tmp_path):
        reporter = TestReporter(str(tmp_path))
        cr1 = _make_case_result(case_id="TC001")
        cr2 = _make_case_result(case_id="TC002")
        reporter.add_case_result(cr1)
        reporter.add_case_result(cr2)
        assert len(reporter._case_results) == 2


# ---------------------------------------------------------------------------
# Tests: generate creates HTML and JSON files
# ---------------------------------------------------------------------------

class TestGenerateCreatesFiles:
    def test_creates_html_and_json(self, tmp_path):
        reporter = TestReporter(str(tmp_path))
        suite_result = _make_suite_result()
        reporter.generate(suite_result)
        assert (tmp_path / "report.html").exists()
        assert (tmp_path / "report.json").exists()

    def test_creates_output_dir_if_missing(self, tmp_path):
        out = tmp_path / "nested" / "output"
        reporter = TestReporter(str(out))
        reporter.generate(_make_suite_result())
        assert (out / "report.html").exists()
        assert (out / "report.json").exists()


# ---------------------------------------------------------------------------
# Tests: HTML report contains suite statistics
# ---------------------------------------------------------------------------

class TestHtmlSuiteStatistics:
    def test_html_contains_total(self, tmp_path):
        sr = _make_suite_result([
            _make_case_result(status=CaseStatus.PASSED),
            _make_case_result(case_id="TC002", status=CaseStatus.FAILED),
        ])
        reporter = TestReporter(str(tmp_path))
        reporter.generate(sr)
        html = (tmp_path / "report.html").read_text(encoding="utf-8")
        # total=2, passed=1, failed=1
        assert "2" in html  # total
        assert "1" in html  # passed / failed counts

    def test_html_contains_suite_name(self, tmp_path):
        sr = _make_suite_result()
        reporter = TestReporter(str(tmp_path))
        reporter.generate(sr)
        html = (tmp_path / "report.html").read_text(encoding="utf-8")
        assert "示例测试套件" in html


# ---------------------------------------------------------------------------
# Tests: HTML report contains case details
# ---------------------------------------------------------------------------

class TestHtmlCaseDetails:
    def test_html_contains_case_name(self, tmp_path):
        sr = _make_suite_result()
        reporter = TestReporter(str(tmp_path))
        reporter.generate(sr)
        html = (tmp_path / "report.html").read_text(encoding="utf-8")
        assert "搜索功能测试" in html

    def test_html_contains_step_action(self, tmp_path):
        sr = _make_suite_result()
        reporter = TestReporter(str(tmp_path))
        reporter.generate(sr)
        html = (tmp_path / "report.html").read_text(encoding="utf-8")
        assert "点击按钮" in html

    def test_html_contains_failed_assertion_explanation(self, tmp_path):
        assert_result = AssertResult(
            passed=False,
            assertion="页面显示搜索结果",
            explanation="页面未显示任何搜索结果列表",
            confidence=0.85,
            screenshot_path="/tmp/shot.png",
        )
        step_result = _make_step_result(
            status=StepStatus.FAILED,
            assertion="页面显示搜索结果",
            assert_result=assert_result,
        )
        cr = _make_case_result(status=CaseStatus.FAILED, step_results=[step_result])
        sr = _make_suite_result([cr])
        reporter = TestReporter(str(tmp_path))
        reporter.generate(sr)
        html = (tmp_path / "report.html").read_text(encoding="utf-8")
        assert "页面未显示任何搜索结果列表" in html


# ---------------------------------------------------------------------------
# Tests: JSON report contains structured data
# ---------------------------------------------------------------------------

class TestJsonStructuredData:
    def test_json_has_suite_name(self, tmp_path):
        sr = _make_suite_result()
        reporter = TestReporter(str(tmp_path))
        reporter.generate(sr)
        data = json.loads((tmp_path / "report.json").read_text(encoding="utf-8"))
        assert data["suite_name"] == "示例测试套件"

    def test_json_has_case_results(self, tmp_path):
        sr = _make_suite_result()
        reporter = TestReporter(str(tmp_path))
        reporter.generate(sr)
        data = json.loads((tmp_path / "report.json").read_text(encoding="utf-8"))
        assert len(data["case_results"]) == 1
        assert data["case_results"][0]["case_name"] == "搜索功能测试"

    def test_json_has_step_results(self, tmp_path):
        sr = _make_suite_result()
        reporter = TestReporter(str(tmp_path))
        reporter.generate(sr)
        data = json.loads((tmp_path / "report.json").read_text(encoding="utf-8"))
        steps = data["case_results"][0]["step_results"]
        assert len(steps) == 1
        assert steps[0]["action"] == "点击按钮"
        assert steps[0]["status"] == "passed"

    def test_json_datetime_serialized_as_isoformat(self, tmp_path):
        sr = _make_suite_result()
        reporter = TestReporter(str(tmp_path))
        reporter.generate(sr)
        data = json.loads((tmp_path / "report.json").read_text(encoding="utf-8"))
        assert data["started_at"] == "2025-01-01T10:00:00"
        assert data["finished_at"] == "2025-01-01T10:00:10"


# ---------------------------------------------------------------------------
# Tests: JSON report has correct statistics
# ---------------------------------------------------------------------------

class TestJsonStatistics:
    def test_json_statistics_match(self, tmp_path):
        cases = [
            _make_case_result(case_id="TC001", status=CaseStatus.PASSED),
            _make_case_result(case_id="TC002", status=CaseStatus.FAILED),
            _make_case_result(case_id="TC003", status=CaseStatus.ERROR),
            _make_case_result(case_id="TC004", status=CaseStatus.SKIPPED),
        ]
        sr = _make_suite_result(cases)
        reporter = TestReporter(str(tmp_path))
        reporter.generate(sr)
        data = json.loads((tmp_path / "report.json").read_text(encoding="utf-8"))
        assert data["total"] == 4
        assert data["passed"] == 1
        assert data["failed"] == 1
        assert data["error"] == 1
        assert data["skipped"] == 1

    def test_json_total_equals_sum(self, tmp_path):
        sr = _make_suite_result()
        reporter = TestReporter(str(tmp_path))
        reporter.generate(sr)
        data = json.loads((tmp_path / "report.json").read_text(encoding="utf-8"))
        assert data["total"] == data["passed"] + data["failed"] + data["error"] + data["skipped"]


class TestStepContractReportFields:
    def test_contract_fields_are_serialized(self, tmp_path):
        step = TestStep(
            action="点击按钮",
            assertion="按钮已显示",
            action_type="agent",
            assertion_type="vision",
        )
        result = StepResult(
            step=step,
            status=StepStatus.PASSED,
            duration=0.1,
            agent_steps=1,
            action_kind="agent",
            assertion_kind="vision",
            executor="phone_agent",
            judge="assertion_checker",
            fallback_used=True,
        )
        data = TestReporter._step_result_to_dict(result)
        assert data["action_kind"] == "agent"
        assert data["assertion_kind"] == "vision"
        assert data["executor"] == "phone_agent"
        assert data["judge"] == "assertion_checker"
        assert data["fallback_used"] is True

    def test_legacy_step_result_keeps_compatible_defaults(self):
        result = StepResult(
            step=TestStep(action="点击"),
            status=StepStatus.PASSED,
            duration=0,
            agent_steps=0,
        )
        data = TestReporter._step_result_to_dict(result)
        assert data["action_kind"] == "agent"
        assert data["assertion_kind"] == "none"
        assert data["executor"] is None
        assert data["judge"] is None
        assert data["fallback_used"] is False


class TestCaseMetaInReport:
    """report.json 里的 `case` 嵌套对象（用例元信息）。

    下游（缺陷自动提单插件）靠它取 responsibility_field / feature_code / priority。
    之前 report.json 只有扁平的 case_id / case_name / module，插件读 `case.xxx` 全是空 ——
    提单的兜底层因此形同不存在。
    """

    def _case_dict(self, **kw):
        from autoglm_test.models import CaseResult, CaseStatus, Priority, TestCase, TestStep
        from autoglm_test.reporter import TestReporter

        case = TestCase(
            id="SF-202508-000073-01", name="桌面下滑进入搜索",
            steps=[TestStep(action="下滑", assertion="出现搜索框")],
            module="app-launcher", priority=Priority.P0,
            tags=["launcher"], gate_stage="enforcing",
            setup=[TestStep(action="@adb:home")],
            **kw,
        )
        result = CaseResult(case=case, status=CaseStatus.FAILED, step_results=[], duration=1.0)
        return TestReporter._case_result_to_dict(result)

    def test_case_object_carries_ownership_fields(self):
        data = self._case_dict(responsibility_field="桌面", feature_code="LOCAL-0390")
        assert data["case"]["responsibility_field"] == "桌面"
        assert data["case"]["feature_code"] == "LOCAL-0390"

    def test_priority_is_the_plain_literal_not_enum_repr(self):
        """必须是 "P0" 这种下游能直接用的字面量，不是 `Priority.P0`。"""
        assert self._case_dict()["case"]["priority"] == "P0"

    def test_flat_keys_are_kept_for_backward_compatibility(self):
        """批量报告 / HTML / 平台回调都在读扁平键，**不许为了加嵌套对象把它们删掉**。"""
        data = self._case_dict()
        assert data["case_id"] == "SF-202508-000073-01"
        assert data["case_name"] == "桌面下滑进入搜索"
        assert data["module"] == "app-launcher"

    def test_keys_are_always_present_even_when_empty(self):
        """恒定输出全部子键，下游不必做存在性判断。"""
        meta = self._case_dict()["case"]
        for key in ("id", "name", "module", "responsibility_field", "feature_code",
                    "priority", "tags", "gate_stage", "setup", "precondition"):
            assert key in meta
        assert meta["responsibility_field"] == "" and meta["feature_code"] == ""

    def test_setup_is_rendered_as_action_dicts(self):
        """提单插件把它渲染成工单的「前置条件」，要的是 [{action: ...}] 形状。"""
        assert self._case_dict()["case"]["setup"] == [{"action": "@adb:home"}]

    def test_execution_switches_are_not_dumped_into_report(self):
        """不用 asdict：那会把 platform_branches / 执行开关整棵倒进报告，体积翻倍没人读。"""
        meta = self._case_dict()["case"]
        for key in ("platform_branches", "exec_mode", "idempotent_replay",
                    "required_spd_features", "timeout", "steps"):
            assert key not in meta


class TestReportJsonRoundTrip:
    def test_report_json_is_serializable_with_case_meta(self, tmp_path):
        """整份报告要能真的 json.dump 出来（枚举/datetime 都得能过序列化器）。"""
        import json

        from autoglm_test.models import (
            CaseResult, CaseStatus, Priority, SuiteResult, TestCase, TestStep, TestSuite,
        )
        from autoglm_test.reporter import TestReporter

        case = TestCase(
            id="C-1", name="n", steps=[TestStep(action="a")],
            module="m", responsibility_field="桌面", feature_code="LOCAL-0390",
            priority=Priority.P0,
        )
        suite_result = SuiteResult(
            suite=TestSuite(name="s", cases=[case]),
            case_results=[CaseResult(case=case, status=CaseStatus.FAILED,
                                     step_results=[], duration=0.1)],
            duration=0.1, total=1, passed=0, failed=1, error=0, skipped=0,
        )
        reporter = TestReporter(str(tmp_path))
        data = TestReporter._suite_result_to_dict(suite_result)
        text = json.dumps(data, ensure_ascii=False, default=reporter._json_serializer)
        assert "LOCAL-0390" in text and "桌面" in text
