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
