"""AutoGLM 测试系统公共 fixtures"""

import pytest


def pytest_configure(config):
    """注册自定义 marker，避免 PytestUnknownMarkWarning。

    这两个 marker 供 test_runner.py 的 _no_real_device_io fixture 使用：
    该 fixture 默认挡掉"会碰真实设备"的行为（录屏子进程、用例前归位、真实 sleep），
    少数测试需要保留其中某项才能验到自己的目标，用 marker 按需退出。
    """
    config.addinivalue_line(
        "markers",
        "real_sleep: 保留真实 time.sleep（超时类测试靠它撑过 timeout 触发超时分支）",
    )
    config.addinivalue_line(
        "markers",
        "real_home_reset: 保留 case_home_reset 默认开启（要验归位确实被调用）",
    )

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
