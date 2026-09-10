"""Offline regression coverage for duplicate case IDs."""
from __future__ import annotations

from datetime import datetime
from unittest.mock import MagicMock

import pytest

from autoglm_test.loader import TestCaseLoader
from autoglm_test.models import CaseResult, CaseStatus, RunnerConfig, TestCase, TestStep, TestSuite
from autoglm_test.reporter import TestReporter
from autoglm_test.spd_feature import SpdGateStatus
from autoglm_test.runner import TestRunner
from autoglm_test.models import StepResult, StepStatus


def _case(case_id: str, action: str, *, spd: list[str] | None = None) -> TestCase:
    return TestCase(
        id=case_id,
        name=action,
        steps=[TestStep(action=action, screenshot_after=True)],
        required_spd_features=spd or [],
    )


def _runner(**kwargs) -> TestRunner:
    return TestRunner(
        RunnerConfig(output_dir="test_results", case_home_reset=False, record_retention="none"),
        **kwargs,
    )


def test_duplicate_instances_each_run_once_and_source_ids_unchanged():
    first = _case("SPD-1", "first")
    second = _case("SPD-1", "second")
    runner = _runner()
    runner._case_registry_by_index = {0: first, 1: second}
    runner._case_instance_meta = {0: ("SPD-1", 1), 1: ("SPD-1", 2)}
    runner._execute_step = MagicMock(side_effect=lambda step, **_: MagicMock(status="passed"))
    runner._run_setup = MagicMock(return_value=(True, []))
    runner._run_teardown = MagicMock()

    results = [runner.run_case(case) for case in (first, second)]

    assert runner._execute_step.call_count == 2
    assert [result.case for result in results] == [first, second]
    assert [result.case.id for result in results] == ["SPD-1", "SPD-1"]
    assert [result.duplicate_occurrence for result in results] == [1, 2]
    assert all(result.duplicate_case_id for result in results)


def test_duplicate_spd_skip_does_not_block_other_instance():
    first = _case("SPD-2", "unsupported", spd=["SF-202507-002591"])
    second = _case("SPD-2", "supported", spd=["SF-202507-002591"])
    gate = MagicMock()
    gate.evaluate.side_effect = [
        MagicMock(status=SpdGateStatus.UNSUPPORTED, message="not supported"),
        MagicMock(status=SpdGateStatus.SUPPORTED, message="supported"),
    ]
    runner = _runner(spd_feature_gate=gate)
    runner._case_registry_by_index = {0: first, 1: second}
    runner._case_instance_meta = {0: ("SPD-2", 1), 1: ("SPD-2", 2)}
    runner._execute_step = MagicMock(return_value=MagicMock(status="passed"))
    runner._run_setup = MagicMock(return_value=(True, []))
    runner._run_teardown = MagicMock()

    skipped = runner.run_case(first)
    passed = runner.run_case(second)

    assert skipped.status == CaseStatus.SKIPPED
    assert passed.status == CaseStatus.PASSED
    assert runner._execute_step.call_count == 1


def test_instance_contexts_are_distinct_for_screenshot_and_recording():
    first, second = _case("CTX-1", "one"), _case("CTX-1", "two")
    screenshots, recordings = MagicMock(), MagicMock()
    runner = _runner(screenshot_manager=screenshots, screen_record_manager=recordings)
    runner._case_registry_by_index = {0: first, 1: second}
    runner._case_instance_meta = {0: ("CTX-1", 1), 1: ("CTX-1", 2)}
    runner._evaluate_spd_gate = MagicMock(return_value=None)
    runner._reset_to_home = MagicMock()
    runner._execute_step = MagicMock(side_effect=lambda step, **_: StepResult(step, StepStatus.PASSED, 0, 0))

    runner.run_case(first)
    runner.run_case(second)

    assert [call.args[0] for call in screenshots.set_context.call_args_list] == [
        "CTX-1__occurrence-1", "CTX-1__occurrence-2"
    ]
    assert recordings.start.call_args_list[0].args[0] == "CTX-1__occurrence-1"
    assert recordings.start.call_args_list[1].args[0] == "CTX-1__occurrence-2"


def test_report_keeps_duplicate_results_and_occurrences():
    cases = [_case("R-1", "one"), _case("R-1", "two")]
    results = [CaseResult(c, CaseStatus.PASSED, [], 0, duplicate_case_id=True, duplicate_occurrence=i) for i, c in enumerate(cases, 1)]
    suite = TestSuite("s", cases)
    data = TestReporter._suite_result_to_dict(MagicMock(suite=suite, case_results=results, total=2, passed=2, failed=0, error=0, skipped=0, duration=0, started_at=None, finished_at=None))
    assert [r["case_id"] for r in data["case_results"]] == ["R-1", "R-1"]
    assert [r["duplicate_occurrence"] for r in data["case_results"]] == [1, 2]


def test_strict_loader_still_reports_duplicate_and_other_schema_errors():
    cases = [_case("L-1", "one"), _case("L-1", "two"), TestCase("L-3", "bad", [TestStep("")], timeout=-1)]
    errors = TestCaseLoader().validate_suite(TestSuite("s", cases))
    assert any("重复" in error for error in errors)
    assert any("timeout" in error for error in errors)
    assert any("action" in error for error in errors)


def test_case_reference_duplicate_id_is_rejected_as_ambiguous():
    first, second = _case("REF-1", "one"), _case("REF-1", "two")
    runner = _runner()
    runner._case_registry = {"REF-1": second}
    runner._case_registry_ambiguous = {"REF-1"}
    with pytest.raises(ValueError, match="歧义|重复"):
        runner._run_case_ref("@case:REF-1", timeout=10)


@pytest.mark.parametrize("skip_first", [False, True])
def test_suite_dispatch_preserves_instances(monkeypatch, tmp_path, skip_first):
    first, second = _case("DUP", "first"), _case("DUP", "second")
    suite = TestSuite("duplicates", [first, second])
    monkeypatch.setattr(TestCaseLoader, "load_suite", lambda *_: suite)
    runner = _runner()
    runner.config.output_dir = str(tmp_path)
    runner._evaluate_spd_gate = MagicMock(side_effect=lambda c: CaseResult(c, CaseStatus.SKIPPED, [], 0) if skip_first and c is first else None)
    runner.run_case = MagicMock(side_effect=lambda c: CaseResult(c, CaseStatus.PASSED, [], 0))
    result = runner.run_suite(str(tmp_path / "suite.yaml"))
    calls = [call.args[0] for call in runner.run_case.call_args_list]
    expected = [second] if skip_first else [first, second]
    assert len(calls) == len(expected)
    assert all(actual is wanted for actual, wanted in zip(calls, expected))
    assert [r.case.id for r in result.case_results] == ["DUP", "DUP"]
    assert [r.duplicate_occurrence for r in result.case_results] == [1, 2]
    assert all(r.duplicate_case_id is True for r in result.case_results)
    assert result.skipped == int(skip_first)
    assert result.passed == 2 - int(skip_first)
    import json
    report = json.loads((tmp_path / "report.json").read_text(encoding="utf-8"))
    assert [r["case_name"] for r in report["case_results"]] == ["first", "second"]
    assert [r["duplicate_occurrence"] for r in report["case_results"]] == [1, 2]
    assert all(r["duplicate_case_id"] is True for r in report["case_results"])
    with pytest.raises(ValueError, match="歧义"):
        runner._run_case_ref("@case:DUP", 10)


@pytest.mark.parametrize("invalid", ["action", "timeout"])
def test_suite_rejects_other_validation_errors(monkeypatch, tmp_path, invalid):
    from autoglm_test.exceptions import SuiteLoadError
    cases = [_case("DUP", "first"), _case("DUP", "second")]
    if invalid == "action":
        cases[1].steps[0].action = ""
    else:
        cases[1].timeout = -1
    monkeypatch.setattr(TestCaseLoader, "load_suite", lambda *_: TestSuite("s", cases))
    runner = _runner()
    runner.run_case = MagicMock()
    with pytest.raises(SuiteLoadError, match=invalid):
        runner.run_suite(str(tmp_path / "suite.yaml"))
    runner.run_case.assert_not_called()
