# YAML 用例 Schema 规范

> **归属**：04-详细设计/01-用例生成
>
> **作用**：定义冒烟用例YAML文件的字段规范，供用例生成器、执行框架、评审闸口统一遵循。
>
> **参考**：[TECHNICAL_DOC.md](../../07-参考/TECHNICAL_DOC.md) — SmartPanel 代码映射系统技术文档

---

## 1. 字段速查

| 字段 | 类型 | 必填 | 说明 |
|------|------|------|------|
| id | string | 是 | 用例唯一编号，如 `SF-202507-000666-01` |
| name | string | 是 | 用例名称 |
| module | string | 是 | 所属Jira模块（如 `Settings`、`Phone`） |
| responsibility_field | string | 是 | 所属责任田 |
| dept_l3 | string | 是 | 三级部门 |
| dept_l2 | string | 是 | 二级部门 |
| level | enum | 是 | `L1` / `L2` |
| tags | list<string> | 是 | 自由标签（至少1个） |
| smoke_eligible | bool | 是 | 是否可纳入冒烟场景 |
| smoke_approved | bool | 否 | 是否通过冒烟评审（默认false） |
| device | enum | 否 | `any` / `real_device_only`（默认any） |
| priority | enum | 否 | `P0` / `P1` / `P2` |
| status | enum | 否 | `active` / `unstable` / `pending_review` |
| gate_stage | enum | 否 | `shadow` / `enforcing` / `quarantined`（默认shadow）—— 灰度阶段，决定失败时能否拦门禁，详见 §8 |
| test_type | enum | 否 | `功能测试` / `UI测试` / `接口测试` / `性能测试`（默认`功能测试`） |
| feature_id | string | 否 | 关联特性ID，如 `HM-FL-001`，用于代码变更→测试触发的追溯 |
| feature_code | string | 否 | **Jira 特性树编码**，如 `LOCAL-0390`。缺陷自动提单靠它把工单挂到精确特性节点上；缺省时退到「按责任田兜底」。与 `feature_id`（代码映射系统的特性 ID）不是一回事，详见 §6 |
| required_spd_features | list<string> | 否 | 当前机型执行本用例必须支持的 SPD 四级特性编码；多项为 AND，缺省不启用门控，详见 §9 |
| related_files | list<string> | 否 | 关联的代码文件路径，如 `["handlemode/src/.../HandleModeManager.kt"]` |
| timeout | int | 否 | 单步超时秒数（默认60） |
| setup | list<Step> | 否 | 前置操作 |
| steps | list<Step> | 是 | 执行步骤，每步含action和assertion |
| teardown | list<Step> | 否 | 清理操作 |
| platform_branches | list<PlatformBranch> | 否 | 跨品牌/平台变体的分支步骤（缺省为空，详见 §7） |
| default_branch | string | 否 | 默认分支label，其步骤镜像为顶层 `steps`（缺省为null，详见 §7） |

## 2. Step 子对象

```yaml
- action: "自然语言描述的操作"      # 必填
  assertion: "自然语言描述的断言"   # steps中必填；setup/teardown可选
  timeout: 30                      # 可选，覆盖用例级timeout
```

### 2.1 setup / teardown 约定：归位由框架负责，不写进用例

**`setup` 里不要写「回到桌面」这类起点归位步骤。** 归位是**执行器的职责**，不是用例内容。
`setup` 只写真正的业务前提；没有业务前提时直接省略 `setup`：

```yaml
# 推荐：干净的用例，只描述业务
steps:
- action: 从桌面找到并点击"设置"图标
  assertion: 成功进入系统设置主界面
teardown:
- action: "@adb:home"              # 清场回桌面（teardown 仍显式写）

# 有业务前提时才写 setup，且不含归位步骤
setup:
- action: 确认已授予存储权限
- action: 确认最近30天有图片文件
```

**框架层两道自动归位**（用例文件保持干净，存量用例也自动受益）：

| 层 | 做什么 | 触发条件 |
|---|---|---|
| `loader.py::_parse_case` | 加载时 `setup` 为空则自动补一步 `@adb:home`（内存中，**不改文件**） | `setup` 缺失或为 `[]` |
| `runner.py::_reset_to_home` | 每条用例执行前「回桌面 + 清引导弹窗」；并 force-stop「最近任务」里的后台应用（桌面/SystemUI/输入法白名单除外），保证下一条用例点图标或 `am start` 是冷启动、不会回到上一条用例留下的子页面 | `RunnerConfig.case_home_reset`（默认开）；清后台另受 `RunnerConfig.case_clear_recents`（默认开）/ 环境变量 `AUTOGLM_CASE_CLEAR_RECENTS=0` 控制 |

为什么需要两道：`loader` 那层保证「用例自身有归位起点」；`runner` 那层处理
**前一条用例异常退出**（超时/崩在半途，它的 `teardown` 未必执行到，设备可能停在任意界面），
以及**刷机后的引导弹窗**。

两层**不会重复按 home**：runner 检测到 setup 首步已是 `@adb:home`（含 loader 补出来的那步）
就跳过自己那次 home，但**弹窗清理照做** —— 整机刷机 + 跳 OOBE 后 Launcher 仍会弹首次使用
引导（实测 `How can I move icons in bulk?` + Skip/Next），它盖在桌面上会挡住一切操作，
而 `@adb:home` **关不掉**，必须靠 `@adb:dismiss_popups`。

框架每条用例前会清理最近任务里的后台应用，所以用例里不必再为「冷启动」手写 `am force-stop`；反过来，**不要依赖上一条用例留在后台的应用或 task**（如后台播放、预先打开的页面）——需要的前提在本用例 `setup` 里自己准备。打开应用推荐用 `"@adb:launch <package>"` 或 `"@adb:launch action=<intent.action>"`（force-stop + 冷启动 + 焦点校验，参数大小写原样保留）。

## 3. 完整示例

```yaml
- id: "SF-202507-000666-01"
  name: "SP面板显示最近文件加载"
  module: "SmartPanel"
  responsibility_field: "SmartPanel"
  dept_l3: "游戏开发部"
  dept_l2: "系统应用开发部"
  level: "L1"
  tags: ["Smart Panel", "最近文件", "基础功能"]
  smoke_eligible: true
  smoke_approved: false
  device: "any"
  priority: "P0"
  status: "active"
  test_type: "功能测试"
  feature_id: "SP-CF-001"
  required_spd_features:
    - "SF-202507-002591"
  related_files:
    - "smartpanel/src/.../SmartPanelViewManager.kt"
    - "smartpanel/src/.../ConvenientFileManager.kt"
  timeout: 60
  setup:
    - action: "确认已授予存储权限"
    - action: "确认最近30天有图片文件"
  steps:
    - action: "从屏幕右侧边缘向左滑动，划出SmartPanel面板"
      assertion: "SmartPanel面板已打开"
    - action: "在SmartPanel面板中找到'最近文件'并点击进入"
      assertion: "进入最近文件区域，首次显示最近文件列表"
  teardown:
    - action: "返回手机桌面"
```

## 4. 校验规则

| 规则 | 说明 |
|------|------|
| id唯一性 | 同一`smoke/cases.yaml`中不得重复 |
| id格式 | 符合 `SF-YYYYMM-XXXXXX[-NN]`（正则 `^SF-\d{6}-\d{6}(-\d{2})?$`）。`-NN` 可选（2026-11-11 定）：一个特性只对应一条用例时 id 直接用特性树编码（如 `SF-202508-000085`），同一特性下有多条用例时才加 `-NN` 区分 |
| level与priority映射 | P0→L1、P1→L1、P2→L2 |
| steps非空 | 至少包含1个step |
| action非空 | 每个step的action不能为空字符串 |
| 单条≤1min | steps数量建议≤5，每步timeout≤60s |
| feature_id格式 | 符合 `{模块缩写}-{功能缩写}-{序号}` 格式，如 `HM-FL-001`、`SP-CF-001` |
| related_files路径 | 必须为代码仓库内的相对路径，不含绝对路径前缀 |
| test_type枚举 | 仅允许 `功能测试`、`UI测试`、`接口测试`、`性能测试` |
| gate_stage枚举 | 仅允许 `shadow`、`enforcing`、`quarantined`；非法取值报 `SuiteLoadError`（不静默降级，避免写错拼写导致用例悄悄失去/获得拦门禁能力） |
| required_spd_features格式 | 必须为列表；每项为非空且不重复的 `SF-YYYYMM-XXXXXX` 编码；缺省或空列表表示不启用 SPD 门控 |

## 5. 编写标准

**四原则**：
- **原子性**：一条用例只测一个功能点
- **自包含**：setup + steps + teardown自成一体，不依赖外部状态
- **幂等性**：同一用例可重复执行，结果一致
- **单条≤1min**：包括setup和teardown总时长

**action/assertion写法**：
- ✅ 好：`"从屏幕右侧边缘向左滑动，划出SmartPanel面板"`
- ❌ 差：`"swipe from (1080, 500) to (0, 500)"`（XPath/坐标）

**assertion 不要过度具体**（否则功能正常也会被判否）：
- ❌ 差：`"成功进入系统设置主界面，显示网络、显示、电池等设置项列表"`
  —— 要求三项同时可见，首屏滚动不到「电池」就判失败（线上真实假失败案例）
- ✅ 好：`"成功进入系统设置主界面"` —— 锚定单个稳定标志
- 具体规则（并列项≤2、不用「…等」开放列举、不要求完整列表、单条≤40字）由
  `autoglm_test/assertion_lint.py` 在生成期机器校验，只告警不阻断；
  存量体检：`py -m autoglm_test.assertion_lint <cases.yaml 或目录>`

详见 [用例生成-详细设计.md](用例生成-详细设计.md) §3.4（可单帧判定）与 §3.5（断言 lint）

## 6. 代码映射追溯字段说明

以下字段用于支撑「代码变更 → 影响特性 → 触发冒烟用例」的自动化追溯链路，参考 [TECHNICAL_DOC.md](../../07-参考/TECHNICAL_DOC.md)。

### feature_id

关联代码映射系统中的特性ID。命名规则：`{模块缩写}-{功能缩写}-{序号}`

| 模块 | 前缀 | 功能缩写示例 |
|------|------|-------------|
| HandleMode | `HM-` | `LC`(生命周期), `FL`(浮标), `IN`(输入), `EV`(事件), `SC`(场景) |
| GameMode | `GM-` | `LC`(生命周期), `UI`(界面), `SK`(肩键), `ES`(电竞), `PM`(性能) |
| TurboMode | `TM-` | `LC`(生命周期), `UI`(界面), `SC`(场景), `VC`(视频通话), `AT`(原子化) |
| VideoMode | `VM-` | `LC`(生命周期), `UI`(界面), `SC`(场景), `FT`(功能), `EV`(事件) |
| SmartPanel | `SP-` | `LC`(生命周期), `UI`(界面), `HM`(HandleMode集成), `CF`(便捷文件) |
| Transfer | `TR-` | `LC`(生命周期), `ST`(存储), `IT`(交互), `ED`(编辑), `TU`(教程) |

**用途**：CI 门禁阶段通过 `feature_id` 查询映射表，确定代码变更影响了哪些特性，进而自动筛选需要执行的冒烟用例。

### related_files

关联的代码文件相对路径列表。当这些文件发生变更时，该用例应被纳入回归执行范围。

```yaml
related_files:
  - "handlemode/src/main/java/com/transsion/handlemode/HandleModeManager.kt"
  - "handlemode/src/main/java/com/transsion/handlemode/view/FloatingEdgeView.kt"
```

**用途**：支持更精细的文件级影响分析，补充 `feature_id` 的特性级追溯。

### feature_code（Jira 特性树编码）

**与 `feature_id` 不是一回事**，别混：

| 字段 | 指向 | 谁消费 |
|------|------|--------|
| `feature_id` | **代码映射系统**的特性 ID（`HM-FL-001`） | 门禁按代码变更筛用例 |
| `feature_code` | **Jira 特性树**节点编码（`LOCAL-0390`） | 缺陷自动提单（工单的「特性关联」字段） |
| `required_spd_features` | **SPD** 四级特性编码（`SF-202507-002591`） | 机型门控，决定这条用例该不该跑 |

```yaml
feature_code: "LOCAL-0390"
```

**为什么必须显式写、不能从 `id` 推**：用例 `id` 的中间 6 位是**生成时的随机占位符**，
不是特性编码。2026-09 拿 415 条真实用例的 99 个候选编码逐个打 Jira `resolve-value`：
命中 8 条（8%），其中 2 条是撞号，真正可用约 5%；`SF-202608` 那批 40 个候选全军覆没；
`id` 格式本身也不统一（19 条不符合 `SF-YYYYMM-XXXXXX-NN`），"剥掉 `-NN` 得到编码"
不是一个确定操作。

**禁止 AI 按用例名/模块猜测** —— 挂错特性会静默把工单路由到错误的项目库
（`featureType` 决定进 tOS 库还是整机库），Jira 对跨库特性只给黄色提醒、REST 路径连提醒都没有。

**缺省时会怎样**：提单退到「按责任田兜底」，挂到「自动化」L2 节点。不阻塞提单，
但所有域的单都堆在同一特性下 —— 覆盖率就是特性精确度的唯一上限。

> ⚠ **加载期绝不去打 Jira 接口校验这个字段**：那会把执行框架和 Jira 的可用性绑死。

### test_type

标识用例的测试类型，便于按类型筛选和统计：

| 值 | 说明 |
|------|------|
| `功能测试` | 验证功能逻辑正确性（默认值） |
| `UI测试` | 验证界面显示、交互体验 |
| `接口测试` | 验证API/服务接口行为 |
| `性能测试` | 验证响应时间、资源占用等性能指标 |

## 7. 跨平台分支字段说明（platform_branches / default_branch）

> **可选字段**，用于「方式三：真机行为录制」产出的跨品牌（XOS/HIOS）、跨芯片平台（MTK/高通/展锐）用例。
> 当同一逻辑冒烟点在不同平台上菜单/步骤不一致时，**同一份 YAML 内**按平台组织差异步骤，
> 执行端 `runner.py` 运行时按当前设备的环境指纹自动选取匹配分支执行。
> 详见 [用例生成-详细设计.md](用例生成-详细设计.md) 「方式三：真机行为录制」小节。

### 7.1 字段结构

| 字段 | 类型 | 必填 | 说明 |
|------|------|------|------|
| default_branch | string \| null | 否 | 默认分支的 `label`。其步骤被镜像为顶层 `steps`；未升级的 loader/runner 退化执行该分支。缺省 `null` |
| platform_branches | list<PlatformBranch> | 否 | 平台分支列表，每个分支对应一个平台变体。缺省 `[]`（空列表，等同单平台普通用例） |

**PlatformBranch 子对象：**

| 字段 | 类型 | 必填 | 说明 |
|------|------|------|------|
| label | string | 是 | 分支标识，通常为品牌OS，如 `HIOS` / `XOS` |
| match | map | 是 | 匹配条件，`{brand_os: <XOS/HIOS>, chip: <MTK/高通/展锐/any>}`，决定执行端选分支的命中规则 |
| steps | list<Step> | 是 | 该平台真机录制得到的步骤序列（结构同顶层 `steps`，见 §2） |
| recorded_on | map | 否 | 录制设备指纹留痕，`{brand_os, chip, resolution, serial}`，供研发追溯本分支来源真机 |

> `match.chip` 取 `any`（或缺省）表示该分支不区分芯片平台，仅按 `brand_os` 匹配。

### 7.2 match 匹配与降级语义

执行端 `runner.py::select_branch` 按当前设备指纹（`brand_os` + `chip`）对各分支打分选取：

- `match.brand_os` 与设备 `brand_os` 一致 → **+2 分**
- `match.chip` 与设备 `chip` 一致，或为 `any`/缺省 → **+1 分**
- 取总分最高的分支；总分为 0（无任何匹配）时进入降级。

**降级顺序（保证任意设备都能选出非空步骤序列，不因平台缺失而 ERROR）：**

```
精确匹配(brand_os + chip)  >  仅 brand_os 匹配  >  default_branch 分支  >  顶层 steps
```

即：无精确/品牌匹配时回退到 `default_branch` 指定的分支；该分支也找不到时，最终兜底执行顶层 `steps`。

### 7.3 与顶层 steps 的关系

- 顶层 `steps` **始终存在且非空**，其内容等于 `default_branch` 所指分支的步骤镜像。
- 顶层 `steps` 是 `validate_suite` 实际校验的对象（§4 的所有 steps 校验规则只作用于顶层 `steps`）。
- 升级后的 runner 用 `select_branch` 按指纹选分支执行；**未升级**的 runner 直接执行顶层 `steps`（即默认分支），行为可降级、不报错。

### 7.4 向后兼容

- `platform_branches` / `default_branch` 是 loader **会被静默忽略的扩展键**：未升级的 `loader._parse_case` 只读已知键，遇到这两个键不报错、不影响解析。
- 缺省时（`platform_branches: []`、`default_branch: null`），用例行为与既有单平台用例**完全一致**，`validate_suite` 0 错误。
- 顶层 `steps` 始终保留为合法非空序列，保证升级前后的 loader/runner 都能正确加载与执行。
- 因此既有单平台用例**无需任何改动**即与本扩展兼容，新增分支也不破坏既有校验与执行路径。

### 7.5 YAML 示例

HIOS 平台 Style 区有 `HiOS`/`Vision Art` 两种风格；XOS 平台 Style 区仅一个 `XOS` 菜单项。同一逻辑用例的两个平台分支组织在同一份 YAML：

```yaml
- id: SF-202507-000666-01
  name: 图标风格设置（跨平台）
  module: app-launcher
  responsibility_field: 桌面
  dept_l3: 桌面开发部
  dept_l2: 系统应用开发部
  level: L1
  tags: [桌面, 图标风格, 跨平台录制]
  smoke_eligible: true
  smoke_approved: false
  device: any
  priority: P0
  status: pending_review
  # ---- 顶层 steps = 默认分支(HIOS)；validate_suite 与未升级 runner 看这里 ----
  steps:
  - action: "@adb:edit_mode"
    assertion: 页面底部显示包含"图标风格"选项的功能栏
    timeout: 15
  - action: 点击"图标风格"
    assertion: 页面顶部显示标题"图标风格"，可见"样式"区
    timeout: 90
  - action: 点击"HiOS"
    assertion: 下方出现"Color"、"Follow System Colors"开关、"Glow Effect"开关
    timeout: 90
  teardown:
  - action: "@adb:home"
    timeout: 15
  # ---- 平台分支（未升级 loader 静默忽略，向后兼容）----
  default_branch: HIOS
  platform_branches:
  - label: HIOS
    match: {brand_os: HIOS, chip: any}
    recorded_on: {brand_os: HIOS, chip: MTK, resolution: "1080x2400", serial: 16464255C2000020}
    steps:
    - action: "@adb:edit_mode"
      assertion: 页面底部显示包含"图标风格"选项的功能栏
      timeout: 15
    - action: 点击"图标风格"
      assertion: 页面顶部显示标题"图标风格"，可见"样式"区
      timeout: 90
    - action: 点击"HiOS"
      assertion: 下方出现"Color"、"Follow System Colors"开关、"Glow Effect"开关
      timeout: 90
  - label: XOS
    match: {brand_os: XOS, chip: any}
    recorded_on: {brand_os: XOS, chip: 高通, resolution: "1080x2400", serial: ABCD1234XOS}
    steps:
    - action: "@adb:edit_mode"
      assertion: 页面底部显示包含"图标风格"选项的功能栏
      timeout: 15
    - action: 点击"图标风格"
      assertion: 页面顶部显示标题"图标风格"
      timeout: 90
    - action: 点击"XOS"
      assertion: '"XOS"菜单项显示选中态（该平台 Style 区仅此一项）'
      timeout: 90
```

> 各平台分支**只引用本平台真机实际命中的控件**（XOS 分支不引用 HIOS 的 `HiOS`/`Vision Art`，反之亦然）。


---

## 8. 灰度阶段字段说明（gate_stage）

> **可选字段，缺省 `shadow`。** 一句话定义：**这条用例失败时，有多大权力否决代码入库。**

### 8.1 为什么需要它（与既有三个字段的维度区别）

`smoke_eligible` / `smoke_approved` / `status` 管的是**用例内容成熟度**（由人评审）；
`gate_stage` 管的是**用例运行时可信度**（由跑出来的数据说话）。两者是独立维度：

| 字段 | 回答的问题 | 谁改 | 驱动方式 |
|------|-----------|------|---------|
| `smoke_eligible` | 这条用例**适合**进冒烟集吗 | 研发（生成时） | 人工 |
| `smoke_approved` | 领域研发负责人**批准**它进冒烟集了吗 | 领域研发负责人 | 人工评审 |
| `status` | 用例**内容**处于什么评审状态 | 研发 | 人工 |
| **`gate_stage`** | 它**失败时能不能拦住 MR** | 自动升降 + 人工可覆盖 | **数据驱动** |

因此会出现这种**正常状态**：`smoke_approved: true`（内容已评审通过）+ `gate_stage: shadow`
（尚未用数据证明自己稳定，暂不拦门禁）。**评审通过 ≠ 立刻拥有否决权** —— 这正是灰度要的效果，
避免新用例一合入就因自身抖动把研发的 MR 拦住。

### 8.2 三态定义

| gate_stage | 是否执行 | 失败是否拦 MR | 是否计入稳定率 | 进入条件 |
|-----------|---------|--------------|--------------|---------|
| `shadow` | 是 | **否** | 是 | **默认值**，新用例合入即 shadow |
| `enforcing` | 是 | **是** | 是 | 连续 10 次**有效样本**、稳定率 ≥98% 自动晋级 |
| `quarantined` | 是 | **否** | **否** | enforcing 期间稳定率跌破 98% 自动降级；或研发手动隔离 |

### 8.3 稳定率与有效样本的精确定义

```
稳定率 = 业务通过次数 / (业务通过次数 + 业务失败次数)
```

分母**不含 platform_failure**（模型卡死 / 设备掉线 / 断言无法判定等执行链路问题）。
且「连续 10 次」指 **10 次有效样本**（真正取得业务判定的运行），不是 10 次运行。

举例：某用例跑 10 次 —— 8 次业务通过、0 次业务失败、2 次 platform_failure
→ 稳定率 8/8 = 100%，但有效样本仅 8 < 10，**继续留在 shadow**。

这样设计是为了做到「执行链路不稳时，不敢给用例否决权」；反之若把 platform_failure
算进分母，模型抖动期会把本来很好的用例误降级进 quarantined。

### 8.4 谁来改这个字段

- **自动**：Jenkins 每日任务聚合 NAS 产物，算出各用例稳定率，把**建议值**写入
  `case_stats.json` 的 `suggested_stage`（含 `suggest_reason`）。
- **生效**：仍需研发在 MR 里改模块仓库的 `smoke/cases.yaml` 才真正生效 —— 保住
  「用例源在模块仓库、由研发随代码同步维护」这条原则不被绕过。
- **人工覆盖**：`case_stats.json` 中 `gate_stage_source: manual` 的条目不被自动改回。

### 8.5 向后兼容

- 缺省 `gate_stage` 的用例按 `shadow` 处理 —— 即**默认不拦门禁**。
- **迁移注意**：既有用例（无此字段）在启用灰度后会从"失败即拦"变为"失败不拦"，
  直到积累够有效样本晋级 `enforcing`。若希望迁移期保持既有强度，可在执行侧把默认值
  配成 `enforcing`（插件参数 `default_gate_stage`），或给已验证稳定的用例显式写
  `gate_stage: enforcing`。
- 未升级的 loader 遇到该键静默忽略，不报错、不影响执行。

## 9. 前置门字段说明

### 9.1 通用前置门（precondition）

`precondition` 描述可由执行环境直接判定的通用前置条件。它与 `setup` 不同：前者决定用例是否进入业务步骤，后者负责准备业务状态。

### 9.2 SPD 特性门控（required_spd_features）

> **可选字段，缺省或空列表表示不启用。** 仅当用例依赖明确的 SPD 四级特性时填写；编码必须由研发从 SPD 确认，禁止 AI 根据用例名称、模块、`tags` 或 `feature_id` 猜测。

```yaml
required_spd_features:
  - "SF-202507-002591"
  - "SF-202507-002592"
```

- 编码格式为 `SF-YYYYMM-XXXXXX`，与带两位用例序号的 `id` 不同，也不复用代码追溯字段 `feature_id`。
- 多个编码采用 **AND** 语义：当前机型全部支持才进入用例执行；任一明确不支持时，用例记为 `SKIPPED`，不拦门禁，也不因 `stop_on_failure` 中止后续用例。
- SPD 登录、查询、协议解析、设备事实读取异常，以及“无匹配项目 / 无匹配版本 / 无有效特性配置”等空数据场景，用例记为 `ERROR`，由插件归为平台问题并映射为 `manual` + `fail_reason: platform`；不得把查询异常或空数据伪装成“不支持”。
- 套件先对过滤后的全部用例预检 SPD，再决定是否执行 `suite.setup`。若全部用例都因 SPD 不支持或查询异常而不可执行，则跳过 `suite.setup`；单条门控也发生在录屏、设备归位、`precondition`、case `setup` 和业务步骤之前。没有用例声明该字段时，框架不读取 SPD 配置、不读取设备事实、不访问 SPD。
- SPD 原始响应仅在进程内存中解析和缓存，不得写入 YAML、日志、报告或落盘缓存；报告仅记录门控状态及必要的脱敏原因。成功结果默认缓存 300 秒，查询错误默认缓存 30 秒，TTL 从首次写入开始计算，命中缓存不会续期；过期后重新查询。缓存按 endpoint、用户名、机型和系统版本隔离且不含密码。请求限频在进程内共享，多个 Runner/client 也必须遵守同一最小请求间隔。

该字段回答“当前机型是否应执行本用例”；`precondition` 回答通用环境条件是否满足；`gate_stage` 回答业务失败能否拦 MR；三者相互独立。