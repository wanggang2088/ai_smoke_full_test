"""端到端集成测试

验证完整流程: 加载 YAML 套件 → 过滤用例 → 执行(mock agent) → 断言校验 → 生成报告
需求: 4.1, 4.5, 5.1, 10.1, 10.2, 13.1
"""

from __future__ import annotations

import json
import os
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from autoglm_test import (
    TestRunner,
    TestReporter,
    filter_cases,
    CaseStatus,
    Priority,
    RunnerConfig,
    StepStatus,
)
from autoglm_test.assertion import AssertionChecker
from autoglm_test.models import AssertResult
from autoglm_test.runner import AgentResult
from autoglm_test.screenshot import ScreenshotManager


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

EXAMPLE_SUITE_PATH = os.path.join(
    os.path.dirname(os.path.dirname(__file__)), "test_cases", "example_suite.yaml"
)


def _mock_agent(steps: int = 2) -> MagicMock:
    """创建 mock PhoneAgent，返回指定 steps 的 AgentResult。"""
    agent = MagicMock()
    agent.run.return_value = AgentResult(steps=steps)
    return agent


def _mock_model_client(passed: bool = True) -> MagicMock:
    """创建 mock ModelClient，返回有效的断言 JSON。"""
    client = MagicMock()
    resp = SimpleNamespace(
        raw_content=json.dumps({
            "passed": passed,
            "confidence": 0.92,
            "explanation": "断言校验通过" if passed else "断言校验失败",
        })
    )
    client.request.return_value = resp
    return client


def _mock_screenshot_manager() -> MagicMock:
    """创建 mock ScreenshotManager。"""
    mgr = MagicMock(spec=ScreenshotManager)
    shot = SimpleNamespace(path="/tmp/mock_shot.png", base64_content="bW9jaw==")
    mgr.capture.return_value = shot
    mgr.get_latest.return_value = shot
    return mgr


def _build_runner(
    agent=None,
    model_client=None,
    output_dir="test_results",
    stop_on_failure=False,
    tags_filter=None,
    priority_filter=None,
    max_retries=0,
) -> TestRunner:
    """构建带 mock 依赖的 TestRunner。"""
    config = RunnerConfig(
        output_dir=output_dir,
        max_retries=max_retries,
        stop_on_failure=stop_on_failure,
        tags_filter=tags_filter,
        priority_filter=priority_filter,
    )
    ag = agent or _mock_agent()
    mc = model_client or _mock_model_client(passed=True)
    checker = AssertionChecker(model_client=mc)
    mgr = _mock_screenshot_manager()
    runner = TestRunner(
        config=config,
        agent=ag,
        assertion_checker=checker,
        screenshot_manager=mgr,
    )

    # 把 adb 也挡掉，让这组集成测试真正与设备无关。
    #
    # 为什么必须挡：agent / model / screenshot 都 mock 了，看起来已经是纯内存流程，
    # 但套件级 setup 里的 `@adb:home` 走 _run_adb_shortcut → _adb_run，**绕过 mock 的
    # agent 直接打真 adb**。本机没插手机（或手机 offline）时套件 setup 失败 →
    # 按需求 4.2 把所有用例标 SKIPPED → `assert result.skipped == 0` 必然失败。
    # 实测就是这样：手机 online 时这组测试绿，掉成 offline 就红，与被测代码无关。
    #
    # 这组测试要验的是「加载 → 过滤 → 执行 → 断言 → 报告」的串接，不是 adb，
    # 所以直接把 _adb_run 与弹窗清理短路掉，不引入设备依赖。
    runner._adb_run = lambda args, timeout, action: ""       # type: ignore[method-assign]
    runner._dismiss_popups = lambda timeout, action: 0       # type: ignore[method-assign]
    return runner


# ---------------------------------------------------------------------------
# 集成测试: 完整流程 (加载 → 过滤 → 执行 → 断言 → 报告)
# ---------------------------------------------------------------------------


class TestFullFlow:
    """端到端完整流程测试。"""

    def test_load_execute_report(self, tmp_path):
        """加载真实 YAML → 执行所有用例 → 生成报告，验证统计正确。"""
        runner = _build_runner(output_dir=str(tmp_path))
        result = runner.run_suite(EXAMPLE_SUITE_PATH)

        # 套件包含用例（数量取决于 YAML 文件）
        assert result.total >= 1
        assert result.total == result.passed + result.failed + result.error + result.skipped
        assert result.failed == 0
        assert result.error == 0
        assert result.skipped == 0
        assert result.duration >= 0
        assert result.started_at is not None
        assert result.finished_at is not None
        assert result.started_at <= result.finished_at

        # 每个用例都有步骤结果
        for cr in result.case_results:
            assert cr.status == CaseStatus.PASSED
            assert len(cr.step_results) > 0

    def test_suite_result_statistics_consistent(self, tmp_path):
        """SuiteResult 统计一致性: total == passed + failed + error + skipped。"""
        runner = _build_runner(output_dir=str(tmp_path))
        result = runner.run_suite(EXAMPLE_SUITE_PATH)

        assert result.total == (
            result.passed + result.failed + result.error + result.skipped
        )
        assert result.total == len(result.case_results)

    def test_reports_generated(self, tmp_path):
        """执行后应生成 HTML 和 JSON 报告。"""
        runner = _build_runner(output_dir=str(tmp_path))
        result = runner.run_suite(EXAMPLE_SUITE_PATH)

        # 手动生成报告（run_suite 不自动调用 reporter.generate）
        reporter = TestReporter(str(tmp_path))
        for cr in result.case_results:
            reporter.add_case_result(cr)
        reporter.generate(result)

        assert (tmp_path / "report.html").exists()
        assert (tmp_path / "report.json").exists()

    def test_report_content_has_case_names(self, tmp_path):
        """报告内容应包含 YAML 中定义的用例名称和套件名称。"""
        runner = _build_runner(output_dir=str(tmp_path))
        result = runner.run_suite(EXAMPLE_SUITE_PATH)

        # 从执行结果中获取实际的套件名和用例名（不硬编码）
        suite_name = result.suite.name
        expected_case_names = [cr.case.name for cr in result.case_results]

        reporter = TestReporter(str(tmp_path))
        for cr in result.case_results:
            reporter.add_case_result(cr)
        reporter.generate(result)

        # 检查 JSON 报告
        data = json.loads((tmp_path / "report.json").read_text(encoding="utf-8"))
        assert data["suite_name"] == suite_name
        assert data["total"] == len(expected_case_names)
        json_case_names = [c["case_name"] for c in data["case_results"]]
        for name in expected_case_names:
            assert name in json_case_names

        # 检查 HTML 报告
        html = (tmp_path / "report.html").read_text(encoding="utf-8")
        assert suite_name in html
        for name in expected_case_names:
            assert name in html

    def test_report_statistics_in_json(self, tmp_path):
        """JSON 报告应包含正确的统计信息。"""
        runner = _build_runner(output_dir=str(tmp_path))
        result = runner.run_suite(EXAMPLE_SUITE_PATH)

        reporter = TestReporter(str(tmp_path))
        for cr in result.case_results:
            reporter.add_case_result(cr)
        reporter.generate(result)

        data = json.loads((tmp_path / "report.json").read_text(encoding="utf-8"))
        assert data["total"] == data["passed"] + data["failed"] + data["error"] + data["skipped"]
        assert data["duration"] >= 0


# ---------------------------------------------------------------------------
# 集成测试: 带过滤的流程
# ---------------------------------------------------------------------------


class TestFilteredFlow:
    """带标签/优先级过滤的集成测试。"""

    def test_filter_by_tags(self, tmp_path):
        """按标签过滤: 仅执行包含匹配标签的用例。

        标签**从套件里推导**，不写死。原先硬编码 `核心流程`，而 example_suite.yaml
        的标签后来改成了 设置/语言切换/基础功能/电话… —— 过滤结果为空、
        `assert result.total >= 1` 每次都失败，且失败信息看不出真因是"套件里没这个标签"。
        改成挑一个「存在但不覆盖全部用例」的标签：既验证筛出了东西、也验证筛掉了东西，
        以后套件内容再改也不会漂。
        """
        from collections import Counter

        from autoglm_test.loader import TestCaseLoader

        suite = TestCaseLoader().load_suite(EXAMPLE_SUITE_PATH)
        total_cases = len(suite.cases)
        counts = Counter(tag for case in suite.cases for tag in case.tags)
        partial = sorted(t for t, n in counts.items() if 0 < n < total_cases)
        assert partial, "example_suite.yaml 里没有「只有部分用例带」的标签，无法验证过滤"
        tag = partial[0]                    # 排序取首个，保证可复现
        expected = counts[tag]

        runner = _build_runner(output_dir=str(tmp_path), tags_filter=[tag])
        result = runner.run_suite(EXAMPLE_SUITE_PATH)

        assert result.total == expected     # 筛出的条数与套件里实际数量一致
        assert result.total < total_cases   # 确实筛掉了东西，不是全量放过
        for cr in result.case_results:
            assert tag in cr.case.tags

    def test_filter_by_priority(self, tmp_path):
        """按优先级过滤: 仅执行 P0 用例。"""
        runner = _build_runner(
            output_dir=str(tmp_path),
            priority_filter=[Priority.P0],
        )
        result = runner.run_suite(EXAMPLE_SUITE_PATH)

        # 所有返回的用例都应是 P0
        assert result.total >= 1
        for cr in result.case_results:
            assert cr.case.priority == Priority.P0

    def test_filter_no_match(self, tmp_path):
        """过滤无匹配时应返回空结果。"""
        runner = _build_runner(
            output_dir=str(tmp_path),
            tags_filter=["不存在的标签"],
        )
        result = runner.run_suite(EXAMPLE_SUITE_PATH)

        assert result.total == 0
        assert result.passed == 0
        assert len(result.case_results) == 0


# ---------------------------------------------------------------------------
# 集成测试: 断言失败场景
# ---------------------------------------------------------------------------


class TestAssertionFailureFlow:
    """断言失败时的完整流程测试。"""

    def test_assertion_failure_marks_case_failed(self, tmp_path):
        """断言失败时用例应标记为 FAILED。"""
        mc = _mock_model_client(passed=False)
        runner = _build_runner(
            output_dir=str(tmp_path),
            model_client=mc,
        )
        result = runner.run_suite(EXAMPLE_SUITE_PATH)

        # 套件 setup 有断言，但 setup 步骤没有 assertion
        # TC001 的 setup 有 assertion，会失败 → ERROR
        # TC002 第二步有 assertion，会失败 → FAILED
        # 具体行为取决于哪个步骤先遇到断言
        has_non_passed = any(
            cr.status != CaseStatus.PASSED for cr in result.case_results
        )
        assert has_non_passed


# ---------------------------------------------------------------------------
# 集成测试: CLI 调用
# ---------------------------------------------------------------------------


class TestCLIIntegration:
    """CLI 命令行集成测试。"""

    def test_cli_run_with_mocks(self, tmp_path):
        """CLI run 命令应能通过 mock 正常执行。"""
        from autoglm_test.__main__ import main

        with patch("autoglm_test.__main__.TestRunner") as MockRunner:
            mock_result = MagicMock()
            mock_result.suite.name = "测试套件"
            mock_result.total = 2
            mock_result.passed = 2
            mock_result.failed = 0
            mock_result.error = 0
            mock_result.skipped = 0
            mock_result.duration = 3.5
            MockRunner.return_value.run_suite.return_value = mock_result

            with patch.dict(os.environ, {"AUTOGLM_API_KEY": "test-key"}):
                with patch("autoglm_test.__main__._check_adb", return_value=True):
                    with patch("autoglm_test.__main__._check_model_api", return_value=True):
                        exit_code = main([
                            "run", EXAMPLE_SUITE_PATH,
                            "--output", str(tmp_path),
                        ])

            assert exit_code == 0
            MockRunner.return_value.run_suite.assert_called_once_with(
                EXAMPLE_SUITE_PATH
            )

    def test_cli_with_tags_and_priority(self, tmp_path):
        """CLI 带 --tags 和 --priority 参数应正确传递到 config。"""
        from autoglm_test.__main__ import main

        with patch("autoglm_test.__main__.TestRunner") as MockRunner:
            mock_result = MagicMock()
            mock_result.suite.name = "test"
            mock_result.total = 1
            mock_result.passed = 1
            mock_result.failed = 0
            mock_result.error = 0
            mock_result.skipped = 0
            mock_result.duration = 1.0
            MockRunner.return_value.run_suite.return_value = mock_result

            with patch.dict(os.environ, {"AUTOGLM_API_KEY": "key"}):
                with patch("autoglm_test.__main__._check_adb", return_value=True):
                    with patch("autoglm_test.__main__._check_model_api", return_value=True):
                        exit_code = main([
                            "run", EXAMPLE_SUITE_PATH,
                            "--tags", "搜索",
                            "--priority", "P0",
                            "--output", str(tmp_path),
                        ])

            assert exit_code == 0
            config = MockRunner.call_args[1]["config"]
            assert config.tags_filter == ["搜索"]
            assert config.priority_filter == [Priority.P0]


# ---------------------------------------------------------------------------
# 集成测试: 公共 API 导出验证
# ---------------------------------------------------------------------------


class TestPublicAPIExports:
    """验证 autoglm_test 包导出了所有公共 API。"""

    def test_exports_test_runner(self):
        import autoglm_test
        assert hasattr(autoglm_test, "TestRunner")

    def test_exports_test_reporter(self):
        import autoglm_test
        assert hasattr(autoglm_test, "TestReporter")

    def test_exports_filter_cases(self):
        import autoglm_test
        assert hasattr(autoglm_test, "filter_cases")
        assert callable(autoglm_test.filter_cases)

    def test_all_contains_new_exports(self):
        import autoglm_test
        assert "TestRunner" in autoglm_test.__all__
        assert "TestReporter" in autoglm_test.__all__
        assert "filter_cases" in autoglm_test.__all__
