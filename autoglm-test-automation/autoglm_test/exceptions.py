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


class ManualInterventionRequired(Exception):
    """模型请求人工接管（登录 / 验证码 / 敏感操作确认）时抛出。

    **为什么要抛异常而不是等人**：phone_agent 的默认回调是 `input()` 阻塞
    （`actions/handler.py::_default_takeover`），自动化跑到这里会挂住直到有人按回车。
    实测线上现象：设备未登录 Infinix ID → 模型发 `Take_over` 动作 →
    日志停在 "Press Enter after completing manual operation..." 不再前进。

    抛异常让该步骤判失败并继续下一条用例；归因上属**环境未就绪**
    （platform_failure），不是被测代码的问题，所以不该拦门禁 —— 由
    failure_classifier 按异常信息归类。
    """
    pass
