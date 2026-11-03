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
    config.addinivalue_line(
        "markers",
        "real_crash_evidence: 保留 Crash/ANR 证据采集（不设 AUTOGLM_CRASH_EVIDENCE=0）",
    )
    config.addinivalue_line(
        "markers",
        "real_freeze_guard: 保留归位后的设备卡死检测（不设 AUTOGLM_FREEZE_GUARD=0）",
    )


@pytest.fixture(autouse=True)
def _freeze_guard_default_off(request, monkeypatch):
    """默认关闭归位后的设备卡死检测（AUTOGLM_FREEZE_GUARD=0）。

    卡死检测在 run_case 归位后真调 adb（dumpsys window displays），存量 run_case /
    run_suite 测试大多只桩掉了 _reset_to_home、没替换 _adb_run，开着就会碰真机 adb。
    与 _crash_evidence_default_off 同一先例；要验检测本身的测试用
    ``@pytest.mark.real_freeze_guard`` 退出。
    """
    if "real_freeze_guard" in request.keywords:
        monkeypatch.delenv("AUTOGLM_FREEZE_GUARD", raising=False)
        monkeypatch.delenv("AUTOGLM_FREEZE_GUARD_REBOOT", raising=False)
    else:
        monkeypatch.setenv("AUTOGLM_FREEZE_GUARD", "0")


@pytest.fixture(autouse=True)
def _crash_evidence_default_off(request, monkeypatch):
    """默认关闭 Crash/ANR 证据采集（AUTOGLM_CRASH_EVIDENCE=0）。

    证据采集在 run_case 内会真调 adb（date / logcat / dumpsys dropbox / 前台采样），
    存量 run_case / run_suite 测试大多没替换 _adb_capture，开着就会碰真机 adb。
    与 test_runner.py 桩掉 _reset_to_home 同一先例。要验采集本身的测试用
    ``@pytest.mark.real_crash_evidence`` 退出（delenv，回到 RunnerConfig 默认值）。
    Tap Guard / Early Stop 不在这里关：存量 MagicMock agent 走自动降级，开关默认
    开启时的兼容性由全量测试实际覆盖。
    """
    if "real_crash_evidence" in request.keywords:
        monkeypatch.delenv("AUTOGLM_CRASH_EVIDENCE", raising=False)
    else:
        monkeypatch.setenv("AUTOGLM_CRASH_EVIDENCE", "0")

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
