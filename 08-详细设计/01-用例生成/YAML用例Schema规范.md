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
| test_type | enum | 否 | `功能测试` / `UI测试` / `接口测试` / `性能测试`（默认`功能测试`） |
| feature_id | string | 否 | 关联特性ID，如 `HM-FL-001`，用于代码变更→测试触发的追溯 |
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
| id格式 | 符合 `SF-YYYYMM-XXXXXX-NN` 正则 |
| level与priority映射 | P0→L1、P1→L1、P2→L2 |
| steps非空 | 至少包含1个step |
| action非空 | 每个step的action不能为空字符串 |
| 单条≤1min | steps数量建议≤5，每步timeout≤60s |
| feature_id格式 | 符合 `{模块缩写}-{功能缩写}-{序号}` 格式，如 `HM-FL-001`、`SP-CF-001` |
| related_files路径 | 必须为代码仓库内的相对路径，不含绝对路径前缀 |
| test_type枚举 | 仅允许 `功能测试`、`UI测试`、`接口测试`、`性能测试` |

## 5. 编写标准

**四原则**：
- **原子性**：一条用例只测一个功能点
- **自包含**：setup + steps + teardown自成一体，不依赖外部状态
- **幂等性**：同一用例可重复执行，结果一致
- **单条≤1min**：包括setup和teardown总时长

**action/assertion写法**：
- ✅ 好：`"从屏幕右侧边缘向左滑动，划出SmartPanel面板"`
- ❌ 差：`"swipe from (1080, 500) to (0, 500)"`（XPath/坐标）

详见 [用例生成-详细设计.md](用例生成-详细设计.md)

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
