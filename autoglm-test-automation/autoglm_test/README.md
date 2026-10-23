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

## 点击前校验 / 点完即停 / 崩溃证据配置

三项能力默认开启，都是挂在执行链路外侧的旁路：自身出错即退回原行为，不新增失败来源。
主开关 = `RunnerConfig` 字段默认值 + 运行时环境变量覆盖（**环境变量优先**，每步 / 每用例读取一次），
插件不传这些字段时默认值即线上行为。调优参数只走环境变量。

| 名称 | 类型 / 默认 | 作用 |
|------|-------------|------|
| `RunnerConfig.agent_tap_guard` / `AUTOGLM_AGENT_TAP_GUARD` | bool / `True` | 点击前校验（Tap Guard）主开关：Agent 每次 Tap / Double Tap 前只读 dump 控件树，近失点空或点错目标时拦下并把提示回灌给模型 |
| `AUTOGLM_AGENT_TAP_GUARD_MISMATCH` | bool / `True` | 规则 (b)「点错目标」的独立开关（误判风险高于规则 (a) 近失点空） |
| `AUTOGLM_AGENT_TAP_GUARD_MAX_BLOCKS` | int / `2` | 单步最多拦截次数，超出后放行 |
| `AUTOGLM_AGENT_TAP_GUARD_DUMP_TIMEOUT` | int 秒 / `5` | 单次控件树快照（含 `uiautomator dump`）超时，超时即放行。真机实测 dump 3.0–3.2s、整段 3.3–4.0s，低于 4 会几乎每次 `dump_timeout` |
| `AUTOGLM_AGENT_TAP_GUARD_SYSBAR_TOP` / `AUTOGLM_AGENT_TAP_GUARD_SYSBAR_BOTTOM` | float / `0.04`、`0.06` | 系统栏放行带（按长边比例）；(0,1) 外回退默认 |
| `RunnerConfig.agent_early_stop` / `AUTOGLM_AGENT_EARLY_STOP` | bool / `True` | 点完即停（Early Stop）主开关：Agent 每个动作后用本步断言只读探测，目标态已满足即结束本步 |
| `AUTOGLM_AGENT_EARLY_STOP_MIN_CONFIDENCE` | float / `0.8` | 触发早停的最低置信度；(0,1) 外回退默认，且不低于业务门槛 0.6 |
| `AUTOGLM_AGENT_EARLY_STOP_MAX_PROBES` | int / `2` | 每步额外裁判调用上限 |
| `AUTOGLM_AGENT_EARLY_STOP_PROBE_TIMEOUT` | int 秒 / `8` | 单次探测封顶 |
| `AUTOGLM_AGENT_EARLY_STOP_THROTTLE_SEC` | int 秒 / `60` | 限流熔断窗口：窗口内出现过 429 就不做视觉探测 |
| `AUTOGLM_AGENT_EARLY_STOP_SETTLE_MS` | int 毫秒 / `0` | 探测前额外等待（tap 自带 1s 延迟） |
| `AUTOGLM_AGENT_HOOK_GRACE_CAP` | int 秒 / `30` | 单次 Agent 调用内校验 / 探测开销的补偿上限；超出后不再做新的校验 / 探测 |
| `RunnerConfig.crash_evidence` / `AUTOGLM_CRASH_EVIDENCE` | bool / `True` | 崩溃证据主开关：用例结束后只读采集 `logcat -b crash` 与 `dumpsys dropbox`，被测包 / system_server 有判定性 crash / ANR 时改判 FAILED。**不执行 `logcat -c`** |
| `AUTOGLM_CRASH_EVIDENCE_BUDGET_SEC` | int 秒 / `20` | 单用例采集总预算（重试前预采集与最终采集共享） |
| `AUTOGLM_CRASH_EVIDENCE_START_GRACE_SEC` | int 秒 / `20` | 窗口起点后的宽限期：只有 dropbox 头行时间的 ANR / native 事件落在其中时不作判定依据 |

> **整数参数不接受 0**：上表 int 类参数对 `0` 与负数一律回退默认值、不告警，
> 例如 `AUTOGLM_AGENT_EARLY_STOP_MAX_PROBES=0` **不会**关闭早停。
> 关闭请用主开关 `AUTOGLM_AGENT_TAP_GUARD=0` / `AUTOGLM_AGENT_EARLY_STOP=0` / `AUTOGLM_CRASH_EVIDENCE=0`，
> 规则 (b) 用 `AUTOGLM_AGENT_TAP_GUARD_MISMATCH=0`。（`SETTLE_MS` 默认就是 0，写 0 等于默认。）

### report.json 中的附加键

**步骤级**（每个步骤恒定输出扁平键，与 `fallback_used` 同写法）：

- `tap_guard_blocked: int` —— 本步实际拦下的点击次数（不含预算耗尽后放行）；
- `early_stopped: bool` —— 本步是否触发点完即停。

明细在 `metadata` 中，只在"有事可记"时写入，普通步骤 `metadata` 保持原值：

| 子键 | 键 | 含义 |
|------|----|------|
| `metadata.tap_guard` | `n` / `blk` / `skip` / `exh` | 进入校验的点击数 / 实际拦下数 / fail-open 跳过数 / 预算耗尽放行数 |
| | `skip_r` | 跳过原因计数，如 `{"dump_timeout": 1}` |
| | `ev` | ≤2 条事件：`v`（`blocked`/`budget_exhausted`/`skipped`）、`r`（原因码，如 `near_miss`/`target_mismatch`）、`rel`（点击千分比坐标）、`hint`（提示目标中心千分比或 null）、`lbl`（≤20 字标签）、`note`（提示是否已回灌） |
| `metadata.early_stop` | `on` / `off_r` | 是否开启 / 停用原因（如 `multi_action`、`judge_rate_limited`、`probe_timeout`；未停用为 null） |
| | `judge` / `probes` / `hit` | 裁判类型 `visual`/`cmd` / 实际探测次数 / 是否触发早停 |
| | `at` / `conf` / `expl` / `shot` | 仅 `hit` 时：第几个动作后触发 / 置信度 / ≤60 字解释 / 探测截图相对路径 |
| | `skip_r` | 单次探测被跳过的原因计数（`low_budget` / `judge_rate_limited`） |

**用例级** `crash_evidence`：恒有该键，开关关闭或未采集时为 `null`；否则为 ≤768 字节的摘要（不含日志片段），
主要字段：`status`（`ok`/`partial`/`failed`）、`reason`、`window{start,end,clock_skew}`、
`test_packages{包名: [来源]}`、`event_count`、`decisive`、`overridden`、`original_status`、`retry_blocked`、
`events[≤3]{type,package,process,time,summary,source,foreground,is_test_package,decisive}`、
`artifact`（相对 `report.json` 所在目录的正斜杠路径，指向 `evidence/crash_evidence.json`）、`truncated`、`notes`。
完整证据与脱敏后的原始日志在用例截图目录同级的 `evidence/crash_evidence.json`、`evidence/crash_raw.txt`。

**改判用例**会在第一个坏步骤前多一条合成步骤：`action` 为 `[框架] 崩溃/ANR 证据检查`、`executor == "crash_evidence"`、
`assert_result.confidence == 1.0`、`error_message` 以 `CRASH_DETECTED:` 开头，并携带被顶替步骤的最后一张截图。
用例级 `status` 仍只用 `failed`，插件现有归因得到 `business_failed`。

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
