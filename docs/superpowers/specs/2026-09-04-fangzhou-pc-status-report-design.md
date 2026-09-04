# Fangzhou Smoke Plugin：Agent PC 框架与 Key 状态上报设计

- **日期**：2026-09-04
- **状态**：待用户审阅
- **范围**：在 Agent PC 上采集本机 IPv4 以及插件已识别的 Git/框架、Key 和问题日志信息，汇总写入 NAS 单一 JSON 文件
- **相关插件**：`方舟1.0-研发自测冒烟/04-工具/fangzhou-smoke-plugin`

## 1. 背景与问题

Agent 主机的插件运行在 `D:\aismoke` 工作区上。当前框架更新流程只对已有 Git clone 执行：

```text
git -C D:\aismoke pull --ff-only
```

当 `D:\aismoke` 存在但缺少 `.git` 时，插件会跳过更新并继续使用本地框架代码。当前平台日志能够看到：

```text
[framework-update] 告警: 跳过更新: D:\aismoke 不是 git 仓库（无 .git）；继续使用本地已有框架代码
```

但仅依赖平台日志逐台检索，无法快速得到所有异常 Agent PC 的清单。Key 池缺失、Key 分配失败以及 Git pull 失败也是 Agent 环境问题，需要和机器 IP 一起提供给研发排查。

目标是在插件已经识别到这些问题时，把状态汇总到：

```text
\\10.209.202.200\nas1\rt_resources\fangzhou\pc_status\pc_without_git.json
```

本次不改变现有框架更新和冒烟执行的主流程：上报失败只告警，不能阻断冒烟。

## 2. 目标与非目标

### 2.1 目标

1. 在 Agent PC 上采集可用的非回环 IPv4 地址，加入 NAS JSON 的 `ips` 数组。
2. 记录与 IP 关联的插件问题信息，包括：
   - `D:\aismoke`、`.git`、框架子目录不可访问或缺失；
   - Git pull/fetch/merge 失败、超时、Git 命令不存在及返回错误详情；
   - Key 池缺失、为空、解密/读取/分配失败；
   - `AUTOGLM_API_KEY` 未设置、环境变量兜底及 Key 来源状态；
   - 插件已明确识别的 warning/error 问题日志。
3. 多台 PC 并发写同一个 JSON 时不重复 IP、不破坏 JSON 文件。
4. 记录问题的最近发现时间和重复次数，避免每次插件启动都无限追加相同日志。
5. 对上传消息做统一脱敏：实际 API Key、Git 令牌、密码和 URL 用户信息不得写入 NAS。
6. NAS 不可访问、无权限、锁竞争或写入失败时只在本机告警，插件继续执行原有冒烟流程。

### 2.2 非目标

- 不在插件中自动 `git clone`、初始化 Git 仓库或修复 Agent 的 `D:\aismoke`。
- 不通过中心机远程扫描 PC，不增加远程登录权限和扫描基础设施。
- 不上传实际 API Key、Git Token、密码、完整 `.env`、`.env.keys` 或完整原始日志文件。
- 不上传普通 info 日志、截图、执行报告和设备业务数据。
- 不把 NAS 状态 JSON 作为现有冒烟结果回调或用例报告复用。
- 不因为状态上报失败改变现有插件返回值、冒烟结论或平台回调状态。

## 3. 已确认的设计决策

### 3.1 单一汇总文件

所有 Agent PC 共同写入一个文件：

```text
\\10.209.202.200\nas1\rt_resources\fangzhou\pc_status\pc_without_git.json
```

文件不存在时由第一个成功上报的 Agent 创建。不同 PC 的 IP 在 `ips` 中去重；问题信息在 `issues` 中按 IP 关联。

### 3.2 采用 Key 方案 A

Key 只上传以下非敏感信息：

- Key 池是否存在、是否为空、是否读取/解密失败；
- 本机是否命中机器映射；
- serial 哈希兜底或环境变量兜底等来源状态；
- 用于定位 Key 的脱敏指纹（推荐为 SHA-256 截短值和长度）。

绝不上传：

- `AUTOGLM_API_KEY` 实际值；
- `.env.keys` 或 `.env.keys.enc` 的原始内容；
- Key 的完整字符串；
- 包含 Key 的异常文本或命令行。

### 3.3 采集范围是“已识别的问题”，不是抓取全部日志

插件不读取平台日志文件，也不把完整 stdout/stderr 文件上传。上报入口只覆盖插件自身已经判断为问题的事件：

- framework updater 的可访问性失败、Git 非零返回、超时、Git 缺失和自愈失败；
- key pool 的不可用、兜底和来源状态；
- 插件明确产生的 warning/error 问题消息。

成功 Git pull 的普通输出和无问题的运行日志不上传。Git 错误详情仅保留经过截断、压缩成单行并脱敏后的摘要。

## 4. 系统结构

新增独立的 PC 状态上报模块，例如：

```text
src/fangzhou_smoke_plugin/pc_status_reporter.py
```

该模块只负责本机状态收集和 NAS JSON 的读改写，不负责判断 Git 或 Key 问题。问题判断仍由现有模块完成。

```text
plugin.setup()
    |
    +--> framework_updater.update_framework()
    |       |
    |       +--> 识别缺 .git / Git 失败
    |       +--> pc_status_reporter.record_issue(...)
    |
    +--> key_pool.ensure_api_key_in_env()
    |       |
    |       +--> 识别 Key 来源/失败状态
    |       +--> pc_status_reporter.record_issue(...)
    |
    +--> 其它插件流程
            |
            +--> 已识别 warning/error 时按边界记录

pc_status_reporter
    |
    +--> 采集本机 IPv4
    +--> 清洗问题消息和敏感信息
    +--> 获取 NAS 锁
    +--> 读取并合并 JSON
    +--> 临时文件写入后原子替换
    +--> 释放锁
```

### 4.1 建议的模块接口

实现时提供面向调用方的窄接口，调用方不直接操作 NAS 文件：

```python
def record_issue(
    *,
    issue_type: str,
    message: str,
    level: str = "warning",
    source: str,
    status: str | None = None,
    key_fingerprint: str | None = None,
    context: object | None = None,
) -> None:
    """记录一条已脱敏的 Agent PC 状态或问题；任何失败只告警。"""
```

模块内部还需要提供可单测的纯函数/小函数：

- `collect_ipv4_addresses()`：采集、过滤并排序本机 IPv4；
- `primary_ipv4_address()`：为问题记录选择关联 IP；
- `sanitize_message()`：统一脱敏、压缩和长度限制；
- `merge_status_document()`：在内存中合并旧 JSON 和当前事件；
- `write_status_document()`：锁定、临时文件写入、原子替换和释放锁。

调用方只能传入状态和经过现有模块处理的诊断信息；上报模块还必须做最后一道防御性脱敏，不能因为调用方误传而上传凭据。

## 5. NAS JSON 数据模型

### 5.1 顶层结构

```json
{
  "version": 1,
  "updated_at": "2026-09-04T15:24:45+08:00",
  "ips": [
    "10.150.154.103"
  ],
  "issues": [
    {
      "ip": "10.150.154.103",
      "source": "framework_updater",
      "type": "framework_git",
      "level": "warning",
      "status": "unavailable",
      "message": "[framework-update] 跳过更新: D:\\aismoke 不是 git 仓库（无 .git）；继续使用本地已有框架代码",
      "last_seen": "2026-09-04T15:24:45+08:00",
      "count": 1
    },
    {
      "ip": "10.150.154.103",
      "source": "key_pool",
      "type": "api_key",
      "level": "error",
      "status": "unavailable",
      "message": "[key_pool] AUTOGLM_API_KEY 未设置，且无法从 key 池分配：key 池为空/不存在（D:\\aismoke\\autoglm-test-automation\\.env.keys）",
      "last_seen": "2026-09-04T15:24:45+08:00",
      "count": 1
    }
  ]
}
```

### 5.2 字段说明

| 字段 | 类型 | 说明 |
|---|---|---|
| `version` | integer | 文档格式版本，初始为 `1`。 |
| `updated_at` | string | 本次成功写入 NAS 的北京时间，ISO-8601 格式并带时区。 |
| `ips` | string[] | 当前上报事件发现的非回环 IPv4 与已有 IP 合并后的去重列表。 |
| `issues` | object[] | 按 IP 关联的问题/状态记录。 |
| `issues[].ip` | string | 该条问题关联的主 IPv4。多网卡时使用主出口 IPv4；顶层仍保留全部有效 IPv4。 |
| `issues[].source` | string | 产生信息的模块，例如 `framework_updater`、`key_pool`、`plugin_log`。 |
| `issues[].type` | string | 问题分类，例如 `framework_git`、`api_key`、`plugin_log`。 |
| `issues[].level` | string | `info`、`warning` 或 `error`。 |
| `issues[].status` | string/null | 状态，例如 `available`、`fallback`、`unavailable`、`failed`；无明确状态时可为空。 |
| `issues[].message` | string | 脱敏后的单行诊断摘要，不含凭据，且有长度上限。 |
| `issues[].key_fingerprint` | string/null | 仅 Key 事件可带的脱敏指纹；不带实际 Key。 |
| `issues[].last_seen` | string | 同一问题最近一次被发现的时间。 |
| `issues[].count` | integer | 同一问题被重复上报的累计次数。 |

`key_fingerprint` 是可选字段，不应出现在 Git 或普通日志事件中。实现统一使用 Key 明文的 SHA-256 全量摘要，但只上传前 12 个十六进制字符和明文长度，格式固定为：

```text
sha256:ab12cd34ef56(len=64)
```

指纹只用于判断多台 PC 是否分配到了同一把 Key，不可逆推出 Key 明文。计算指纹只在内存中进行，原始 Key 不得进入状态事件对象、日志或文件。

### 5.3 去重和更新规则

1. `ips` 使用集合合并，保持合法 IPv4 格式并排序，重复上报不重复添加。
2. `issues` 的事件唯一键由以下字段组成：
   - `ip`；
   - `source`；
   - `type`；
   - `level`；
   - `status`；
   - 脱敏后 `message` 的稳定指纹。
3. 唯一键已存在时只更新 `last_seen`、`count`、最新 `message` 和可选指纹，不追加重复对象。
4. 唯一键不存在时追加新对象。
5. `issues` 只记录插件识别的状态/问题，不保存整段历史日志；消息必须截断，防止单条日志异常导致 JSON 无限增大。
6. 本文件是问题盘点汇总，历史 IP 和问题默认保留；后续如需清理已恢复机器，另行增加明确的清理策略，不在本次上报逻辑中猜测“已恢复”。

## 6. 各问题来源的接入设计

### 6.1 framework updater

在不改变现有返回值和告警行为的前提下，在以下位置调用状态上报：

1. `_check_accessible()`：目录不存在、路径不是目录、`.git` 缺失、框架子目录缺失。
2. `_run_git()` / `_failure_summary()`：Git 命令非零返回，记录返回码和脱敏后的 stdout/stderr 摘要。
3. Git 超时、Git 不在 PATH、进程启动异常。
4. pycache/ref/HTTP 凭据自愈失败，以及自愈后重试失败。
5. 成功的 Git pull 不作为异常上报；框架正常状态不写入 `issues`，避免把“问题清单”混入普通成功日志。

现有 `_redact()` 继续用于平台日志；NAS 上报前再调用公共 `sanitize_message()`。所有带令牌的显式 URL、Git 命令行和异常输出都必须在进入状态模块前脱敏。

缺 `.git` 时，10.150.154.103 应形成类似以下记录：

```json
{
  "ip": "10.150.154.103",
  "source": "framework_updater",
  "type": "framework_git",
  "level": "warning",
  "status": "unavailable",
  "message": "D:\\aismoke 不是 git 仓库（无 .git）"
}
```

### 6.2 key pool

在 `ensure_api_key_in_env()` 的三个结果分支记录 Key 状态：

1. Key 池成功分配：
   - `type=api_key`；
   - `status=available`；
   - `level=info`；
   - message 只保留“机器映射/serial 哈希/来源”和脱敏指纹；
   - 指纹在调用 `record_issue()` 前生成，调用方只传指纹，不传原始 Key。
2. Key 池分配失败但环境变量已有值：
   - `status=fallback`；
   - `level=warning`；
   - 不传环境变量值，只说明沿用环境变量；如需标识当前 Key，仅传内存中计算的脱敏指纹。
3. Key 池分配失败且环境变量为空：
   - `status=unavailable`；
   - `level=error`；
   - 记录 Key 池为空/不存在、读取失败或无可用 Key 的安全摘要，不传任何 Key 内容。

`_fingerprint()` 可继续用于本机诊断，但 NAS 字段应优先使用不可逆 SHA-256 指纹。解密失败时只记录异常类型和“已跳过该行”，不上传密文或解密异常原文。

### 6.3 插件问题日志

对插件自身已识别的 warning/error 增加统一状态上报入口，使用：

```text
source=plugin_log
type=plugin_log
```

只采集问题消息，不采集普通 info。为防止同一问题既由模块专用入口又由通用入口重复记录，调用方应优先使用更具体的 `source/type`，并依靠唯一键合并。

## 7. 脱敏和数据安全

### 7.1 必须脱敏的内容

状态模块的最终出口必须处理以下模式：

- URL 中的 `user:password@` 或 `user:token@`；
- `AUTOGLM_API_KEY=...`、`API_KEY=...` 等赋值内容；
- `token=...`、`password=...`、`secret=...`、`authorization=...` 等参数值；
- Git 命令行中的带凭据 URL；
- 调试异常中偶然回显的凭据值。

脱敏后保留字段名和问题语义，例如：

```text
http://***:***@gitlab.transsion.com/gang.wang/aismoke.git
AUTOGLM_API_KEY=[REDACTED]
```

### 7.2 不上传的原始数据

- API Key 明文及其完整前缀/后缀；
- GitLab Deploy Token、Personal Access Token；
- `.env`、`.env.keys`、`.env.keys.enc` 文件内容；
- 完整 Git stdout/stderr；
- 平台上下文中的 job 参数、设备序列号、截图和执行报告。

### 7.3 长度和格式限制

- 每条 `message` 截断到固定上限，建议 1000 个字符以内；
- 多行输出压缩成单行，去除不可见控制字符；
- JSON 使用 UTF-8 编码、缩进输出并确保始终是合法 JSON；
- 所有写入字段都进行类型校验，异常值转换为安全字符串或丢弃。

## 8. NAS 并发写入和失败处理

### 8.1 加锁

使用 NAS 目录内的独立锁文件，例如：

```text
\\10.209.202.200\nas1\rt_resources\fangzhou\pc_status\pc_without_git.json.lock
```

锁通过 Windows 原子创建实现（`O_CREAT | O_EXCL`）：

1. 获取锁成功后读取 JSON；
2. 合并本机 IP 和问题事件；
3. 写入同目录临时文件；
4. 原子替换目标 JSON；
5. 在 `finally` 中释放锁。

锁文件只写进程号、主机主 IP 和时间戳等诊断信息，不写 Key 或 Token。锁竞争设置有限重试/超时；超过上限只告警并放弃本次上报，不等待到阻断任务。

锁文件超过约定 stale 时间时允许回收。回收前记录本机告警；删除失败按锁竞争处理，不直接覆盖他人正在写入的文件。

### 8.2 原子写入

临时文件必须创建在目标 JSON 的同一 NAS 目录内，避免跨卷移动不是原子操作。写完整、flush 后使用 `os.replace()` 替换目标文件。替换失败时保留临时文件仅用于本机/运维排查，并在告警中写明失败原因；不能把临时文件路径作为成功结果上报。

### 8.3 读取异常

- 目标文件不存在：按空文档初始化。
- 目标文件是合法 JSON 但字段缺失：按默认空数组补齐，保留未知字段时需谨慎，默认不扩展业务字段。
- 目标文件 JSON 损坏：记录本机告警；不得把损坏内容拼接进新 JSON。实现可选择将损坏文件改名为带时间戳的 `.corrupt` 备份后重建，但不能覆盖正在被其他实例持有的文件。
- NAS 路径不存在、断网、无权限、锁失败、临时文件失败或替换失败：全部只告警，不抛出到插件主流程。

### 8.4 不递归上报自身失败

状态模块写 NAS 失败时只能调用本机 logger/context 的告警出口，不能再次调用 `record_issue()`，避免 NAS 失败导致递归上报或重复告警。

## 9. 配置和兼容性

默认 NAS 路径固定为：

```text
\\10.209.202.200\nas1\rt_resources\fangzhou\pc_status\pc_without_git.json
```

为便于单测和本地 dry-run，建议支持一个可选环境变量覆盖，例如：

```text
FANGZHOU_PC_STATUS_FILE=<本地临时 JSON 路径>
```

未设置时使用默认 UNC 路径。该覆盖只用于开发/测试或明确运维配置，不写入实际 API Key。

插件在旧版 SDK 或 `context=None` 环境下仍须保持现有 logger/print 降级行为；状态上报模块不能要求新增 SDK API 才能执行主流程。

## 10. 测试设计

新增针对状态模块和现有接入点的单测，不访问真实 NAS、不使用真实 API Key：

### 10.1 IP 和消息处理

1. 能从 mock 的 socket/主机信息得到 `10.150.154.103`。
2. 过滤 `127.0.0.1` 等回环地址，多个 IPv4 去重排序。
3. Git URL 用户信息被替换为 `***:***`。
4. `AUTOGLM_API_KEY`、token、password 等值被替换，原文不出现在结果。
5. 多行 Git 输出被压缩并截断。
6. 清洗函数面对 `None`、异常对象和非法字符不抛出异常。

### 10.2 文档合并

1. 空文件创建 `version`、`updated_at`、`ips` 和 `issues`。
2. 新 IP 能加入 `ips`，重复 IP 不重复。
3. 同一问题重复上报只更新 `last_seen` 并增加 `count`。
4. 不同 IP 的相同问题分别保留。
5. Key 指纹只出现在 Key 事件中，Git/普通日志事件不带指纹。
6. 缺字段或合法旧文档能够按默认结构合并。
7. 损坏 JSON 不会让上报异常穿透到插件主流程。

### 10.3 并发和写入

1. 锁文件原子创建成功后能在 `finally` 释放。
2. 已有锁时在有限时间后放弃，并只告警。
3. stale 锁可按规则回收；非 stale 锁不会被覆盖。
4. 临时文件写入失败或原子替换失败时，主流程仍继续。
5. 两个模拟写入者并发运行后，最终 JSON 仍可解析且 IP 不丢失。

### 10.4 现有模块接入

1. 缺少 `D:\aismoke\.git` 时仍返回原有“跳过更新”摘要，同时产生一条 `framework_git` 状态事件。
2. Git pull 非零返回/超时/命令缺失时仍只告警，同时记录脱敏错误详情。
3. Key 池分配成功、环境变量兜底、完全不可用三个分支分别生成正确状态；测试断言原始 Key 不出现在事件对象和 JSON 中。
4. 状态上报函数抛出任意异常时，框架更新、Key 注入和插件 setup 不被阻断。
5. 现有 `test_framework_updater.py`、Key 池和插件相关单测保持通过。

## 11. 验证和交付边界

实现完成后，在插件工程根目录使用自带虚拟环境运行：

```powershell
.\.venv\Scripts\python.exe -m pytest . -q
```

验证结果还必须包括：

1. `10.150.154.103` 的模拟上报能够进入 `ips`；
2. 缺 `.git` 和 Key 池缺失能分别出现在 `issues`；
3. 重复上报不重复 IP，问题 `count` 正确增加；
4. 测试生成的 JSON 不含 API Key、Token、密码或 URL 用户信息；
5. 测试不连接真实 NAS，不修改真实 Agent PC；
6. `git diff` 和提交范围只包含插件源码、单测、必要的版本文件/设计文档，不包含 `.env`、Key 池明文、运行产物或 NAS 文件。

如果修改插件源码，必须同步更新以下三个版本位置：

- `pyproject.toml` 的 `version`；
- `src/fangzhou_smoke_plugin/__init__.py` 的 `__version__`；
- 工程根目录的 `v<版本号>` 文件。

## 12. 交付物

本设计对应的实现交付物为：

- `pc_status_reporter.py`（或等价的独立状态上报模块）；
- `framework_updater.py` 的状态事件接入；
- `key_pool.py` 的 Key 状态事件接入；
- 必要的插件问题日志接入；
- 对应单元测试；
- 必要时同步版本号文件。

不交付：

- 真实 NAS 上的 `pc_without_git.json`；
- 真实 API Key、Token、密码或 `.env.keys`；
- Agent PC 的 Git clone/目录修复脚本；
- 中心机远程扫描程序。
