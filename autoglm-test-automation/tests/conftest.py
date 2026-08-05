"""AutoGLM 测试系统公共 fixtures"""

import pytest

from autoglm_test.models import (
    Priority,
    StepStatus,
    CaseStatus,
    TestStep,
    TestCase,
    TestSuite,
    AssertResult,
    StepResult,
    CaseResult,
    SuiteResult,
    RunnerConfig,
)


@pytest.fixture
def sample_step():
    """创建一个示例测试步骤"""
    return TestStep(action="点击搜索框", assertion="搜索框已激活")


@pytest.fixture
def sample_case(sample_step):
    """创建一个示例测试用例"""
    return TestCase(
        id="TC001",
        name="搜索功能测试",
        steps=[sample_step],
        priority=Priority.P0,
        tags=["搜索", "核心流程"],
        timeout=120,
    )


@pytest.fixture
def sample_suite(sample_case):
    """创建一个示例测试套件"""
    return TestSuite(
        name="小红书搜索功能测试",
        cases=[sample_case],
        description="验证搜索核心流程",
    )


@pytest.fixture
def sample_runner_config():
    """创建一个示例执行配置"""
    return RunnerConfig(
        output_dir="test_results",
        max_retries=1,
        stop_on_failure=False,
    )
