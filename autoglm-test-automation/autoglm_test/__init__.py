"""AutoGLM 用例自动化测试系统

基于 AutoGLM-Phone 视觉语言大模型的手机端用例自动化测试框架。
"""

from autoglm_test.models import (
    Priority,
    StepStatus,
    CaseStatus,
    TestStep,
    TestCase,
    TestSuite,
    Screenshot,
    AssertResult,
    StepResult,
    CaseResult,
    SuiteResult,
    RunnerConfig,
)
from autoglm_test.exceptions import (
    CaseValidationError,
    SuiteLoadError,
    DeviceConnectionError,
    AssertionCheckError,
    StepTimeoutError,
)
from autoglm_test.loader import TestCaseLoader
from autoglm_test.screenshot import ScreenshotManager
from autoglm_test.screen_record import ScreenRecordManager, RecordRetention, RecordInfo
from autoglm_test.assertion import AssertionChecker
from autoglm_test.runner import TestRunner
from autoglm_test.reporter import TestReporter
from autoglm_test.filter import filter_cases
from autoglm_test.screenshot_diagnostics import (
    ScreenshotDiagnostics,
    ScreenshotDiagnosis,
)
from autoglm_test.api_probe import APIProbe, APIProbeResult
from autoglm_test.agent_telemetry import AgentTelemetry, sanitize_action_result
from autoglm_test.diagnostic_artifact import (
    DiagnosticArtifact,
    ArtifactWriteResult,
    write_artifact,
)

__all__ = [
    "Priority",
    "StepStatus",
    "CaseStatus",
    "TestStep",
    "TestCase",
    "TestSuite",
    "Screenshot",
    "AssertResult",
    "StepResult",
    "CaseResult",
    "SuiteResult",
    "RunnerConfig",
    "CaseValidationError",
    "SuiteLoadError",
    "DeviceConnectionError",
    "AssertionCheckError",
    "StepTimeoutError",
    "TestCaseLoader",
    "ScreenshotManager",
    "ScreenRecordManager",
    "RecordRetention",
    "RecordInfo",
    "AssertionChecker",
    "TestRunner",
    "TestReporter",
    "filter_cases",
    "ScreenshotDiagnostics",
    "ScreenshotDiagnosis",
    "APIProbe",
    "APIProbeResult",
    "AgentTelemetry",
    "sanitize_action_result",
    "DiagnosticArtifact",
    "ArtifactWriteResult",
    "write_artifact",
]
