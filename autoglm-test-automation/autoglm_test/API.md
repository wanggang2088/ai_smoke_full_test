# AutoGLM 测试系统 — API 技术文档

## 模块概览

| 模块 | 职责 |
|------|------|
| `autoglm_test.models` | 核心数据模型定义 |
| `autoglm_test.exceptions` | 自定义异常类 |
| `autoglm_test.loader` | YAML 用例加载与校验 |
| `autoglm_test.filter` | 用例过滤 |
| `autoglm_test.runner` | 测试执行引擎 |
| `autoglm_test.assertion` | 大模型视觉断言校验 |
| `autoglm_test.screenshot` | ADB 截图管理 |
| `autoglm_test.reporter` | HTML/JSON 报告生成 |

---

## autoglm_test.models

### 枚举类型

#### Priority

用例优先级枚举。

```python
class Priority(Enum):
    P0 = "P0"  # 冒烟级
    P1 = "P1"  # 核心功能
    P2 = "P2"  # 一般功能
    P3 = "P3"  # 边缘场景
```

#### StepStatus / CaseStatus

步骤和用例的执行状态枚举，值相同：`PASSED`、`FAILED`、`ERROR`、`SKIPPED`。

### 数据类

#### TestStep

单个测试步骤定义。

| 字段 | 类型 | 默认值 | 说明 |
|------|------|--------|------|
| `action` | `str` | — | 自然语言操作描述（必填） |
| `assertion` | `str \| None` | `None` | 自然语言断言描述 |
| `timeout` | `int` | `60` | 步骤超时（秒） |
| `screenshot_before` | `bool` | `False` | 执行前截图 |
| `screenshot_after` | `bool` | `True` | 执行后截图 |

#### TestCase

测试用例定义。

| 字段 | 类型 | 默认值 | 说明 |
|------|------|--------|------|
| `id` | `str` | — | 用例 ID（套件内唯一） |
| `name` | `str` | — | 用例名称 |
| `steps` | `list[TestStep]` | — | 测试步骤列表 |
| `priority` | `Priority` | `P1` | 优先级 |
| `tags` | `list[str]` | `[]` | 标签列表 |
| `timeout` | `int` | `300` | 用例超时（秒） |
| `setup` | `list[TestStep]` | `[]` | 前置步骤 |
| `teardown` | `list[TestStep]` | `[]` | 后置步骤 |

#### TestSuite

测试套件定义。

| 字段 | 类型 | 默认值 | 说明 |
|------|------|--------|------|
| `name` | `str` | — | 套件名称 |
| `cases` | `list[TestCase]` | — | 用例列表 |
| `description` | `str` | `""` | 套件描述 |
| `setup` | `list[TestStep]` | `[]` | 套件级前置步骤 |
| `teardown` | `list[TestStep]` | `[]` | 套件级后置步骤 |

#### AssertResult

断言校验结果。

| 字段 | 类型 | 说明 |
|------|------|------|
| `passed` | `bool` | 断言是否通过 |
| `assertion` | `str` | 原始断言描述 |
| `explanation` | `str` | 模型判断依据 |
| `confidence` | `float` | 置信度 [0.0, 1.0] |
| `screenshot_path` | `str \| None` | 关联截图路径 |

#### StepResult

步骤执行结果。

| 字段 | 类型 | 说明 |
|------|------|------|
| `step` | `TestStep` | 原始步骤定义 |
| `status` | `StepStatus` | 执行状态 |
| `duration` | `float` | 耗时（秒） |
| `agent_steps` | `int` | PhoneAgent 执行步数 |
| `assert_result` | `AssertResult \| None` | 断言结果 |
| `error_message` | `str \| None` | 错误信息 |
| `screenshots` | `list[str]` | 截图路径列表 |

#### CaseResult

用例执行结果。

| 字段 | 类型 | 说明 |
|------|------|------|
| `case` | `TestCase` | 原始用例定义 |
| `status` | `CaseStatus` | 执行状态 |
| `step_results` | `list[StepResult]` | 步骤结果列表 |
| `duration` | `float` | 耗时（秒） |
| `started_at` | `datetime \| None` | 开始时间 |
| `finished_at` | `datetime \| None` | 结束时间 |

#### SuiteResult

套件执行结果。

| 字段 | 类型 | 说明 |
|------|------|------|
| `suite` | `TestSuite` | 原始套件定义 |
| `case_results` | `list[CaseResult]` | 用例结果列表 |
| `duration` | `float` | 总耗时（秒） |
| `total` | `int` | 用例总数 |
| `passed` | `int` | 通过数 |
| `failed` | `int` | 失败数 |
| `error` | `int` | 错误数 |
| `skipped` | `int` | 跳过数 |
| `started_at` | `datetime \| None` | 开始时间 |
| `finished_at` | `datetime \| None` | 结束时间 |

统计一致性保证：`total == passed + failed + error + skipped == len(case_results)`

#### RunnerConfig

执行引擎配置。

| 字段 | 类型 | 默认值 | 说明 |
|------|------|--------|------|
| `model_config` | `Any` | `None` | 模型配置（Open-AutoGLM ModelConfig） |
| `agent_config` | `Any` | `None` | Agent 配置（含 max_steps） |
| `device_id` | `str \| None` | `None` | ADB 设备 ID |
| `output_dir` | `str` | `"test_results"` | 输出目录 |
| `max_retries` | `int` | `1` | 失败重试次数 |
| `stop_on_failure` | `bool` | `False` | 遇到失败是否停止 |
| `tags_filter` | `list[str] \| None` | `None` | 标签过滤 |
| `priority_filter` | `list[Priority] \| None` | `None` | 优先级过滤 |

---

## autoglm_test.exceptions

| 异常类 | 触发场景 |
|--------|----------|
| `CaseValidationError` | 用例校验失败 |
| `SuiteLoadError` | 套件加载失败（文件不存在、YAML 解析错误、schema 不符） |
| `DeviceConnectionError` | ADB 设备连接失败或断连 |
| `AssertionCheckError` | 断言校验过程异常（API 调用失败、JSON 解析失败） |
| `StepTimeoutError` | 步骤执行超时 |

---

## autoglm_test.loader.TestCaseLoader

YAML 用例加载器。

### load_suite(suite_path: str) → TestSuite

加载测试套件文件。

- 参数：`suite_path` — YAML 文件路径
- 返回：`TestSuite` 对象
- 异常：`SuiteLoadError`

### load_case(case_path: str) → TestCase

加载单个用例文件。

- 参数：`case_path` — YAML 文件路径
- 返回：`TestCase` 对象
- 异常：`SuiteLoadError`

### validate(case: TestCase) → list[str]

校验单个用例定义。返回错误信息列表，空列表表示通过。

校验规则：
- `timeout` 必须大于 0
- `action` 不能为空
- 至少包含一个测试步骤

### validate_suite(suite: TestSuite) → list[str]

校验整个套件。额外检查：
- 套件至少包含一个用例
- 用例 ID 不重复

---

## autoglm_test.filter.filter_cases

```python
def filter_cases(
    cases: list[TestCase],
    tags_filter: list[str] | None = None,
    priority_filter: list[Priority] | None = None,
) -> list[TestCase]
```

根据标签和/或优先级过滤用例。

- 标签过滤：用例至少包含一个匹配标签
- 优先级过滤：用例优先级在过滤列表中
- 组合过滤：同时满足两个条件（AND 逻辑）
- 保持原始顺序
- 无匹配时返回空列表

---

## autoglm_test.runner.TestRunner

测试执行引擎。

### \_\_init\_\_(config, agent=None, assertion_checker=None, screenshot_manager=None)

| 参数 | 类型 | 说明 |
|------|------|------|
| `config` | `RunnerConfig` | 执行配置 |
| `agent` | `Any \| None` | PhoneAgent 实例（需实现 `run(action)` 和 `reset()`） |
| `assertion_checker` | `AssertionChecker \| None` | 断言校验器 |
| `screenshot_manager` | `ScreenshotManager \| None` | 截图管理器（默认自动创建） |

### run_suite(suite_path: str) → SuiteResult

执行整个测试套件。

流程：加载 → 过滤 → 套件 setup → 逐个执行用例 → 套件 teardown → 返回结果

关键行为：
- 套件 setup 失败 → 所有用例标记 SKIPPED
- `stop_on_failure=True` 且用例失败 → 剩余用例标记 SKIPPED
- ADB 断连 → 尝试重连（最多 3 次），失败则跳过剩余用例
- 套件 teardown 始终执行

### run_case(case: TestCase) → CaseResult

执行单个用例。

流程：用例 setup → 逐步执行 → 失败重试 → 用例 teardown

关键行为：
- setup 失败 → 用例标记 ERROR，跳过所有步骤
- 步骤失败 → 终止后续步骤
- `max_retries > 0` → 重置 agent，重新执行 setup + 步骤
- teardown 始终执行

---

## autoglm_test.assertion.AssertionChecker

基于大模型视觉能力的断言校验器。

### \_\_init\_\_(model_client)

`model_client` 需实现 `request(messages) → response`，其中 `response` 有 `raw_content` 属性（JSON 字符串）。

### check(screenshot_base64: str, assertion: str) → AssertResult

对屏幕截图执行自然语言断言。

- 构建包含截图和断言描述的 prompt 发送给视觉语言模型
- 解析模型返回的 JSON（`passed`、`confidence`、`explanation`）
- `confidence` 自动 clamp 到 [0.0, 1.0]
- 异常时抛出 `AssertionCheckError`

---

## autoglm_test.screenshot.ScreenshotManager

ADB 截图管理器。

### \_\_init\_\_(output_dir: str, device_id: str | None = None)

### set_context(case_id: str, step_label: str)

设置当前用例/步骤上下文，用于组织目录结构。

### capture(label: str) → Screenshot

通过 ADB 截图并保存。

- 文件名格式：`{YYYYMMDD_HHMMSS}_{label}.png`
- 目录结构：`{output_dir}/screenshots/{case_id}/{step_label}/`
- 异常时抛出 `DeviceConnectionError`

### get_latest() → Screenshot | None

返回最近一次截图，初始为 `None`。

---

## autoglm_test.reporter.TestReporter

测试报告生成器。

### \_\_init\_\_(output_dir: str)

### add_case_result(result: CaseResult)

添加单个用例结果到收集器。

### generate(suite_result: SuiteResult)

生成 HTML 和 JSON 报告到 `output_dir`。

输出文件：
- `{output_dir}/report.html` — 可视化报告（Jinja2 模板渲染）
- `{output_dir}/report.json` — 结构化数据（datetime 序列化为 ISO 格式）

HTML 报告内容：
- 套件统计卡片（总计/通过/失败/错误/跳过）
- 可折叠用例详情
- 步骤状态、耗时、Agent 步数
- 失败断言的模型解释
- 截图（base64 嵌入）

---

## PhoneAgent 协议

TestRunner 接受任何实现以下协议的对象作为 `agent`：

```python
class PhoneAgent(Protocol):
    def run(self, action: str) -> AgentResult: ...
    def reset(self) -> None: ...
```

`AgentResult` 需有 `steps: int` 属性，表示执行的操作步数。

---

## 环境变量

| 变量名 | 说明 |
|--------|------|
| `AUTOGLM_API_KEY` | AutoGLM API 密钥（必需，禁止硬编码在 YAML 中） |
