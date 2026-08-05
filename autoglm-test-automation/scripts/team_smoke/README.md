# Team Smoke MVP — 小组级日常冒烟自动化

> 在实验室建成之前，通过 1 台闲置 PC + 5 台手机实现"刷机 → 冒烟 → 报告"全自动化。

> **方案状态**：✅ 已跑通端到端流程（设备发现 → 多机并行刷机 → 跳过 OOBE → AI 冒烟 → HTML 报告）。已在 MTK（TECNO LK7k）+ 高通（Infinix X6878）双平台验证。

## 目录结构

```
scripts/team_smoke/
├── team_smoke.py          # 主编排入口（CLI）
├── team_flash.py          # 多机并行刷机引擎（asyncio）
├── team_smoke.yaml        # 配置文件（设备池 / ROM 来源 / 策略）
├── models.py              # 数据模型（dataclass）
├── config.py              # YAML 配置加载
├── __init__.py            # 模块导出
├── test_models.py         # models 单元测试
├── test_config.py         # config 单元测试
├── test_team_flash.py     # team_flash 单元测试
├── test_team_smoke.py     # team_smoke 单元测试
├── smoke_cases/           # 冒烟用例 YAML（各模块）
│   ├── smartpanel.yaml
│   ├── phone.yaml
│   └── ...
├── work/                  # 工作目录（刷机工具 + ROM 缓存）
│   ├── DeviceUpdate.exe   # 刷机工具（需手动放入）
│   ├── ADBKeyboard.apk    # ADB 输入法（需手动放入）
│   └── rom/               # ROM 下载缓存（自动创建）
│       ├── {serial_1}/    # 每台设备独立子目录，避免并发覆盖
│       └── {serial_2}/
├── test_results/          # 报告输出（自动创建）
│   └── {run_id}/          # 批次目录（时间戳，如 20260529_100920）
│       ├── summary.html   # 汇总报告（含各设备链接）
│       ├── summary.json   # 批次汇总数据
│       ├── smoke.log      # 执行日志
│       └── {serial}/{模块名}/report.html / report.json
└── README.md              # 本文件
```

### 关键目录说明

| 目录 | 用途 | 创建方式 |
|------|------|---------|
| `work/` | 存放 DeviceUpdate.exe 和 ADBKeyboard.apk | 手动创建并放入文件 |
| `work/rom/{serial}/` | 每台设备独立的 ROM 缓存子目录 | 刷机时自动创建 |
| `smoke_cases/` | 冒烟用例 YAML 文件 | 手动放入各模块用例 |
| `test_results/` | 测试报告输出 | 执行后自动创建 |

## 核心流程

```
team_smoke.py（主编排）
    │
    ├── Phase 1: 设备健康检查（adb devices）
    │   ├── adb devices 带重试（最多 3 次，每次间隔 3s，应对 daemon 重启）
    │   ├── 筛选配置中在线的设备
    │   └── 自动发现：ADB 在线但不在 YAML 中的设备
    │       ├── 检测 platform（_detect_platform）后临时加入设备列表
    │       └── role 命名为 {platform}_auto_{N}，默认 case_filter P0+P1
    │
    ├── Phase 2: 并行刷机（team_flash.py）
    │   │
    │   ├── Step 0: ADB 连接健壮性检查
    │   │   ├── adb_ensure_server（3 次重试：kill-server → 等2s → start-server → 等3s）
    │   │   ├── verify_device_online（get-state 检查 + reboot 恢复 + 90s 等待）
    │   │   └── check_oem_unlock（查询 ro.oem_unlock_supported，信息性不阻断）
    │   │
    │   ├── Step 1: SMB 网络盘挂载
    │   │   ├── 高通设备使用 qualcomm_primary（\\10.150.98.24\sw_ver_qcomst）
    │   │   ├── MTK/展锐使用 primary（\\10.150.98.24\sw_ver_sh）
    │   │   └── 主站失败 → 回退 fallback 备站（\\10.205.4.40\sw_version\CI）
    │   │
    │   ├── Step 2: adb getprop 反查机型 + 剥离品牌前缀
    │   │   ├── ro.product.model → 原始机型名（如 "TECNO CN6_H581"）
    │   │   ├── strip_brand_prefix → 纯机型名（如 "CN6_H581"）
    │   │   └── 支持剥离: TECNO/Tecno/tecno/Infinix/infinix/INFINIX
    │   │
    │   ├── Step 3: 品牌目录定位（大小写不敏感）
    │   │   └── 遍历 brands 列表，在 SMB 路径下查找含 model 子目录的品牌
    │   │
    │   ├── Step 4: 构建目录选择
    │   │   ├── 支持 tos_version 过滤（如 "tOS17"，大小写不敏感）
    │   │   ├── 支持 build_id 精确匹配
    │   │   └── 默认按目录名排序取最新（时间戳格式天然可排序）
    │   │
    │   ├── Step 5: ROM zip 筛选
    │   │   ├── 必须以 model 开头 + 包含 "("
    │   │   ├── 排除: Tcard_ / Cuttlefish_ / target_files / _user_root / _fans / _SU_SPARSE / root.zip
    │   │   └── 回退: 尝试 Tcard_{model} 前缀
    │   │
    │   ├── Step 6: 版本比对
    │   │   ├── 从 ROM 文件名提取版本（第一个"-"到第一个"("之间）
    │   │   ├── 对比 ro.build.display.id
    │   │   ├── 版本一致 → 跳过刷机（skip_flash_if_version_match=true 时）
    │   │   └── --force-flash 强制刷机：跳过版本比对，即使一致也刷
    │   │
    │   ├── Step 7: 执行刷机
    │   │   ├── copy ROM 到 work/rom/{serial}/（每台设备独立，避免并发覆盖）
    │   │   ├── [flash_root=true] copy root 包到 work/rom/{serial}/
    │   │   ├── DeviceUpdate.exe 命令（按平台区分）：
    │   │   │   ├── MTK/展锐: DeviceUpdate -p {rom} -s {serial} [-rp {root}] -stage Open
    │   │   │   └── 高通:     DeviceUpdate -s {serial} [-rp {root}] -icp q -izp {rom}
    │   │   └── 超时统一 2400s（40 分钟）
    │   │
    │   └── Post: 刷机后初始化（skip_oobe_to_launcher）
    │       ├── 重启 ADB server（kill → 2s → start → 3s）
    │       ├── 轮询 sys.boot_completed=1（每 3s 一次，最长 60s）+ 额外 5s 稳定期
    │       ├── 检查 OOBE 状态（settings get secure user_setup_complete）
    │       │   └── 仅当未完成时执行跳过（user_setup_complete=1 + device_provisioned=1 + HOME）
    │       ├── 设置屏幕常亮 + 禁用锁屏
    │       └── 安装 ADB Keyboard（work/ADBKeyboard.apk → install -r → ime enable → ime set）
    │
    ├── Phase 3: 冒烟执行（调用 autoglm_test 框架）
    │   ├── 多设备并行，单设备内多 suite 串行
    │   ├── 动态超时：max(600, 用例数 × 300s)
    │   └── 超时被 kill 后仍尝试读取 report.json（避免丢失已完成结果）
    │
    └── Phase 4: 报告输出
        ├── 终端摘要 + summary.json（批次级汇总）
        └── summary.html（汇总报告，链接到各设备 report.html）
```

## 前置条件

| 项目 | 要求 |
|------|------|
| Python | 3.11+（使用 `py` 命令） |
| pip 依赖 | `py -m pip install -r requirements.txt`（含 pyyaml、openai 等） |
| Open-AutoGLM | `py -m pip install -e ../../07-参考/Open-AutoGLM/` |
| ADB | 已安装且在 PATH 中 |
| ADB Keyboard | 放在 `work/ADBKeyboard.apk`，刷机后自动安装并设置 |
| API Key | `.env` 中配置 `AUTOGLM_API_KEY`（智谱免费版或传音智库 TranAI） |
| DeviceUpdate.exe | 放在 `work/DeviceUpdate.exe` |
| 网络 | 可访问公司 SMB 版本仓库（10.150.98.24 / 10.205.4.40） |
| 手机 | 已开启 USB 调试，通过 USB Hub 连接 |

> 详细环境准备步骤参见 [快速上手.md](../../快速上手.md)（特别是第 4 节 ADB Keyboard 和第 5 节 API Key）

## 配置说明（team_smoke.yaml）

### 完整配置示例

```yaml
team: 系统应用一组

devices:
  - serial: 159397059A001314
    platform: qualcomm
    role: qualcomm_device_1
    case_filter:
      priority: [P0, P1]
  - serial: 16464255C2000020
    platform: mtk
    role: mtk_device_1
    case_filter:
      priority: [P0, P1]

rom_source:
  primary: \\10.150.98.24\sw_ver_sh           # MTK/展锐主站
  qualcomm_primary: \\10.150.98.24\sw_ver_qcomst  # 高通主站
  fallback: \\10.205.4.40\sw_version\CI        # 备站（主站不可达时回退）
  brands:
    - TECNO
    - INFINIX

strategy:
  flash_concurrency: 5                # 刷机并发数
  api_concurrency_limit: 5            # API 并发上限
  fail_fast: false                    # 一台失败是否终止全部
  skip_flash_if_version_match: true   # 版本一致时跳过刷机
  flash_root: false                   # 是否刷 root（日版本 true，周版本 false）

track: TEST                           # 版本轨道
tos_version: tOS17                    # 构建目录过滤关键字（可选）
work_dir: work                        # 工作目录（相对路径）
suite_path: smoke_cases/              # 冒烟用例目录（相对路径）
output_dir: test_results              # 报告输出目录（相对路径）
```

### 字段详解

**顶层字段**：

| 字段 | 必填 | 默认值 | 说明 |
|------|------|--------|------|
| `team` | ✅ | — | 小组名称 |
| `devices` | ✅ | — | 设备列表（serial/platform/role/case_filter） |
| `rom_source` | ✅ | — | ROM 来源配置 |
| `strategy` | ❌ | 见下表 | 执行策略 |
| `track` | ❌ | `TEST` | 版本轨道 |
| `tos_version` | ❌ | 无（不过滤） | 构建目录过滤关键字，如 `tOS17` |
| `work_dir` | ❌ | `work` | 工作目录（相对于 scripts/team_smoke/） |
| `suite_path` | ❌ | `smoke_cases/` | 冒烟用例目录 |
| `output_dir` | ❌ | `test_results` | 报告输出目录 |

**devices 字段**：

| 子字段 | 必填 | 说明 |
|--------|------|------|
| `serial` | ✅ | ADB 序列号 |
| `platform` | ✅ | 芯片平台：`mtk` / `qualcomm` / `spreadtrum` |
| `role` | ✅ | 设备角色标识（如 `mtk_device_1`） |
| `case_filter` | ❌ | 用例过滤条件 `{priority: [P0, P1], tags: [...]}` |

**rom_source 字段**：

| 子字段 | 必填 | 说明 |
|--------|------|------|
| `primary` | ✅ | MTK/展锐主站 UNC 路径 |
| `qualcomm_primary` | ❌ | 高通平台主站 UNC 路径（高通设备优先使用） |
| `fallback` | ✅ | 备站 UNC 路径（主站不可达时回退） |
| `brands` | ✅ | 支持的品牌列表 `[TECNO, INFINIX]` |

**strategy 字段**：

| 子字段 | 默认值 | 说明 |
|--------|--------|------|
| `flash_concurrency` | `5` | 刷机并发数 |
| `api_concurrency_limit` | `5` | API 并发上限 |
| `fail_fast` | `false` | 一台失败是否终止全部 |
| `skip_flash_if_version_match` | `true` | 版本一致时跳过刷机 |
| `flash_root` | `false` | 是否刷 root 版本 |

### flash_root 说明

| 场景 | flash_root | 行为 |
|------|-----------|------|
| 日版本 | `true` | 查找 root 包 → copy 到本地 → DeviceUpdate 带 `-rp` 参数 |
| 周版本 | `false` | 不查找 root 包 → DeviceUpdate 不带 `-rp` 参数 |

> Open 目录下两种版本都有 root 包文件存在，区别仅在于是否使用（是否传 `-rp` 参数给 DeviceUpdate）。

**root 包命名规则**：

| 平台 | 命名模式 | 示例 |
|------|---------|------|
| MTK/展锐 | `{model}...root.zip`（不含 sparse） | `CN6_H581-V1.0-tOS16.1.0.026SP01-root.zip` |
| 高通 | `{model}..._SU_SPARSE...zip` 或 `..._SPARSE_root.zip` | `X6878-V1.0-tOS17_SU_SPARSE.zip` |

### 自动生成配置（--init）

```bash
# 插上手机后一键生成配置（自动检测设备序列号、机型、平台）
py scripts\team_smoke\team_smoke.py --init
```

`--init` 会自动完成：
1. 扫描所有 ADB 在线设备
2. 查询每台设备的机型（`ro.product.model`）和芯片平台（`ro.board.platform`）
3. 自动判断 MTK / 高通 / 展讯 平台
4. 生成或更新 `team_smoke.yaml` 的 `devices` 段（保留其他配置不动）

平台检测规则：
- MTK：`ro.board.platform` 包含 "mt"
- 高通：包含 "msm"、"sm"、"qcom"、"lahaina"、"taro"、"kalama"
- 展讯：包含 "sp"、"ums"、"ud"
- 无法识别：标记为 "unknown"，需手动修改

## ROM 路径说明

### 网络盘地址

| 平台 | 主站地址 |
|------|---------|
| MTK/展锐 | `\\10.150.98.24\sw_ver_sh` |
| 高通 | `\\10.150.98.24\sw_ver_qcomst` |
| 备站 | `\\10.205.4.40\sw_version\CI` |

### TEST 轨道路径结构

```
{smb_base}\{brand}\{model}\TEST\{build_dir}\Open\
```

示例：
```
\\10.150.98.24\sw_ver_sh\TECNO\LK7k\TEST\tOS17.0.0.006[2026.05.21.05.35.09_38279_user]\Open\
```

- `build_dir` 直接在 TEST 目录下
- 按 `tos_version` 过滤 + 目录名排序取最新

### DEV 轨道路径结构

```
{smb_base}\{brand}\{model}\DEV\{project}\{branch}\{stage}\{build_dir}\Open\
```

示例：
```
\\10.150.98.24\sw_ver_qcomst\INFINIX\X6878\DEV\X6878_Q352[Android_17]\tOS_qcom_A17_trunk\fooding\2026.05.26.11.56.12_39354_user_EFUSE\Open\
```

层级说明：
| 层级 | 示例 | 说明 |
|------|------|------|
| `{project}` | `X6878_Q352[Android_17]` | 项目目录（含 Android 版本） |
| `{branch}` | `tOS_qcom_A17_trunk` | 分支（trunk 主干 / release 发布） |
| `{stage}` | `fooding` / `staging` | 晋级状态 |
| `{build_dir}` | `2026.05.26.11.56.12_39354_user_EFUSE` | 构建目录（时间戳） |
| `Open` | — | 渠道（刷机命令 -stage Open） |

DEV 轨道扫描逻辑：
- 遍历所有 `project/branch/stage/` 下的构建目录
- 跨 fooding/staging 取时间戳最新的 build_dir
- 支持 `tos_version` 过滤（匹配路径中任何部分）

### 路径定位流程

```
SMB 基础路径（按平台选择 primary 或 qualcomm_primary）
  └── {brand}/          ← locate_brand() 大小写不敏感匹配
      └── {model}/      ← strip_brand_prefix() 剥离后的纯机型名
          └── {track}/  ← TEST 或 DEV
              ├── [TEST] {build_dir}/Open/          ← select_build_dir()
              └── [DEV]  {project}/{branch}/{stage}/{build_dir}/Open/  ← select_dev_build_dir()
```

## 操作说明

### 1. 首次使用

```bash
# 进入项目目录
cd 方舟1.0-研发自测冒烟\04-工具\autoglm-test-automation

# 安装依赖
py -m pip install -r requirements.txt

# 安装 Open-AutoGLM（AI Agent 引擎）
py -m pip install -e ../../07-参考/Open-AutoGLM/

# 确认 ADB 连接正常
adb devices

# 配置 API Key
copy .env.example .env
# 编辑 .env，填入智谱 API Key：AUTOGLM_API_KEY=你的Key
# 申请地址：https://open.bigmodel.cn/（目前免费）

# 创建 work 目录并放入必要文件
mkdir scripts\team_smoke\work
copy <你的DeviceUpdate.exe路径> scripts\team_smoke\work\DeviceUpdate.exe
copy <你的ADBKeyboard.apk路径> scripts\team_smoke\work\ADBKeyboard.apk

# 放入冒烟用例
mkdir scripts\team_smoke\smoke_cases
copy <用例文件> scripts\team_smoke\smoke_cases\

# 自动检测设备并生成配置文件
py scripts\team_smoke\team_smoke.py --init

# 确认网络盘可访问
net use \\10.150.98.24\sw_ver_sh
```

> **关键步骤不要遗漏**：
> - **ADBKeyboard.apk**：放在 `work/` 下，刷机后脚本会自动安装并设置为当前输入法
> - **API Key**：不配的话 autoglm_test 无法调用大模型，所有用例执行都会报错
> - 详细说明参见 [快速上手.md](../../快速上手.md) 第 4、5 节

### 2. 日常执行

```bash
# 默认执行：TEST 轨道，使用 team_smoke.yaml 配置
py scripts\team_smoke\team_smoke.py
```

### 3. 常用参数

```bash
# 初始化/更新设备配置（自动检测 ADB 设备）
py scripts\team_smoke\team_smoke.py --init

# 指定轨道
py scripts\team_smoke\team_smoke.py --track TEST
py scripts\team_smoke\team_smoke.py --track DEV

# 指定 build_id（复跑某个版本）
py scripts\team_smoke\team_smoke.py --build-id 2026.05.19.07.58.21_37952

# 强制刷机（跳过版本比对，即使版本一致也刷）
py scripts\team_smoke\team_smoke.py --track DEV --force-flash

# 排除故障机
py scripts\team_smoke\team_smoke.py --exclude-serial QC001,SPRD001

# 只跑 P0 用例
py scripts\team_smoke\team_smoke.py --priority P0

# 使用自定义配置文件
py scripts\team_smoke\team_smoke.py --config D:\my_config.yaml

# 组合使用
py scripts\team_smoke\team_smoke.py --track TEST --priority P0 --exclude-serial SPRD001
```

> **设备自动发现**：执行时如果检测到 ADB 在线但不在 `team_smoke.yaml` 中的设备（如研发临时换了机器），脚本会自动检测其平台并临时加入本次冒烟，无需手动改配置。若想固化到配置，重新跑 `--init` 即可。

### 4. 设置每日定时执行（Windows 任务计划程序）

```bash
schtasks /create /tn "TeamSmoke" /tr "py D:\...\scripts\team_smoke\team_smoke.py" /sc daily /st 09:00
```

### 5. 查看执行结果

```bash
# 报告输出在 test_results/<run_id>/ 下（run_id 为时间戳，如 20260529_100920）
dir scripts\team_smoke\test_results\
```

每个批次目录包含：

| 文件 | 说明 |
|------|------|
| `summary.html` | 汇总报告（浏览器打开），含通过率/刷机结果/测试结果，可点击链接跳转各设备详细报告 |
| `summary.json` | 批次级汇总数据（JSON） |
| `smoke.log` | 完整执行日志 |
| `{serial}/{suite}/report.html` | 单设备单 suite 的详细报告（autoglm_test 生成，含每步截图/录屏） |
| `{serial}/{suite}/report.json` | 单设备结果数据 |

> 推荐直接打开 `summary.html` 查看整体情况，再点击设备链接下钻到具体用例的执行截图。

### 6. 运行单元测试

```bash
cd 方舟1.0-研发自测冒烟\04-工具\autoglm-test-automation

# 运行全部 team_smoke 测试
py -m pytest scripts\team_smoke\ -v

# 只运行某个测试文件
py -m pytest scripts\team_smoke\test_team_flash.py -v
py -m pytest scripts\team_smoke\test_team_smoke.py -v
```

## 执行时序（典型场景）

```
T+0s     启动 → 加载 team_smoke.yaml → 设备健康检查
T+5s     5 台手机并行刷机开始（flash_all）
           ├── Step 0: ADB 连接健壮性检查
           │   ├── adb_ensure_server（3 次重试）
           │   ├── verify_device_online（含 reboot 恢复）
           │   └── check_oem_unlock（信息性）
           ├── Step 1: net use 挂载网络盘（高通用 qualcomm_primary）
           ├── Step 2: adb getprop ro.product.model → 剥离品牌前缀
           ├── Step 3: 品牌目录定位（大小写不敏感）
           ├── Step 4: 构建目录选择（tos_version 过滤 + 时间戳排序）
           ├── Step 5: ROM zip 筛选（排除特殊包）
           ├── Step 6: 版本比对（一致则跳过）
           ├── Step 7: 执行刷机
           │   ├── copy ROM → work/rom/{serial}/
           │   ├── [flash_root=true] copy root 包 → work/rom/{serial}/
           │   ├── DeviceUpdate.exe（超时 2400s = 40min）
           │   │   MTK/展锐: -p {rom} -s {serial} [-rp {root}] -stage Open
           │   │   高通:     -s {serial} [-rp {root}] -icp q -izp {rom}
           │   └── wait_for_device（120s）
           └── Post: 刷机后初始化
               ├── 重启 ADB server
               ├── 跳过 OOBE（settings put）
               ├── reboot → 等待 Launcher（120s + 20s 稳定期）
               └── 安装 ADB Keyboard（install → enable → set）
T+25min  刷机完成 → 冒烟执行开始
           └── 逐台调用 autoglm_test（约 30min）
T+55min  执行完成 → 输出报告摘要
```

## 报告示例

```
============================================================
  冒烟执行报告
============================================================
  轨道: TEST
  时间: 2026-05-20 09:00:15 ~ 09:48:32
  总耗时: 2897s (48.3min)

  [刷机结果]
    ✅ 159397059A001314: 刷机成功 (V1.0-tOS17.0.0.001SP01)
    ⏭️ 16464255C2000020: 版本一致，跳过刷机 (V1.0-tOS17.0.0.001SP01)
    ✅ QC001: 刷机成功 (V1.0-tOS17.0.0.001SP01)
    ✅ SPRD001: 刷机成功 (V1.0-tOS17.0.0.001SP01)
    ❌ ABCDEF003: DeviceUpdate 返回 rc=1
  刷机: 4/5 成功/跳过

  [测试结果]
    ✅ 159397059A001314: passed=28, failed=2, error=0
    ✅ 16464255C2000020: passed=30, failed=0, error=0
    ✅ QC001: passed=25, failed=5, error=0
    ❌ SPRD001: passed=20, failed=8, error=2
  通过率: 85.8% (103/120)
============================================================
```

## 故障排查

| 问题 | 排查方法 |
|------|---------|
| "ADB server 启动失败" | 手动执行 `adb kill-server && adb start-server`，确认 ADB 版本兼容 |
| "设备离线，无法恢复" | 检查 USB 线连接，确认设备 USB 调试开启，尝试换 USB 口 |
| "SMB 挂载失败" | 运行 `net use \\10.150.98.24\sw_ver_sh` 手动测试；检查网络连通性和权限 |
| "未找到机型对应的品牌目录" | 确认 SMB 路径下有对应品牌/机型目录，检查 brands 配置 |
| "未找到包含 tos_version 的目录" | 检查 tos_version 配置是否与实际目录名匹配（如 "tOS17"） |
| "未找到匹配的 ROM zip" | 检查 Open 目录下是否有当日构建，确认文件名格式正确 |
| "DeviceUpdate 返回 rc≠0" | 检查 work/DeviceUpdate.exe 是否存在，ROM zip 是否完整下载 |
| "DeviceUpdate 超时 (2400s)" | 检查 USB 连接稳定性，ROM 文件是否损坏 |
| "OOBE 跳过失败" | 手动执行 `adb -s {serial} shell settings put secure user_setup_complete 1` 和 `adb -s {serial} shell settings put global device_provisioned 1` 后 reboot |
| "刷机后卡在开机向导/系统未启动完成" | 脚本会轮询 `sys.boot_completed` 最长 60s；若仍超时，检查设备是否真正完成开机（高通平台开机较慢） |
| "ADB Keyboard 安装失败" | 确认 `work/ADBKeyboard.apk` 存在，手动 `adb -s {serial} install -r work/ADBKeyboard.apk` |
| "autoglm_test 超时" | 检查 `.env` 中 API Key 是否有效，网络是否通畅；单设备超时为 max(600, 用例数×300)s |
| "多台并行比单台慢" | 正常现象，AI 冒烟每步需调大模型（10-60s/步）；超时被 kill 后仍会读取已生成的 report.json |
| "平台覆盖不完整" | 确认 MTK/高通/展讯 三平台各至少一台在线（仅 warning，不阻断执行） |

## 设计文档

- 概要设计：[AI冒烟测试.md](../../../../02-概要设计/AI冒烟测试.md)（2.2 节）
- 技术设计：[design.md](../../../../.kiro/specs/team-smoke-mvp/design.md)
- 任务清单：[tasks.md](../../../../.kiro/specs/team-smoke-mvp/tasks.md)

## 相关工具：方式三真机录制（record_case.py）

`scripts/team_smoke/record_case.py` 是 team_smoke 工程下的另一个工具，用于复杂用例（页面多状态切换 / 需滚动 / 跨品牌平台菜单不一致）的真机录制反推：研发在真机上手动走一遍操作 → 工具采集触摸事件 + 环境指纹 + 平台分支结构 → 生成对齐 Schema 的 `cases.yaml`。详见：

- 设计文档：[`08-详细设计/01-用例生成/用例生成-详细设计.md` §3.3](../../../../08-详细设计/01-用例生成/用例生成-详细设计.md)
- spec：[`device-record-case-generation`](../../../../.kiro/specs/device-record-case-generation/)

### 当前已知限制

在 **Windows + 中文 locale + 国行 HIOS/XOS 真机**上端到端实测时发现：`EventCapture` 的 `adb shell getevent -lt` 长链接与 `UIResolver.refresh` 的 `adb shell uiautomator dump` 在同一台设备并发会撞 adb daemon transport，导致控件标签反推全部退化到坐标级 step（`label_source=none`）。

- **不影响**：事件序列采集、坐标记录、环境指纹、平台分支生成、YAML schema 校验、runner 分支选取执行
- **影响**：步骤 action 文案的语义化程度——研发评审时需按 `pending_review` 标记人工补菜单标签
- **替代路线（✅ 已落地）**：用 `adb exec-out screencap -p`（不撞 getevent，5/5 实测）+ 多模态 AI 双图反推菜单标签——已实现为 `--collector screencap` + `record_to_yaml.py`，生产推荐此路径。

详见：[`用例生成-详细设计.md` §3.3.7「当前已知限制（实测）」](../../../../08-详细设计/01-用例生成/用例生成-详细设计.md)

### 推荐路径：真机录制 + AI 视觉反推（screencap）

`uiautomator dump` 撞 transport 的问题已通过「抬手截图 + 多模态 AI 双图反推」解决，并落地为正式工具（spec `device-record-vision-ai-cases`，31 任务全完成、既有测试 0 回归、7 条 Property 全绿）：

- 录制：`py scripts\team_smoke\record_case.py --device <序列号> --module <module> --collector screencap`（只录制，不调 AI）
- 反推：`py scripts\team_smoke\record_to_yaml.py <run-dir> --module <module> --name "..." --priority P0`（双图喂 `glm-4.6v-flash` → 合规 cases.yaml）

完整能力说明 + 本地操作步骤 + 回放执行机制（坐标优先回放 / 幂等 / 选分支 / 断言重试）见：

- 研发实施指南：[`录制反推用例生成-指南.md`](./录制反推用例生成-指南.md)
