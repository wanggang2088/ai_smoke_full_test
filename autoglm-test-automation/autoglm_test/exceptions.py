"""AutoGLM 测试系统自定义异常类"""


class CaseValidationError(Exception):
    """用例校验失败时抛出"""
    pass


class SuiteLoadError(Exception):
    """套件加载失败时抛出"""
    pass


class DeviceConnectionError(Exception):
    """ADB 设备连接失败时抛出"""
    pass


class AssertionCheckError(Exception):
    """断言校验过程异常时抛出"""
    pass


class StepTimeoutError(Exception):
    """步骤执行超时时抛出"""
    pass
