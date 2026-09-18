# 真机录制 + 多模态 AI 视觉反推 生成冒烟用例 — 实施指南

> **面向对象**：各模块研发工程师。
> **目标**：在本地用真机手动走一遍操作流程，工具自动把「触摸事件 + 前后截图」反推成语义化、可执行、合规的冒烟用例 `cases.yaml`，评审后入模块仓库 `smoke/`。复杂用例（多状态切换 / 需滚动 / 跨品牌平台菜单不一致 / 无文字视觉控件）不用再手写 YAML、也不用 AI 盲生成。
> **环境**：Windows + PowerShell，Python 命令用 `py`，命令分隔符用 `;`（**不要用 `&&`**）。
> **工作目录（cwd）**：解压本分享包后进入其中的 `autoglm-test-automation` 子目录（与本指南同级），后续所有命令都在此目录执行。

**能力状态**：✅ 已落地并通过验证。`glm-4.6v-flash` 双图反推 14 步长流程 100% AI 调用成功；既有 286+ 测试 0 回归，Property PBT 全绿；试金石用例（图标风格设置，HIOS+XOS 双平台分支）已在真机端到端跑通（坐标优先回放 + 幂等开关 + 断言裁判稳定一次过）。

---

## 1. 它解决什么问题

早期「方式三：真机录制」用 `uiautomator dump` 反推控件树，在 **Windows + 中文 locale + 国行 HIOS/XOS 真机** 上会与 `getevent` 撞 adb daemon transport，控件标签全部退化到坐标级（`label_source=none`）。

本能力换了一条路：**抬手截图 + 多模态 AI 双图反推**，并把「录制」和「AI 反推」拆成两个解耦工具：

| 阶段 | 工具 | 做什么 | 调 AI？ |
|------|------|--------|--------|
| 录制 | `record_case.py --collector screencap` | 采集事件流 + 每次抬手截图 + 录制前 Initial 截图 + 设备指纹 | ❌ 否 |
| 反推 | `record_to_yaml.py` | 读录制产物 → 双图喂多模态 AI → 合规 `cases.yaml` → `validate_suite` | ✅ 是 |

解耦的好处：**录制一次，AI 反推可反复重跑**（调 prompt / 换模型 / 失败重试都不用重录）。

---

## 2. 整体流程

```
┌────────────── PC (Windows + PowerShell) ──────────────┐
│  record_case.py --collector screencap                  │
│      │  adb getevent（事件流）                          │
│      │  adb exec-out screencap -p（抬手截图）           │
│      ▼                                                 │
│  Run_Dir/                                              │
│    ├─ operation_sequences.json   操作序列（含坐标）     │
│    ├─ fingerprints.json          设备指纹（含分辨率）   │
│    └─ screenshots/                                     │
│         ├─ op_000_initial.png    录制前首帧（op_1 前帧）│
│         └─ op_001.png ... op_NNN.png  每次抬手一张      │
│      │                                                 │
│      ▼                                                 │
│  record_to_yaml.py <run-dir>                           │
│      │  逐 op：标注落点 →（前帧, 当前帧）双图喂 AI       │
│      ▼                                                 │
│  Run_Dir/                                              │
│    ├─ screenshots_marked/   标注点击位置（人工核对）    │
│    ├─ ai_calls.json         每次 AI 调用日志（debug/重跑）│
│    └─ cases.yaml            最终合规用例 → validate_suite │
└────────────────────────────────────────────────────────┘
                          │  研发评审（smoke_approved: false → true）
                          ▼
                  模块仓库 smoke/cases.yaml
```

**双图策略**（反推准确率关键）：
- op_1 的「前帧」取 `op_000_initial.png`（录制前整屏，解决首步无前序帧）；
- op_N≥2 的「前帧」取 `screenshots/op_{N-1}.png`（上一步原图），「当前帧」取 `screenshots_marked/op_N.png`（标了红十字/箭头）。
- prompt 针对三类场景调优：**无文字视觉控件**（颜色块/形状/缩略图/图标）、**立即跳页按钮**（Apply/确定/OK 抬手即跳走）、**首步 Initial 前帧**；多并列小目标必须写「从左数第 N 个 + 特征名」。

---

## 3. 核心能力清单

| # | 能力 | 说明 |
|---|------|------|
| R1 | **录制（事件 + 双图 + 指纹）** | `getevent` 与 `screencap` 并发不撞 transport；录制前抓 Initial 截图；每次抬手一张 curr 截图；采集品牌/OS/芯片/分辨率/序列号。单次截图失败 → 该步占位 `screenshot=None`、不中断。 |
| R2 | **AI 视觉反推（双图驱动）** | 逐 op 把（前帧, 当前帧, op_type, 坐标）喂多模态 AI，反推语义化 `action`，标 `label_source=ai`。落盘 `ai_calls.json` + `screenshots_marked/`。默认模型 `glm-4.6v-flash`，可 `--model` 覆盖。 |
| R3 | **AI 失败容错（不丢数据）** | 单步 AI 失败（超时/限流/网络/解析失败）→ 降级为坐标级 step（`label_source=none`、断言 `pending_review`），整次反推不中断；失败原因记 `ai_calls.json`；指向同一 Run_Dir **重跑即覆盖**，无需重录。 |
| R4 | **合规 YAML 输出与校验** | 字段对齐 `YAML用例Schema规范.md`：`id` 符 `SF-YYYYMM-XXXXXX-NN`、`level↔priority`、`smoke_eligible=true`/`smoke_approved=false`、`teardown` 末尾 `@adb:home`。命中真机依赖关键词 → `device=real_device_only`。写盘后 `validate_suite` 0 错误。 |
| R5 | **跨平台变体合并** | 多台不同品牌+芯片真机分别录制 → `--merge` 合并为单一用例的 `platform_branches`（方案 B），各分支标 `recorded_on`，**不归一化各平台 AI 文案**。 |
| R6 | **产物落盘与入仓最小化** | 中间产物（截图/标注图/json）留本地 Run_Dir 便于 debug；模块仓库 `smoke/` 只入 `cases.yaml`（`.gitignore` 已排除中间产物）。 |
| R7 | **复用既有、不造轮子** | 复用 `EventCapture`/`DeviceAdapter`/`FingerprintCollector`/`VariantMerger`/`validate_suite`/`generate_cases` 的 OpenAI 客户端；不依赖 `uiautomator dump`；既有测试 0 回归。 |

---

## 4. 回放执行机制（研发必读：直接影响用例怎么写、怎么稳）

> 录制反推用例不是交给 AI 自由发挥执行，而是 `autoglm_test/runner.py` 的**逐步回放**。理解下面四件事，才能产出「一次过、少返工」的用例。

### 4.1 `exec_mode: replay` — 逐步回放，不让 AI 越权多走

录制反推用例统一写 `exec_mode: replay`（生成端已自动写入）。含义：每个 step 只让执行 Agent **看当前屏做一个原子动作**就交回 runner，不自治多步、不提前 finish，避免 AI 把录制好的步骤序列打乱。

### 4.2 坐标优先 + 视觉兜底（`replay_ratio`）— 治「选第 N 个小目标」点不准

**问题**：颜色块 / 形状 / 缩略图这类「一行并列小目标选第 N 个」，执行端 Agent 估小目标坐标极不稳（常点到画笔按钮 / 点飞回桌面）。

**方案（A′ 归一化比例坐标）**：这类 tap 步写 `replay_ratio: [rx, ry]`，其中 `rx = 录制点击x / 录制屏宽`、`ry = 录制点击y / 录制屏高`，**分辨率无关**。runner 回放时：

1. **坐标优先**：读当前设备 `wm size` 把比例还原成像素，直接 `adb tap`（同机/同系列一次必中、不调 AI、换分辨率自动缩放、用例不用改）。
2. **视觉兜底**：只有当该步 `assertion` 没过（异形设备比例飘了），才退回让 Agent 视觉补点一次。

**生成端自动写入条件**：仅对 **tap 步** 且 `action` 命中「从左数第 N 个 / 第 N 个」序号或「色块 / 缩略图」强名词时写 `replay_ratio`；导航 / 滑动 / 开关 / 普通按钮步**不写**（仍走视觉，避免坐标漂移误点）。

> **手写/手改 `replay_ratio` 注意 YAML 缩进**：列表项要归属到键下，行内写法最不易错：
> ```yaml
> - action: 选择颜色行从左数第3个青紫双色色块作为图标主题色
>   assertion: 颜色行从左数第3个色块带选中描边
>   timeout: 90
>   replay_ratio: [0.5373, 0.6097]     # 推荐行内写法
> ```
> 若用块列表，`- 0.5373` 必须与 `replay_ratio:` 同级或更深缩进，否则 YAML 解析报 `mapping values are not allowed here`。

#### 4.2.1 横向滑块：复用 `replay_anchor + replay_swipe`

亮度、字号、字重这类横向滑块首次拖动失败、重试通过时，先检查已有 Launcher 范例
（`launcher/_singles/12_SF-202310-837492-01.yaml`），复用锚定滑动机制。
上文“不自动写入滑动坐标”是生成器策略，不限制研发依据实际证据手工配置 `replay_swipe`。

1. **先取证再写坐标**：同一页面状态下用截图确认轨道、UI dump 确认 resource-id 和 bounds。
   截图不能证明 ID；不要把 Launcher 的 `id=seekBar` 或 y=0.639 直接复制到 Settings。
2. **锚点指向轨道**：支持 `id=<resource-id 后缀>`、`text=<精确文案>`，不支持 class/XPath。
   轨道上方的标题不能作滑动锚点，否则 y 会校正到标题行。同名滑块优先用与轨道 bounds
   一致、且能区分业务的容器 ID；Fonts 的两个 `tran_seekbar` 分别用
   `font_size_seekbar_container`、`font_weight_seekbar_container`。
3. **比例相对全屏**：`[rx1, ry1, rx2, ry2, duration_ms]`，不是控件内部比例。
   runner 将两端 y 校正到锚点中心、x 夹进锚点 bounds。起终点选轨道内部，时长可参考 700ms；
   反向滑动起点优先承接上一步终点。不同版面仍需重新核实原始坐标。
4. **保留业务验证**：正常滑动直接走 ADB，在 `exec_mode: agent` 下也生效，导航仍可用 Agent。
   亮度读 `system.screen_brightness`，字重读 `secure.font_weight_for_launcher`；
   字号页内读 `system.font_size_for_launcher`，退出后再读 `system.font_scale`。
   保留基线与清理，允许短时间轮询，不放宽阈值，不用 `settings put` 代替被验证的 UI 操作。
5. **了解回退边界**：锚点未命中、dump 失败或纵向校正超过屏幕对角线 20% 时，沿用原坐标。
   多个命中优先取包含路径中点的候选，否则取最近候选；唯一业务锚点更可靠。
   只有断言判否且配置了 assertion_checker 等必要条件时，才触发视觉兜底；不能假设找不到
   锚点必然报错或必然转 AI。
6. **验证首次成功率**：静态校验和机制单测之后，关闭整条用例重试做连续真机回归；核查
   `executor=adb_replay`、`fallback_used` 和命令断言值。重试或视觉兜底后通过，不等于
   已证明确定性滑动稳定。

2026-09-17 TranSettings 落地记录（坐标待修改后真机回归）：

| 操作 | 锚点 | 1208×2644 下的轨道证据 | 回放比例 |
|------|------|-------------------------|----------|
| 亮度向右 | `id=tran_seekbar` | 实机 Display & Brightness dump：`[188,2078][1100,2178]` | `[0.50,0.805,0.90,0.805,700]` |
| 亮度向左 | 同上 | 同上 | `[0.90,0.805,0.16,0.805,700]` |
| 字号向右 | `id=font_size_seekbar_container` | 本地 Fonts `_d.xml`：`[67,2119][1141,2219]` | `[0.50,0.820,0.91,0.820,700]` |
| 字重向右 | `id=font_weight_seekbar_container` | 本地 Fonts `_d.xml`：`[73,2461][1135,2561]` | `[0.50,0.950,0.90,0.950,700]` |

这些值用于对应页面的初始定位，不能视为跨机型通用坐标。亮度背光不进入截图像素，不能复用
Launcher 的 `@luma` 阈值作为亮度结果判据。

### 4.3 步级幂等（`idempotent: true`）— 治 toggle 开关被「点反」

**问题**：toggle 开关步（如 Glow Effect、Follow System Colors）依赖「点击前状态」。录制态与回放态不一致时，「点击切换」会把开关反向翻转 → 断言失败。

**方案**：给开关步标 `idempotent: true`（生成端对「断言含『开关』」的步自动标）。runner 执行该步 action **前**，先用 `step.assertion` 判断「目标态是否已成立」：已成立 → 跳过该 action（标 `skipped`），不成立才执行。这样无论回放前开关是开是关，最终都收敛到目标态、不会被点反。

> **只给开关 / 单选这类「目标态明确、可单帧判定」的步开**，导航 / 选择步不要开（避免误判已达成而错跳真实操作）。

### 4.4 断言裁判 429 重试退避 — 治限流导致断言降级 / 幂等失灵

断言裁判模型（`glm-4.6v-flash`）并发高时会返回 `429 该模型当前访问量过大（智谱 1305）`。`VisionJudgeClient` 已内置**指数退避重试**：命中 429 / 5xx / 超时 → 退避重试（默认 3 次、基准 1.5s、单次封顶 8s、带抖动），重试用尽才走降级。可用环境变量覆盖：`AUTOGLM_ASSERT_MAX_RETRIES`、`AUTOGLM_ASSERT_BACKOFF`。

> 429 是**账号级**并发限制（同账号多个 key 共享额度，多开 key 不增并发）。若仍频繁限流：调小 team_smoke 并行设备数、调大重试次数、或让裁判用**另一个账号**的 key 与执行 Agent 分流。

### 4.5 `select_branch()` — 按设备指纹选平台分支（不靠 AI）

含 `platform_branches` 的用例，执行前由 `runner.select_branch()` 按真机指纹**确定性**选分支（详见 §9）。AI 只在选定分支后逐步执行时才介入。

---

## 5. 阶段 0：一次性环境准备（首次做一遍）

> **推荐：一键 setup（首次必跑，真机执行尤其必须）**。本分享包已自带底层 Agent `Open-AutoGLM`（在与本指南同级的 `Open-AutoGLM/` 目录），`setup` 脚本会一键完成「装 Open-AutoGLM（真机执行端 PhoneAgent 依赖）+ 装框架依赖 + 生成 `.env`」。
>
> ```powershell
> cd autoglm-test-automation
> .\setup.bat          # Windows；Linux/macOS 用：bash setup.sh
> ```
>
> 跑完后只剩一步：编辑 `.env` 填入 `AUTOGLM_API_KEY`（智谱 Key），再 `adb devices` 确认真机已连。
> **只生成用例、不在本机真机执行**时，可不装 Open-AutoGLM（setup 里这步失败/跳过不影响生成）；但**真机回放执行（§21）必须先跑过 setup 把 Open-AutoGLM 装上**，否则执行端 PhoneAgent 不可用。

若想手动逐步执行（等价于 setup 做的事）：

```powershell
# 1. 进入工程目录（解压分享包后，cd 进与本指南同级的 autoglm-test-automation 子目录；后续所有命令都在此目录执行）
cd autoglm-test-automation

# 2. 安装底层 Agent Open-AutoGLM（真机执行端 PhoneAgent 必需；只生成用例可跳过）
py -m pip install -e ..\Open-AutoGLM\

# 3. 安装依赖（含 openai / pillow / pyyaml）
py -m pip install -r requirements.txt

# 4. 配置 API Key（多模态反推 + 断言裁判必需）
copy .env.example .env
#   编辑 .env，填入：AUTOGLM_API_KEY=你的智谱Key
#   申请地址：https://open.bigmodel.cn/

# 5. 确认真机已连上
adb devices
#   应看到目标设备处于 device 状态，记下序列号（如 16306705AR100136）
```

✅ **通过判据**：`adb devices` 能看到目标真机；`.env` 里 `AUTOGLM_API_KEY` 已填；真机执行场景下 `py -c "import phone_agent"` 不报错（Open-AutoGLM 已装）。

### 安装 ADB Keyboard（所有设备必装）

ADB Keyboard 用于让执行 Agent 在设备上输入文字。**用例含文字输入步骤时不装会失败**；真机和虚拟机都要装（鸿蒙设备用原生输入法可不装）。

```powershell
# 1. 下载 APK
#    https://github.com/senzhk/ADBKeyBoard/blob/master/ADBKeyboard.apk

# 2. 安装到设备（多设备时加 -s <序列号>）
adb install ADBKeyboard.apk
#   指定设备示例：adb -s 16306705AR100136 install ADBKeyboard.apk

# 3. 启用：设置 → 系统 → 语言和输入法 → 虚拟键盘 → 管理键盘 → 开启 ADB Keyboard
#    或直接用命令启用：
adb shell ime enable com.android.adbkeyboard/.AdbIME

# 4. 设为默认输入法
adb shell ime set com.android.adbkeyboard/.AdbIME

# 5. 验证（输出应包含 com.android.adbkeyboard/.AdbIME）
adb shell ime list -s
```

> `run_launcher.ps1` 启动时的环境自检会检查「ADB Keyboard ✅ 已安装」（见 `_run.log` 第 3 项）；若提示未安装，按上面 5 步装好再跑。

✅ **通过判据**：`adb shell ime list -s` 输出含 `com.android.adbkeyboard/.AdbIME`。

---

## 6. 阶段 1：录制（不调 AI，可离线）

```powershell
# <序列号> 换成你的真机序列号，<module> 换成你负责的责任模块（如 app-launcher）
py scripts\team_smoke\record_case.py --device <序列号> --module <module> --collector screencap
```

📌 **launcher 实例**（Infinix/XOS/高通真机 `16306705AR100136`）：

```powershell
py scripts\team_smoke\record_case.py --device 16306705AR100136 --module app-launcher --collector screencap
```

终端出现「录制中（screencap）……」后：

1. 在真机上**手动、放慢节奏**走一遍要测的操作流程（点击、长按、滑动）。
2. 每个动作**抬手后稍停 0.5~1 秒**，让工具抓到稳定的「抬手截图」。
3. 走完整条流程后，回终端按 **Ctrl+C** 结束。

**产出**：终端打印 Run_Dir 路径与「下一步」命令。

✅ **通过判据**：Run_Dir 下有 `operation_sequences.json`、`fingerprints.json`、`screenshots/op_000_initial.png` 及若干 `op_NNN.png`。

**录制小贴士**
- 操作要「干净」：避免无意义来回滑动，多余动作会变成多余 step。
- 立即跳页的按钮（Apply / 确定 / OK）也能反推（前后两帧对比识别）。
- 单次截图偶发失败不影响录制：该步占位 `screenshot=None`、流程继续，反推时退化为坐标级。

---

## 7. 阶段 2：AI 反推生成 YAML

```powershell
py scripts\team_smoke\record_to_yaml.py <run-dir> --module <module> --name "用例名称" --priority P0
```

📌 **launcher 实例**（用阶段 1 打印的 Run_Dir，模块 `app-launcher`）：

```powershell
py scripts\team_smoke\record_to_yaml.py scripts\team_smoke\_record_runs\app-launcher_16306705AR100136_20260612_102952 --module app-launcher --name "图标风格设置" --priority P0
```

- `--name`：用例名（如「图标风格设置」）。
- `--priority`：`P0` / `P1` / `P2`（决定 level，缺省 P2）。
- `--output`（可选）：**缺省落在 `<run-dir>\cases.yaml`**（与 screenshots / ai_calls.json 同目录，自包含）。要落到模块仓库才显式传 `--output smoke_cases\<module>\cases.yaml`。
- `--model`（可选）：默认 `glm-4.6v-flash`。

**看退出码判断结果**

| 退出码 | 含义 | 怎么做 |
|--------|------|--------|
| `0` | ✅ 校验通过（`validate_suite` 0 错误） | 进入阶段 3 核对 |
| `1` | 校验失败（cases.yaml 已保留，终端列出错误项） | 按错误项修正，或重跑反推 |
| `2` | 客户端/参数错误（多半没配 `AUTOGLM_API_KEY`） | 回阶段 0 配 `.env` |
| `3` | Run_Dir 不存在或缺文件 | 确认路径，或重录 |

**反推失败可重跑（无需重录）**：部分步骤 AI 失败会降级为坐标级（`label_source=none`、断言 `pending_review`），其余正常。**直接对同一 Run_Dir 重跑**即覆盖重生成。失败原因见 `ai_calls.json` 的 `failed_reason`。

✅ **通过判据**：退出码 0，`<run-dir>\cases.yaml` 已生成（最后一行打印绝对路径）。

---

## 8. 阶段 2b：一个模块生成多条用例

> **一句话**：本工具「**一次录制 = 一条用例**」，`record_to_yaml.py` 一次产出 1 条且写盘**整体覆盖**。一个模块多条用例靠「多次录制 + 各自反推到独立文件 + 手工汇总」。

**⚠️ 覆盖坑**：不同 Run_Dir 默认各写各自目录、互不影响；但若把第 2 个 Run_Dir 用 `--output` 指到**同一个文件**会直接覆盖。`--merge` **不是**生成多条，而是把同一条用例的多平台录制合并成 1 条带 `platform_branches` 的用例（见 §9）。

**步骤**
1. 每个场景各录一次（每条流程一个独立 Ctrl+C 会话）。
2. 每条各自反推（默认各落各自 run-dir，天然不互相覆盖）：
   ```powershell
   py scripts\team_smoke\record_to_yaml.py <Run_Dir_A> --module app-launcher --name "用例A" --priority P0
   py scripts\team_smoke\record_to_yaml.py <Run_Dir_B> --module app-launcher --name "用例B" --priority P1
   ```

   📌 **launcher 实例**（app-launcher 两条用例，各录各反推）：
   ```powershell
   # 用例1：图标风格设置
   py scripts\team_smoke\record_case.py --device 16306705AR100136 --module app-launcher --collector screencap
   py scripts\team_smoke\record_to_yaml.py <图标风格设置的Run_Dir> --module app-launcher --name "图标风格设置" --priority P0
   # 用例2：桌面布局切换
   py scripts\team_smoke\record_case.py --device 16306705AR100136 --module app-launcher --collector screencap
   py scripts\team_smoke\record_to_yaml.py <桌面布局切换的Run_Dir> --module app-launcher --name "桌面布局切换" --priority P1
   # 各自落在自己 Run_Dir\cases.yaml，再手工汇总到 smoke_cases\app-launcher\cases.yaml
   ```
3. 手工汇总成模块一份 `cases.yaml`：把各 run-dir `cases.yaml` 里 `cases:` 的 case 块并列到同一个 `smoke\cases.yaml`，`suite:` 只保留一份。
4. 汇总后自查：各条 `id` 互不重复；`validate_suite` 0 错误；中间产物不入仓。

| 诉求 | 用法 |
|------|------|
| 一条用例（单平台） | 阶段 1 + 阶段 2 |
| 一条用例（多平台合并） | §9 `--merge` |
| **一个模块多条用例** | 本阶段：多次录制 → 各自反推 → 手工汇总 `cases:` 列表 |

---

## 9. 阶段 4（可选）：跨平台合并 + 按指纹选分支

同一条用例在不同品牌+芯片真机上菜单可能不同（HIOS vs XOS）。分别录制后合并成一条带 `platform_branches` 的用例：

```powershell
# 1. HIOS 真机录一次 → Run_Dir_A
py scripts\team_smoke\record_case.py --device <HIOS序列号> --module <module> --collector screencap
# 2. XOS 真机录一次 → Run_Dir_B
py scripts\team_smoke\record_case.py --device <XOS序列号> --module <module> --collector screencap
# 3. 合并反推（两个 Run_Dir + --merge）
py scripts\team_smoke\record_to_yaml.py <Run_Dir_A> <Run_Dir_B> --merge --module <module> --name "用例名称"
```

📌 **launcher 实例**（HIOS/MTK `16464255C2000020` + XOS/高通 `16306705AR100136` 合并「图标风格设置」）：

```powershell
# 1. HIOS 真机录一次
py scripts\team_smoke\record_case.py --device 16464255C2000020 --module app-launcher --collector screencap
# 2. XOS 真机录一次
py scripts\team_smoke\record_case.py --device 16306705AR100136 --module app-launcher --collector screencap
# 3. 合并反推（HIOS 的 Run_Dir 在前作 default_branch，可按需调整顺序）
py scripts\team_smoke\record_to_yaml.py <HIOS的Run_Dir> <XOS的Run_Dir> --merge --module app-launcher --name "图标风格设置" --priority P0
# 产出含 platform_branches 的单条用例（HIOS:MTK / XOS:高通 两分支），见 casesmp.yaml 样例
```

合并后每分支带 `recorded_on`（品牌/OS/芯片/分辨率/序列号），各平台 AI 文案各自保留、不归一化。

**执行端怎么选分支？——不靠 AI，靠设备指纹确定性匹配**

`runner.select_branch()` 执行前自动跑一遍（研发无需干预）：

1. **读真机指纹**（adb getprop，非 AI）：
   - `brand_os`：`ro.tranos.type` / `ro.os_product.series` → HIOS / XOS；兜底按品牌（TECNO→HIOS、Infinix→XOS）。
   - `chip`：`ro.board.platform` / `ro.hardware` → MTK / 高通 / 展锐。
2. **打分取最高**：`brand_os` 命中 +2、`chip` 命中或 `any` +1。
3. **降级顺序**：精确(brand_os+chip) > 仅 brand_os > `default_branch` > 顶层 `steps`。未知设备也能兜底跑顶层步骤。

| 实测设备 | 选中分支 |
|---------|---------|
| HIOS + MTK | HIOS 分支（2+1=3） |
| XOS + 高通 | XOS 分支（2+1=3） |
| 其它机器（都不匹配） | `default_branch` 兜底 |

> 落地提示：分支 `match.chip` 取值须是 runner 认得的 `MTK`/`高通`/`展锐`/`any`（工具自动回填）；要「不限芯片、只认系统」就设 `any`。
> **小目标 `replay_ratio` 是按各平台分辨率算的**：HIOS/XOS 分支各自的颜色/形状步要用各自录制坐标算出的比例。合并产物里某平台分支若缺 `replay_ratio`，该平台这步会回退视觉——需要的话对该平台单独补录或补比例。

### 显式跳过不支持的平台

`platform_branches` 可设置 `skip: true` 和 `skip_reason`。`skip` 仅接受布尔值，缺省为 `false`；原因必须为非空字符串，省略时使用“当前设备不支持此平台分支”。命中后在业务 setup/teardown、归位、录屏及模型调用之前返回 `skipped`，`step_results` 为空。整套件全部命中显式平台 skip 时，套件业务 setup/teardown 也不执行；其他场景保留原生命周期。

仅支持 MTK 的用例保留顶层原步骤，并用锚点复用：

```yaml
steps: &mtk_steps
  - action: "原业务操作"
platform_branches:
  - label: MTK
    match: {chip: MTK}
    steps: *mtk_steps
  - label: unsupported
    match: {}
    skip: true
    skip_reason: 仅支持 MTK 平台
default_branch: unsupported
```

MTK 分支必须排在 unsupported 前：旧规则对缺省 chip 同样加 1 分，同分取先出现者。芯片限制不要同时写 `brand_os`，避免品牌命中 +2 抢走分支。unknown、高通、展锐选 unsupported，MTK 选原步骤。

兼容语义：无分支仍执行顶层步骤；非 skip 分支的空 `steps` 仍回退顶层，**空步骤不等于跳过**。打分、同分顺序、default_branch 回退保持原样；`select_branch()` 继续返回步骤列表，新增 `select_platform_branch()` 返回分支对象，由执行器识别显式 skip。

---

## 10. 阶段 3：本地核对（研发自查）

对照看两样：
1. `<run-dir>\cases.yaml` —— 生成的用例。
2. Run_Dir 下 `screenshots_marked\` —— 标了点击位置的截图，确认每步点的是对的元素。

**核对清单**
- [ ] 每个 step 的 `action` 描述准确（开关/按钮名/滑动方向对不对）。
- [ ] `label_source: none` 或断言 `status: pending_review` 的步骤：AI 没认出来，**人工补**菜单标签和预期断言。
- [ ] 「选第 N 个小目标」步是否带 `replay_ratio`（颜色块/形状/缩略图应有；缩进正确，§4.2）。
- [ ] toggle 开关步是否带 `idempotent: true`（§4.3）。
- [ ] `device` 字段：涉及 SIM/运营商/OOBE/恢复出厂/OTA/重启/平板/双系统 → `real_device_only`，否则 `any`。
- [ ] `responsibility_field` / `dept_l2` / `dept_l3` 不是「待填写」（若是，确认 `--module` 对齐明细表「责任模块」）。
- [ ] `teardown` 末尾有 `@adb:home`。
- [ ] **断言可单帧判定**（见 §12）。

> 改完 YAML 后可重跑校验确认仍 0 错误。**手改后不要再重跑反推**（会覆盖手改）。

✅ **通过判据**：每步语义准确，`pending_review` 已人工确认，字段无「待填写」。

---

## 11. 阶段 5：提交评审

1. 把核对好的 `cases.yaml` 放到**模块代码仓库** `smoke/cases.yaml`（仓库只入 `cases.yaml`，Run_Dir 中间产物不入仓）。
2. 保持 `smoke_approved: false`，提 MR 交**领域研发负责人**评审。
3. 评审通过后由负责人置 `smoke_approved: true`，纳入冒烟集。

---

## 12. 字段映射与规则（落地以 `用例生成-详细设计.md` 与两份 Schema 规范为准）

- `id`：自动生成 `SF-YYYYMM-XXXXXX-NN`（同文件去重）。
- `module` / `responsibility_field` / `dept_l2` / `dept_l3`：以 `--module` 为键，按 `07-参考/仓库、目录明细表.xlsx` 回填，**不留「待填写」**（如 `app-launcher` → 桌面 / 桌面开发部 / 系统应用开发部）。
- `level↔priority`：P0→L1、P1→L1、P2→L2（缺省 L2）。
- `exec_mode: replay`：录制反推用例固定逐步回放（生成端自动写）。
- `replay_ratio: [rx, ry]`：仅小目标 tap 步（§4.2），坐标优先回放。
- `idempotent: true`：toggle 开关步（§4.3），动作前判目标态、已成立则跳过。
- `@adb:` 直通替换：AI 文案命中「回桌面 / 返回 / 切横竖屏 / 重启」等 → 自动替换为 `@adb:home` / `@adb:back` / `@adb:rotate_landscape` / `@adb:rotate_portrait` / `@adb:reboot`（与长按/拖动/插卡等混合手势时保守不替换）。`@adb:` 指令在 YAML 中**必须加引号**。
  - **硬件键（音量键）**：`@adb:volume_up` / `@adb:volume_down` / `@adb:volume_mute`。物理键不是触摸事件、**录制抓不到**，需在用例里**手工写**（如音量弹框测试第一步写 `action: "@adb:volume_up"` 触发弹框，后续滑音量条/点三个点再走触摸录制）。
- `device` 判定：`name` + 所有 step 文本命中真机依赖关键词（SIM / 运营商 / OOBE / 恢复出厂 / OTA / 重启 / 平板 / 双系统 等）→ `real_device_only`，否则 `any`（判定基于 @adb 替换前的 AI 原文，单纯 reboot 仍判 `real_device_only`）。
- `smoke_eligible: true` / `smoke_approved: false`；AI 补充断言标 `status: pending_review` 等评审。
- `teardown` 默认补 `"@adb:home"`，保证用例自包含、单独执行也能清场回桌面。

### 参考：一条合规用例的关键字段（节选）

```yaml
suite:
  name: 图标风格设置
cases:
- id: SF-202606-515464-01
  name: 图标风格设置
  module: app-launcher
  responsibility_field: 桌面
  dept_l3: 桌面开发部
  dept_l2: 系统应用开发部
  level: L1
  tags: [smoke, app-launcher, auto-generated]
  smoke_eligible: true
  smoke_approved: false
  device: any
  priority: P0
  exec_mode: replay              # 录制反推用例：逐步回放
  steps:
  - action: "@adb:edit_mode"     # @adb 直通，必须加引号
    assertion: 桌面底部出现含壁纸、Widgets、Icon Style、Settings 的编辑功能栏
    timeout: 15
  - action: 选择颜色行从左数第3个青紫双色色块作为图标主题色
    assertion: 颜色行从左数第3个色块带选中描边        # 可单帧判定
    timeout: 90
    replay_ratio: [0.5373, 0.6097]                  # 小目标：坐标优先回放
  - action: 点击 Glow Effect 开关，关闭流动发光效果
    assertion: Glow Effect 开关显示为灰色关闭态
    timeout: 90
    idempotent: true                                # toggle：幂等前置防点反
  teardown:
  - action: "@adb:home"          # 默认归位
    timeout: 15
```

---

## 13. 断言书写规范（可单帧判定）

> 让每条 `assertion` 都能被「只看一张截图」的视觉裁判可靠核对，避免反复返工。录制反推已按此生成；手写/手改也必须遵守。

**四条硬规则**
1. **用结果状态，禁用变化动词**：不要写「变为/不再/更新为/切换为/变化/恢复」——单帧只看得到「当前是什么」。
2. **只断言可见且稳定的元素**：选中边框、开关颜色（蓝/橙=开启，灰=关闭）、可见文字/标签、滑块档位文字、页面标题。
3. **禁止断言不可见/难分辨内容**：发光、动画、渐变、「图标预览主题色」等细微差异。
4. **一条断言只核对一个可见点**：不要「A 且 B」复合。

| 反例（会反复翻车） | 正例（可单帧判定） |
|---|---|
| Glow Effect 开关**变为关闭**，预览**不再发光** | Glow Effect 开关**显示为灰色关闭态** |
| 颜色被选中，图标预览**更新为**该主题 | 颜色行从左数第3个色块**带蓝色选中描边** |
| 形状**切换为**圆形，预览轮廓**变为**圆形 | 形状选择区圆形选项**带选中边框** |
| 页面**切换到**图标样式界面 | 页面顶部标题**显示** Icon Style |

> 断言只验「最终状态」，不验「这一步动作有没有真正点到」。动作没点到时断言会如实 FAIL——这是真实发现。

---

## 14. 参数与退出码

`record_to_yaml.py` 参数：

| 参数 | 说明 |
|------|------|
| `<run-dir>...` | 一个或多个 Run_Dir（多个配合 `--merge`） |
| `--module` | 责任模块（对齐明细表「责任模块」），回填责任田/部门 + 默认输出路径 |
| `--name` | 用例名称（缺省取 Run_Dir 目录名） |
| `--priority` | `P0`/`P1`/`P2`（决定 level；缺省 P2→L2） |
| `--model` | 多模态模型名（默认 `glm-4.6v-flash`） |
| `--base-url` | OpenAI 兼容 base_url（缺省取 `AUTOGLM_BASE_URL` 或智谱 BigModel） |
| `--output` | 输出 YAML 路径（缺省 `<run-dir>\cases.yaml`） |
| `--merge` | 多 Run_Dir 跨平台合并为 `platform_branches` |

退出码：`0` 成功 / `1` 校验失败(保留 YAML) / `2` 客户端或参数错误 / `3` Run_Dir 缺文件。

---

## 15. 环境变量速查

| 变量 | 作用 | 默认 |
|------|------|------|
| `AUTOGLM_API_KEY` | 智谱 API Key（反推 + 断言裁判必需） | 无（必填） |
| `AUTOGLM_BASE_URL` | OpenAI 兼容 base_url | 智谱 BigModel |
| `AUTOGLM_ASSERT_MODEL` | 断言裁判模型 | `glm-4.6v-flash`（.env 配置） |
| `AUTOGLM_ASSERT_MAX_RETRIES` | 断言裁判 429/瞬时错误重试次数 | `3` |
| `AUTOGLM_ASSERT_BACKOFF` | 断言裁判重试基准退避（秒，指数、单次封顶 8s） | `1.5` |

> 执行用 UI Agent 模型（`autoglm-phone`）与反推/裁判模型（`glm-4.6v-flash`）相互独立、互不影响。

---

## 16. 产物文件清单（一次录制 + 反推后）

```
_record_runs/<module>_<serial>_<时间戳>/      ← Run_Dir（默认 scripts/team_smoke/_record_runs/）
├── operation_sequences.json     # 操作序列（op_type/坐标/方向/时间戳/截图路径）
├── fingerprints.json            # 设备指纹（含 resolution，replay_ratio 据此换算）
├── screenshots/
│   ├── op_000_initial.png       # 录制前首帧
│   └── op_001.png ... op_NNN.png# 每次抬手一张
├── screenshots_marked/          # 反推后：标注点击位置（人工核对）
├── ai_calls.json                # 反推后：每次 AI 调用日志（debug/重跑）
└── cases.yaml                   # 反推后：最终合规用例（或落到 --output）
```

> `screenshots/`、`screenshots_marked/`、`ai_calls.json`、`operation_sequences.json`、`fingerprints.json` 已在工程级 `.gitignore` 排除，**不入仓**；仓库只入最终 `cases.yaml`。

---

## 17. 常见问题速查

| 现象 | 排查 |
|------|------|
| 退出码 2 | `.env` 没配 `AUTOGLM_API_KEY`，或 `openai` 没装（`py -m pip install -r requirements.txt`） |
| 退出码 3 | Run_Dir 路径写错，或录制没正常结束（缺 `operation_sequences.json`） |
| 退出码 1 | 看终端列出的 `validate_suite` 错误项逐条改；多为字段缺失/取值不合规 |
| YAML 报 `mapping values are not allowed here` | `replay_ratio` 等列表项缩进错位（§4.2），改行内 `[rx, ry]` 或对齐缩进 |
| 大量步骤 `label_source: none` | 截图糊/界面信息少，或 AI 限流。查 `ai_calls.json` 的 `failed_reason`；网络恢复后对同一 Run_Dir 重跑 |
| 断言大面积 `conf=0.0 降级放行` | 裁判模型 429 限流。已自动重试；持续限流见 §4.4（降并发/调大重试/换账号 key） |
| toggle 开关被点反 | 该步没标 `idempotent: true`，或裁判前置 429 失灵（见 §4.3 / §4.4） |
| 小目标点飞/点到画笔 | 该步没写 `replay_ratio`，或异形设备比例飘了（视觉兜底会补一次） |
| `responsibility_field` 是「待填写」 | `--module` 没对齐明细表「责任模块」（如用 `app-launcher` 而非 `Launcher`） |
| 步骤比实际操作多/乱 | 录制时有多余手势；重录、动作放慢、抬手后稍停 |
| 中文乱码 | 确认在 PowerShell 跑；工具已做 stdout UTF-8；仍异常时 `chcp 65001`，或用 `run_launcher.ps1` |
| `adb devices` 看不到设备 | 检查 USB 线/调试开关，换口；`adb kill-server; adb start-server` |

---

## 18. 源码与文档索引

| 类型 | 路径 |
|------|------|
| 录制采集器 | `scripts/team_smoke/record_case.py`（`ScreencapCollector` + `--collector` 分流） |
| 反推器 | `scripts/team_smoke/vision_reverser.py`（`VisionAIReverser`，调优 prompt，`DEFAULT_MODEL=glm-4.6v-flash`） |
| 反推 CLI | `scripts/team_smoke/record_to_yaml.py`（单 run-dir / `--merge` / `replay_ratio` 写入） |
| 执行引擎 | `autoglm_test/runner.py`（`select_branch` / 坐标优先回放 `_run_replay_tap` / 视觉兜底 / 幂等前置） |
| 数据模型 | `autoglm_test/models.py`（`TestStep.replay_ratio` / `idempotent` / `TestCase.exec_mode`） |
| 加载器 | `autoglm_test/loader.py`（解析 `replay_ratio` / `idempotent` / `platform_branches`） |
| 断言裁判 | `autoglm_test/assertion.py`（`VisionJudgeClient` 含 429 重试退避） |
| 执行封装 | `scripts/team_smoke/run_launcher.ps1`（UTF-8 + 落盘 `_run.log`） |
| 试金石用例 | `scripts/team_smoke/smoke_cases/launcher/casesmp.yaml`（HIOS+XOS 双分支） |
| 用例生成规则 | `08-详细设计/01-用例生成/用例生成-详细设计.md` §3.3.8「方式三 v2」 |
| Schema 规范 | `08-详细设计/01-用例生成/YAML用例Schema规范.md` |
| 需求/设计/任务 | `.kiro/specs/device-record-vision-ai-cases/{requirements,design,tasks}.md` |

---

## 19. 已验证 / 边界

- ✅ `screencap` 与 `getevent` 并发不撞 transport（实测）。
- ✅ `glm-4.6v-flash` 双图反推 14 步长流程 100% AI 调用成功。
- ✅ 试金石用例（图标风格设置 / XOS 真机）端到端一次过：颜色、形状两个小目标坐标优先直点（`agent_steps=0`）、Glow Effect 开关幂等跳过、断言全程 conf 1.0 无降级。
- ✅ 既有 286+ 测试 0 回归；Property PBT 全绿。
- ⚠️ AI 反推质量取决于截图清晰度与界面信息量；`label_source=none` 步需研发按 `pending_review` 人工补菜单标签。
- ⚠️ HIOS 分支若用共享顶层 steps（无各自 `replay_ratio`），HIOS 真机上小目标步仍走视觉；要坐标优先须用 HIOS 录制坐标单独补。
- ⚠️ 真机集成验证（双平台录制 → 反推 → 合并 → runner 选分支）需研发本地手动执行。

---

## 20. 一页流程图

```
环境准备(一次)         录制                     反推                     核对              提交
─────────────    ──────────────────    ──────────────────────    ─────────────    ──────────────
pip install      record_case.py        record_to_yaml.py         看 cases.yaml     放模块仓库
配 .env Key      --collector screencap  <run-dir> --module ...    + marked 截图     smoke/cases.yaml
adb devices      手动操作→Ctrl+C         退出码 0?                  补 pending_review  smoke_approved
                 → Run_Dir              失败→改文案/重跑同 run-dir   查 replay/幂等/device =false → MR 评审
```

---

## 21. 在真机上回放执行生成的用例（run_launcher.ps1）

用例生成后，用 `scripts\team_smoke\run_launcher.ps1` 在真机上回放执行做验证。它封装了 `py -m autoglm_test run`，自动处理 PowerShell 中文/emoji 乱码（强制 UTF-8）并把输出同时落盘 `_run.log`；执行时按设备指纹 `select_branch` 选分支、对小目标步走坐标优先回放、对开关步走幂等前置、断言交视觉裁判判定。

> 前置：**首次先在 `autoglm-test-automation` 跑过 `setup.bat`/`bash setup.sh`**（真机执行依赖底层 Agent Open-AutoGLM，setup 已把随包自带的 `..\Open-AutoGLM` 装好；未装则执行端 PhoneAgent 不可用、AI 步骤跑不了，详见 §5）；`adb devices` 能看到目标真机；`.env` 已配 `AUTOGLM_API_KEY`（执行时断言裁判要调模型）。cwd 在 `autoglm-test-automation`（脚本内部会自动定位包根）。

### 最简用法：改脚本默认值，然后一行启动

**第 1 步**：用编辑器打开 `scripts\team_smoke\run_launcher.ps1`，把顶部 `param(...)` 块里这两行默认值改成你的（其余可不动）：

| 参数 | 脚本默认值 | 改成 |
|------|-----------|------|
| `$DeviceId` | `"16306705AR100136"` | **你的真机序列号**（`adb devices` 查到的那串） |
| `$SuitePath` | `"scripts\team_smoke\smoke_cases\launcher\casesmp.yaml"` | **你的 cases.yaml**（相对包根，如 `scripts\team_smoke\smoke_cases\<module>\cases.yaml`） |

> 另外三个一般保持默认即可，按需再改：`$Output`（结果目录）、`$LogFile`（日志路径）、`$Record`（录屏策略 `all`/`failed_only`/`none`）。

**第 2 步**：直接运行（无需任何参数）：

```powershell
.\scripts\team_smoke\run_launcher.ps1
```

> 进阶（可选）：不想改脚本也可临时传参覆盖，如
> `.\scripts\team_smoke\run_launcher.ps1 -DeviceId <序列号> -SuitePath <你的cases.yaml>`；
> 只跑 P0、失败即停加 `-ExtraArgs '--priority','P0','--stop-on-failure'`。

### 看执行结果

- **实时输出 + `_run.log`（UTF-8）**：重点关注三类行——
  - `replay 坐标点击: ratio=(…) → (x,y)`：小目标坐标优先命中（`agent_steps=0` 即没调 AI、一次点准）。
  - `断言[SKIP-幂等]`：开关步幂等前置命中、目标态已成立、跳过点击（不会被点反）。
  - `断言[PASS/FAIL]`：每步视觉裁判结论（含证据与置信度）。
- **结构化报告**：`<Output>\report.json` + `summary`（HTML），可下钻每步截图核对。
- 若断言出现 `conf=0.0 降级放行`：是裁判模型 429 限流，已自动重试；持续限流见 §4.4（降并发 / 调大 `AUTOGLM_ASSERT_MAX_RETRIES` / 换账号 key）。


---

## 22. 写带登录态的用例（`@case:` + `${SECRETS.*}`）

录制反推适合「无登录态、当前页可直接复现」的步骤；但很多业务（云空间、账号中心、应用商店）必须先登录才能进入业务页面。本节是配套机制——**登录子用例 + 凭证变量替换**，让登录步骤只写一次、各业务用例 setup 阶段引用即可。

### 22.1 一次准备：填好真实凭证

```powershell
# 在 AI_视觉反推_生成冒烟用例 目录下
copy .secrets\credentials.example.yaml .secrets\credentials.yaml
```

打开 `credentials.yaml`，把占位符填成真实账号/密码：

```yaml
accounts:
  system_shared:                       # 命名空间（自己起名，按业务分组）
    username: "+86 13800138000"        # 真实手机号
    password: "your_real_password"     # 真实密码
    # 其余字段（备用号、quota、owner）按 example 模板保留即可
```

> **安全约束**：`.secrets/credentials.yaml` 已在 `.gitignore` 里、**不会进 git**；严禁把真实账密直接写进 `cases.yaml` 或任何会被跟踪的文件。凭证用完/到期/被禁后只更新 `credentials.yaml`，用例代码不用动。

### 22.2 在 `cases.yaml` 里组织登录子用例 + 业务用例

**关键约束**：登录子用例必须和业务用例**放在同一份 `cases.yaml`** 里（runner 在 `run_suite` 加载时一次建好 `id → TestCase` 注册表；跨文件引用没实现）。

```yaml
suite:
  name: 账号登录场景示例
  setup:  [{action: "@adb:home"}]
  teardown: [{action: "@adb:home"}]

cases:

# 1) 登录子用例：被业务用例通过 @case: 引用
- id: SF-202506-LOGIN01-01
  name: 登录系统共享账号
  tags: [internal, login]              # 用 tag 标识，便于过滤
  smoke_eligible: false                # 不进入冒烟集，只做被引用的子用例
  priority: P3                         # 配合 --priority P0 过滤掉它独立执行
  steps:
  - action: 打开"账号中心"应用
    assertion: 进入账号中心首页
  - action: 点击"登录"按钮
    assertion: 进入登录页面
  - action: 在用户名输入框中输入 ${SECRETS.system_shared.username}
    assertion: 用户名输入框已显示输入的内容
  - action: 在密码输入框中输入 ${SECRETS.system_shared.password}
    assertion: 密码输入框已显示掩码字符
  - action: 点击"登录"按钮
    assertion: 登录成功，回到账号中心首页并显示已登录用户信息
  teardown: []                         # 故意留空，别 @adb:home，否则被踢回桌面

# 2) 业务用例：setup 阶段先跑登录，steps 在登录态下操作
- id: SF-202506-CLOUDSP-01
  name: 云空间-上传文件入口可见
  priority: P0
  setup:
  - action: "@case:SF-202506-LOGIN01-01"   # 内联展开登录子用例的 steps
  steps:
  - action: 在账号中心首页找到并点击"云空间"入口
    assertion: 进入云空间页面
  - action: 查看页面是否有"上传文件"按钮
    assertion: 页面显示"上传文件"按钮且可点击
  teardown:
  - action: "@adb:home"
```

完整示例见 `scripts\team_smoke\smoke_cases\account\cases.yaml`。

### 22.3 工作原理（一句话版）

- `${SECRETS.<namespace>.<field>}`：runner 在每步执行前自动替换 action / assertion 中的占位符。凭证文件查找顺序：套件文件同目录 `.secrets/credentials.yaml` → 向上逐级父目录的 `.secrets/`，取第一个存在的。
- `@case:<case_id>`：runner 把引用的子用例 `steps` 内联展开执行（**不执行子用例自己的 setup/teardown，避免循环**）；任一子步骤失败立即终止。

### 22.4 常见坑

| 现象 | 原因 | 处理 |
|------|------|------|
| 子用例独立跑了一次、又被引用了一次 | 子用例 `smoke_eligible: true` 或没用 `priority: P3` 过滤掉 | 把子用例设 `smoke_eligible: false` + `priority: P3`，运行时加 `--priority P0` |
| 子用例跑完被踢回桌面、业务步骤起不来 | 子用例 `teardown` 加了 `@adb:home` | 子用例 `teardown: []` 留空；归位交给业务用例自己的 teardown |
| 日志出现 `凭证变量未找到: ${SECRETS.x.y}` | `.secrets/credentials.yaml` 不存在或字段名拼错 | 检查文件是否复制好；字段路径 `accounts.<ns>.<field>` 与占位符 `${SECRETS.<ns>.<field>}` 必须一一对应 |
| 运行时报 `@case: 引用的用例 'XXX' 未在当前套件中找到` | 子用例不在同一份 cases.yaml 或 id 写错 | 把登录子用例移到业务用例同一份 cases.yaml；核对 id 拼写 |
