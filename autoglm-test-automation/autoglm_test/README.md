# AutoGLM 用例自动化测试系统

基于 [Open-AutoGLM](../../07-参考/Open-AutoGLM/) 视觉语言大模型的手机端用例自动化测试框架。通过 YAML 定义测试用例，利用 PhoneAgent 驱动手机执行自然语言操作，并通过大模型视觉能力进行断言验证，最终生成结构化测试报告。

## 核心理念

将传统 UI 自动化测试中 **"定位元素 → 操作 → 断言"** 的范式，替换为 **"自然语言描述操作 → 大模型理解屏幕 → 自然语言断言"** 的范式，大幅降低用例编写和维护成本。

## 系统架构

```
YAML 用例文件
    ↓
TestCaseLoader（加载 & 校验）
    ↓
TestRunner（执行引擎）
    ├── PhoneAgent（Open-AutoGLM 手机操作代理）
    ├── AssertionChecker（大模型视觉断言）
    ├── ScreenshotManager（截图管理 — 给AI断言用，每step触发）
    ├── ScreenRecordManager（录屏管理 — 给人回放用，每case触发）
    └── TestReporter（HTML/JSON 报告，含录屏链接）
```

## 快速开始

### 环境要求

- Python 3.11+
- ADB 已安装并在 PATH 中
- Android 设备已通过 ADB 连接
- Open-AutoGLM 已安装（用于 PhoneAgent，安装方式: `pip install -e ../../07-参考/Open-AutoGLM/`）

### 安装依赖

```bash
pip install pyyaml jinja2
```

### 配置 API Key

方式一：创建 `.env` 文件（推荐，Windows/Linux 通用）

```bash
# 在项目根目录复制模板
cp .env.example .env
# 编辑 .env，填入实际的 API Key
```

`.env` 文件内容：
```
AUTOGLM_API_KEY=your-api-key-here
```

方式二：通过系统环境变量

```bash
# Linux/macOS
export AUTOGLM_API_KEY="your-api-key"

# Windows CMD
set AUTOGLM_API_KEY=your-api-key

# Windows PowerShell
$env:AUTOGLM_API_KEY="your-api-key"
```

优先级：系统环境变量 > `.env` 文件（`.env` 不会覆盖已有的环境变量）。

### 编写测试用例

创建 YAML 文件定义测试套件：

```yaml
suite:
  name: "小红书搜索功能测试"
  description: "验证搜索核心流程"
  setup:
    - action: "返回手机桌面"
  teardown:
    - action: "返回手机桌面"

cases:
  - id: "TC001"
    name: "搜索关键词并查看结果"
    priority: P0
    tags: ["搜索", "核心流程"]
    timeout: 120
    setup:
      - action: "打开小红书"
        assertion: "小红书首页已打开"
    steps:
      - action: "点击搜索框"
        assertion: "搜索输入框已激活"
      - action: "输入'美食攻略'并搜索"
        assertion: "显示了与美食攻略相关的搜索结果"
    teardown:
      - action: "关闭小红书"
```

### 执行测试

方式一：跨平台 Python 脚本（推荐）

```bash
# Windows / Linux / macOS 通用
python run_test.py test_cases/example_suite.yaml
python run_test.py test_cases/example_suite.yaml --tags 搜索 --priority P0
```

方式二：平台专用脚本

```bash
# Linux/macOS
chmod +x run_test.sh
./run_test.sh test_cases/example_suite.yaml

# Windows
run_test.bat test_cases\example_suite.yaml
```

方式三：Python 模块方式

```bash
py -m autoglm_test run test_cases/example_suite.yaml

# 指定设备
py -m autoglm_test run test_cases/example_suite.yaml --device-id emulator-5554

# 按标签过滤
py -m autoglm_test run test_cases/example_suite.yaml --tags 搜索,核心流程

# 按优先级过滤
py -m autoglm_test run test_cases/example_suite.yaml --priority P0,P1

# 失败时停止
py -m autoglm_test run test_cases/example_suite.yaml --stop-on-failure

# 指定输出目录
py -m autoglm_test run test_cases/example_suite.yaml --output test_results/run_001
```

### 编程接口

```python
from autoglm_test import TestRunner, RunnerConfig, Priority

config = RunnerConfig(
    device_id="emulator-5554",
    output_dir="test_results",
    max_retries=1,
    stop_on_failure=False,
    tags_filter=["核心流程"],
    priority_filter=[Priority.P0],
)

runner = TestRunner(config=config)
result = runner.run_suite("test_cases/example_suite.yaml")

print(f"总计: {result.total}, 通过: {result.passed}, 失败: {result.failed}")
```

## YAML 用例格式

### 套件结构

| 字段 | 类型 | 必填 | 说明 |
|------|------|------|------|
| `suite.name` | string | 是 | 套件名称 |
| `suite.description` | string | 否 | 套件描述 |
| `suite.setup` | list[step] | 否 | 套件级前置步骤 |
| `suite.teardown` | list[step] | 否 | 套件级后置步骤 |
| `cases` | list[case] | 是 | 用例列表（至少一个） |

### 用例结构

| 字段 | 类型 | 必填 | 默认值 | 说明 |
|------|------|------|--------|------|
| `id` | string | 是 | — | 用例 ID（套件内唯一） |
| `name` | string | 是 | — | 用例名称 |
| `priority` | P0/P1/P2/P3 | 否 | P1 | 优先级 |
| `tags` | list[string] | 否 | [] | 标签列表 |
| `timeout` | int | 否 | 300 | 用例超时（秒） |
| `setup` | list[step] | 否 | [] | 用例级前置步骤 |
| `steps` | list[step] | 是 | — | 测试步骤列表 |
| `teardown` | list[step] | 否 | [] | 用例级后置步骤 |

### 步骤结构

| 字段 | 类型 | 必填 | 默认值 | 说明 |
|------|------|------|--------|------|
| `action` | string | 是 | — | 自然语言操作描述 |
| `assertion` | string | 否 | null | 自然语言断言描述 |
| `timeout` | int | 否 | 60 | 步骤超时（秒） |
| `screenshot_before` | bool | 否 | false | 执行前截图 |
| `screenshot_after` | bool | 否 | true | 执行后截图 |

### 优先级说明

| 优先级 | 含义 | 适用场景 |
|--------|------|----------|
| P0 | 冒烟级 | 核心流程，每次构建必须通过 |
| P1 | 核心功能 | 主要功能验证 |
| P2 | 一般功能 | 次要功能和边界场景 |
| P3 | 边缘场景 | 低频场景和兼容性测试 |

## CLI 参数

```
py -m autoglm_test run <suite_path> [options]
```

| 参数 | 说明 | 示例 |
|------|------|------|
| `suite_path` | YAML 套件文件路径 | `test_cases/example.yaml` |
| `--device-id` | ADB 设备 ID | `emulator-5554` |
| `--tags` | 按标签过滤（逗号分隔） | `搜索,核心流程` |
| `--priority` | 按优先级过滤（逗号分隔） | `P0,P1` |
| `--stop-on-failure` | 首个用例失败后停止 | — |
| `--output` | 输出目录（默认 `test_results`） | `results/run_001` |

## 执行流程

1. 加载 YAML 套件文件并校验
2. 按标签/优先级过滤用例
3. 执行套件级 setup
4. 逐个执行用例：
   - 执行用例级 setup
   - 按顺序执行步骤（PhoneAgent 驱动操作 + 大模型断言）
   - 步骤失败则终止当前用例，按配置重试
   - 执行用例级 teardown（始终执行）
5. 执行套件级 teardown（始终执行）
6. 生成 HTML + JSON 测试报告

## 错误处理

| 场景 | 处理方式 |
|------|----------|
| ADB 设备断连 | 当前步骤标记 ERROR，尝试重连（最多 3 次），失败则跳过剩余用例 |
| API 超时/错误 | 当前步骤标记 ERROR，按 `max_retries` 重试用例 |
| 断言失败 | 当前步骤标记 FAILED，终止用例剩余步骤 |
| PhoneAgent 步数超限 | 当前步骤标记 ERROR，记录"操作步数超限" |
| 步骤超时 | 终止步骤，标记 ERROR |

## 测试报告

执行完成后在输出目录生成：

- `report.html` — 可视化 HTML 报告，包含套件统计、用例详情、失败截图和断言解释
- `report.json` — 结构化 JSON 报告，包含完整执行数据

## 项目结构

```
autoglm_test/
├── __init__.py          # 包入口，导出公共 API
├── __main__.py          # CLI 命令行接口
├── models.py            # 核心数据模型
├── exceptions.py        # 自定义异常
├── loader.py            # YAML 用例加载器
├── filter.py            # 用例过滤
├── runner.py            # 测试执行引擎
├── assertion.py         # 大模型断言校验器
├── screenshot.py        # 截图管理器（每step，给AI断言用）
├── screen_record.py     # 录屏管理器（每case，给人回放用）
├── reporter.py          # 报告生成器
└── templates/
    └── report.html      # HTML 报告模板
tests/
├── conftest.py          # 公共 fixtures
├── test_loader.py       # 加载器测试
├── test_filter.py       # 过滤器测试
├── test_assertion.py    # 断言校验测试
├── test_screenshot.py   # 截图管理测试
├── test_runner.py       # 执行引擎测试
├── test_reporter.py     # 报告生成测试
├── test_cli.py          # CLI 测试
└── test_integration.py  # 端到端集成测试
test_cases/
└── example_suite.yaml   # 示例测试套件
```

## 运行测试

```bash
py -m pytest -v
```
