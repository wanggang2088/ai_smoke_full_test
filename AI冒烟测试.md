# AI大模型冒烟测试 — 理论可行性分析+ Case生成 + 用例执行 演示文档

## 1. 项目背景

### 1.1 问题与痛点

当前tOS研发流程中，冒烟测试面临三大核心问题：

| 痛点 | 现状 | 影响 |
|------|------|------|
| 用例编写成本高 | 传统UI自动化依赖XPath/ID定位，每条用例30~60分钟 | 1000+条用例需数月，覆盖速度跟不上版本迭代 |
| 维护成本高 | UI变更后需大量修改定位策略，不同TOS版本需分别适配 | 用例稳定性差，误报率高，维护人力持续投入 |
| 版本构建后无自动验证 | 依赖人工手动测试，版本放行靠人工判断 | 不开机/基础功能失效等低级问题频繁流出，周转测一次成功率约55% |

### 1.2 解决思路：AI大模型驱动

我们的核心思路是将传统UI自动化的 **"定位元素→操作→断言"** 范式，替换为 **"自然语言描述操作→大模型理解屏幕→自然语言断言"** 的范式：

- **用例编写**：用自然语言描述"做什么"和"期望看到什么"，不需要写代码
- **用例执行**：AI Agent理解自然语言指令后，在真机上自主完成操作（点击、滑动、输入）
- **结果判断**：AI Agent截图后用视觉理解判断assertion是否满足，不依赖元素定位

### 1.3 技术选型：Open-AutoGLM + 自研测试框架

**底层能力：Open-AutoGLM（开源手机Agent框架）**

[Open-AutoGLM](https://github.com/zai-org/Open-AutoGLM) 是智谱AI开源的手机端智能助理框架（Apache 2.0许可），核心能力：
- 通过ADB控制Android设备，以视觉语言模型进行屏幕感知
- 用户用自然语言描述需求，Agent自动解析意图、理解当前界面、规划并执行操作
- 支持50+款主流中文应用，覆盖社交/电商/出行/视频等场景


**上层封装：autoglm-test-automation（自研冒烟测试框架）**

我们在Open-AutoGLM基础上封装了面向冒烟测试的完整框架，位于 `04-工具/autoglm-test-automation/`：

```
Open-AutoGLM（开源底座）          autoglm-test-automation（自研上层）
┌─────────────────────┐          ┌──────────────────────────────┐
│ PhoneAgent           │          │ TestRunner（执行引擎）         │
│  • 截图+视觉理解     │  ←调用   │  • YAML用例加载+校验          │
│  • 自然语言→操作     │          │  • L1/L2分级筛选             │
│  • ADB设备控制       │          │  • 失败重试（最多3次）        │
│  • 多模型适配        │          │  • 套件/用例级setup/teardown │
│                     │          │ AssertionChecker（断言校验）   │
│ ModelConfig          │          │ ScreenshotManager（截图管理）  │
│  • 支持多种模型服务   │          │  → 每step触发，给AI断言用    │
│  • OpenAI兼容API     │          │ ScreenRecordManager（录屏管理）│
│                     │          │  → 每case触发，给人回放用     │
│                     │          │ TestReporter（HTML/JSON报告） │
│                     │          │ TestCaseLoader（YAML加载器）  │
└─────────────────────┘          └──────────────────────────────┘
```

### 1.4 模型灵活性：支持多种视觉语言模型

框架采用OpenAI兼容API接口，**不绑定特定模型**，可灵活切换：

| 模型服务 | base_url | model | 部署位置 | 硬件要求 |
|---------|----------|-------|---------|---------|
| 智谱BigModel（云端API） | `https://open.bigmodel.cn/api/paas/v4` | `autoglm-phone` | 云端（智谱托管） | 无，目前免费（推荐） |
| 传音智库TranAI（内部API） | `https://hk-intra-paas.transsion.com/tranai-proxy/v1` | 按需选择（见智库模型列表） | 内部云端（传音托管） | 无，需申请AI数字员工获取API Key |
| ModelScope魔搭社区 | `https://api-inference.modelscope.cn/v1` | `ZhipuAI/AutoGLM-Phone-9B` | 云端（阿里云托管） | 无，按API调用计费 |
| 私有化部署（vLLM） | `http://<服务器IP>:8000/v1` | `autoglm-phone-9b` | GPU服务器 | NVIDIA GPU ≥24GB显存（如A10/A100/4090） |
| 私有化部署（SGLang） | `http://<服务器IP>:8000/v1` | `autoglm-phone-9b` | GPU服务器 | NVIDIA GPU ≥24GB显存（如A10/A100/4090） |
| 其他OpenAI兼容服务 | 自定义 | 自定义 | 自定义 | 取决于模型规模 |
| 阿里云GPU服务器部署 | `http://<阿里云IP>:8000/v1` | `autoglm-phone-9b` | 阿里云GPU实例（A10/A100） | 租用A10(24GB)约¥3,500-5,000/月 |

**模型服务选择指南**：

按 **阶段适配** + **3年TCO** 双视角给出推荐，详细测算见后文"Token用量费用估算"和"私有化部署说明"。

| 优先级 | 方案 | 计费方式 | 年费用 | 3年TCO | 数据安全 | 弹性 | 采购周期 | 适用阶段 |
|-------|------|---------|--------|--------|---------|------|---------|---------|
| ★★★ | **自建私有化部署**（vLLM/SGLang） | 一次性采购（计入固定资产） | 含电费均摊¥11.6万 | **¥34.7万**（4台双4090，8卡） | ✅ 内网 | ⚠️ 扩容需采购 | 3~4周 | **长期稳定生产首选**（公司资产） |
| ★★☆ | **传音智库TranAI**（内部API） | 按Token据实结算 | ¥10.3万（GLM-4-FlashX级别，¥0.15/百万） | ¥30.8万 | ✅ 内网 | ✅ 无并发瓶颈 | 1~2天（审批） | **自建GPU采购期的过渡方案** |
| ★★☆ | 智谱BigModel免费版 | 免费 | ¥0 | ¥0 | ⚠️ 数据出内网 | ❌ **单Key仅5路并发（实测），最多支持~30台手机** | 即开即用 | 演示 & POC（≤30台手机） |
| ★☆☆ | 阿里云GPU服务器部署 | 按月租用 | ¥28万（6台A10包月） | ¥84万 | ⚠️ 数据出内网 | ✅ 按量弹性 | 1~2周 | 仅小规模过渡（<50台手机）或自建采购空窗期 |
| — | 智谱BigModel付费版 | 按Token | 约¥10.3万（同档位） | 约¥30.8万 | ⚠️ 数据出内网 | ✅ 无并发瓶颈 | 即开即用 | 合规可放开时的TranAI备选 |

**选型逻辑**：

- **演示/POC（<10台手机）**：智谱免费版，零成本跑通
- **采购过渡期（0~1个月）**：TranAI 超轻量档（¥0.86万/月），1~2天即可上线，桥接到自建GPU到位
- **长期稳定生产（全程推荐）**：**自建GPU（4台双4090，8卡）**，一次性¥18~24万计入公司固定资产，3年TCO ¥34.7万，比TranAI 3年 ¥30.8万 贵 ¥4万，但资产化 + 可折旧 + 内部可复用 + 不产生持续运营支出
- **阿里云方案仅作空窗期过渡**，不作为主方案（年费已超过自建一次性投入）

> **传音智库TranAI接入说明**（内部API，推荐正式生产使用）：
> - 接口兼容OpenAI格式，框架无需改动，只需修改 `.env` 中的 `base_url` 和 `api_key`
> - `base_url`: `https://hk-intra-paas.transsion.com/tranai-proxy/v1`
> - API Key申请：通过内部「AI数字员工」流程申请，审批通过后由Tina助手下发
> - 需额外设置请求头：`x-user-no`（工号）、`x-user-name`（姓名）、`x-user-dept-name`（部门），用于费用挂靠
> - 费用按Token用量据实结算，挂靠申请时指定的部门
> - 支持多种模型（含视觉模型），具体模型列表和价格见智库文档
> - 仅限内网访问，60台PC无并发瓶颈
> - 接入问题可咨询 @陈岩山

> **智谱BigModel云端API并发说明**（外部免费，适合初期验证）：
> - **默认并发额度**：`autoglm-phone` 通用视觉模型默认 **5 路并发**（官方模型列表）
> - **并发可定制提额**：在 [用户中心 → 权益管理](https://bigmodel.cn/usercenter/equity-mgmt/user-rights) 可按套餐购买或提交工单申请提额，具体档位以官方为准
> - **容量公式**：单Key最大手机数 = 并发上限 × 请求间隔 ÷ 平均延迟 = N × 12s ÷ 1.15s ≈ **10.4 × N 台**
>   - 默认 5 并发 → 单Key支持 ~52 台（理论上限）/ **~30 台（安全值）**
>   - 提额至 50 并发 → 单Key支持 ~520 台 / **~300 台（安全值）**，覆盖方舟1.0 400台场景
>
> **三组实测验证（60台手机 × 3分钟稳态压测，glm-4v-flash 同档模型，默认5并发）**：
>
> | 场景 | 间隔 | 目标QPS | 在途并发 | 实测QPS | 成功率 | 限流数 | P50延迟 | P99延迟 | 结论 |
> |------|------|---------|---------|---------|--------|--------|--------|--------|------|
> | ✅ 正常 | 12s | 5.0 | ~5.7 | 5.0 | **100%** | 0 | 1.15s | 3.60s | 刚达并发上限，0限流 |
> | ⚠️ 轻度超限 | 6s | 10.0 | ~13 | 9.9 | 97.89% | 38（2.11%） | 1.32s | 4.54s | 超2.6x，轻度限流 |
> | ❌ 严重超限 | 3s | 20.0 | ~20 | 15.7 | **75.78%** | **698（24.22%）** | **3.54s** | 6.52s | 超4x，P50延迟翻3倍 |
>
> **关键观察**（文档可引用的硬数据）：
> - 限流呈**阶梯式**触发：并发≤5时0限流，超2.6x时2%限流，超4x时24%限流
> - 限流后服务端**排队而非直接拒绝**（P50延迟从1.15s暴涨到3.54s，token bucket算法）
> - 限流是**全局分配**，每台手机被限概率均等（成功率63%~87%均匀分布）
>
> **400台手机的推论**（决定性结论）：
>
> | 方案 | 所需Key数量 | 可行性 | 说明 |
> |------|------------|--------|------|
> | 智谱免费版 `autoglm-phone`（5并发） | 需 **13~16 个** Key | ❌ 不可行 | 免费账号不允许多开凑数 |
> | 智谱付费版提额（申请50并发） | 1 个Key | ⚠️ 需商务谈判 | 需付费且提额审批 |
> | **传音智库TranAI** | 1 个Key | ✅ 推荐 | 内网，无并发瓶颈 |
> | **自建GPU（4台双4090）** | 无Key概念 | ✅ 推荐长期 | 8卡峰值96 QPS覆盖 + 真N+1冗余 |
>
> **压测复现命令**（均不需要手机，纯API调用）：
>
> ```bash
> # === 轻量验证：10路并发瞬时压测 ===
> py scripts/test_api_concurrency.py --concurrency 10
>
> # === 稳态模拟：60台手机正常场景（0限流）===
> py scripts/simulate_400_phones.py --phones 60 --duration 300 --interval 12
>
> # === 限流验证：60台手机超限场景（2%限流）===
> py scripts/simulate_400_phones.py --phones 60 --duration 180 --interval 6
>
> # === 严重限流：60台手机极限压测（24%限流）===
> py scripts/simulate_400_phones.py --phones 60 --duration 180 --interval 3
>
> # === 切换到传音智库TranAI测试 ===
> py scripts/simulate_400_phones.py --preset tranai
>
> # === 切换到本地自建vLLM/SGLang ===
> py scripts/simulate_400_phones.py --preset local-vllm
>
> # === 导出明细CSV到Excel分析 ===
> py scripts/simulate_400_phones.py --preset tranai --out-csv results/tranai_400.csv
> ```
>
> 稳态模拟输出：实时QPS/成功率/P50/P95/P99延迟/限流比例/按手机Top5最差成功率/Token速率外推月用量
> - 60台PC（420路并发）场景下，智谱免费账号不够用，需要传音智库或私有化部署

> **私有化部署说明**（GPU服务器，完全自主可控）：
> - 部署在GPU服务器上运行模型推理服务，测试执行PC只需普通配置，通过网络调用API
> - 不受云端并发限制和账号数量约束
> - 需要NVIDIA GPU ≥24GB显存（如A10/A100/4090）
>
> **400台手机规模下的GPU服务器数量测算**：
>
> | 测算维度 | 数值 | 说明 |
> |---------|------|------|
> | 平均QPS | 33 | 400台手机每12s请求1次模型（与阿里云评估一致） |
> | 峰值QPS | 60 | 门禁+冒烟并发高峰，按峰值规划避免排队 |
> | 单卡吞吐（24GB） | 10~12 QPS | AutoGLM-Phone-9B视觉推理2~5s/次，保守取10 QPS |
> | 峰值需卡数 | 60 ÷ 10 = **6 张** | 按峰值QPS + 保守单卡吞吐测算 |
> | 冗余备份（真N+1） | +2 张 | 1台双4090故障=一次性损失2卡，必须留2卡冗余 |
> | **GPU卡总数** | **8 张（≥24GB显存）** | 最小规划量，支持600~800台手机扩容无需加购 |
>
> **三档硬件方案对比**：
>
> | 方案 | 单机配置 | 单台价格 | 台数 | 一次性投入 | 适用场景 |
> |------|---------|---------|------|-----------|---------|
> | **经济款**（推荐） | 2× RTX 4090 24GB + 64GB RAM + 2TB NVMe | ¥4.5~6万 | **4台（共8卡）** | **¥18~24万** | 方舟1.0当前400台手机规模，支持扩至800台 |
> | 企业款 | 1× A10 24GB（企业级） + 128GB RAM | ¥6~8万 | 8台（共8卡） | ¥48~64万 | 数据中心卡，保修更全，7×24稳定性更高 |
> | 高性能款 | 2× A100 40GB + 256GB RAM | ¥30~40万 | 2台（共4卡） | ¥60~80万 | 单卡吞吐30+ QPS，适合后续扩至800+台手机 |
>
> **附加成本**（三档通用）：
>
> | 项目 | 金额 | 说明 |
> |------|------|------|
> | 机柜 + UPS + 10Gbps内网交换机 | ¥3~5万 | 一次性 |
> | 部署调优人力 | 1人 × 2周 | 模型部署 + vLLM/SGLang调优 + 负载均衡 |
> | 三年电费（工业电价¥0.8/度） | 经济款¥10.7万 / 企业款¥24万 | 单机功耗1~1.5kW，按24h满载估算 |
>
> **3年总拥有成本（TCO）对比**：
>
> | 方案 | 一次性投入 | 3年电费/运维 | **3年总成本** | 对比阿里云 |
> |------|-----------|-------------|--------------|-----------|
> | 经济款（4台双4090） | ¥24万 | ¥10.7万 | **¥34.7万** | 节省¥49.3万（59%） |
> | 企业款（8台A10） | ¥64万 | ¥24万 | **¥88万** | 贵¥4万（持平） |
> | 阿里云包月（6台A10，参考） | 0 | ¥28万/年 × 3 | ¥84万 | — |
>


> **Token用量费用估算**（云端API方案，按实际调用计费）：
>
> **① 实测基准数据**（60台手机 × 三组压测，glm-4v-flash，2026.05实测）：
>
> | 场景 | 间隔 | 目标QPS | 在途并发 | 实测QPS | 成功率 | 限流数 | 单次Token | Token速率 |
> |------|------|---------|---------|---------|--------|--------|---------|----------|
> | ✅ 正常（并发内） | 12s | 5.0 | ~5.7 | 5.0 | 100% | 0 | 94 | 28,087/min |
> | ⚠️ 轻度超限 | 6s | 10.0 | ~13 | 9.9 | 97.89% | 38 | 94 | 54,647/min |
> | ❌ 严重超限 | 3s | 20.0 | ~20 | 15.7 | 75.78% | 698 | 94 | 67,016/min |
>
> **关键结论**：
> - 智谱 `autoglm-phone` 单Key硬上限 **5 路并发**，超限必触发 429 限流
> - 容量公式：单Key最大手机数 = 5 × 间隔(s) ÷ 平均延迟(1.15s)，400台手机需要 **13~16 个Key或改用TranAI/自建GPU**
> - 占位图单次仅94 tokens，真实 720p 截图约 3,000~4,000 tokens（以下费用估算基于真实生产场景）
>
> **② 单次模型调用的Token消耗**（占位图 vs 真实截图对比）：
>
> | 场景 | Prompt tokens | Completion tokens | 单次合计 | 说明 |
> |------|-------------|------------------|---------|------|
> | 占位图实测（1×1白色PNG） | 65 | 29 | **94** | 压测脚本用，视觉tokens极少 |
> | **真实生产**（720p手机截图） | 2,500~3,500 | 200~500 | **3,000~4,000** | 含系统Prompt+历史+截图+思考链 |
>
> > ⚠️ 以下费用估算均按**真实生产场景（4,000 tokens/次）**计算，占位图实测数据仅作为并发/延迟的可信锚点。
>
> **③ 400台手机请求量外推**（每天10h × 21工作日/月）：
>
> **理论上限**（基础设施不限流时，如TranAI/自建GPU）：
>
> | 维度 | 计算 | 数值 |
> |------|------|------|
> | 单台每小时请求数 | 3600 ÷ 12s | 300 次/h |
> | 400台理论QPS | 400 ÷ 12 | **33.3 QPS** |
> | 400台每小时 | 400 × 300 | 120,000 次/h |
> | **每天（10h）** | 120,000 × 10 | **120万次/天** |
> | **每月（21天）** | 120万 × 21 | **2,520万次/月** |
>
> **实测对比**（基于第3节压测数据外推，按不同供应方案落位）：
>
> | 方案 | 并发上限 | 实际可达QPS | 实际每天 | 实际每月 | 对比理论 | 结论 |
> |------|---------|------------|---------|---------|---------|------|
> | 智谱免费版单Key | 5 | **5.0**（组A实测） | 18万次 | 378万次 | 15%（限流死） | ❌ 不可行 |
> | 智谱免费版 13~16 Key池 | 65~80 | ~33.3 | 120万次 | 2,520万次 | 100% | ⚠️ 账号凑不齐 |
> | 智谱付费版（申请50并发） | 50 | 33.3（满足） | 120万次 | 2,520万次 | 100% | ⚠️ 需商务审批 |
> | **传音智库TranAI** | 无显式限制 | 33.3（预期满足） | 120万次 | 2,520万次 | 100% | ✅ 推荐 |
> | **自建GPU（4台双4090，8卡）** | 96 QPS | 33.3（有大量余量） | 120万次 | 2,520万次 | 100% | ✅ 推荐 |
>
> > **关键数据解读**：
> > - 400台目标QPS=33.3，是智谱免费版单Key（5 QPS）的 **6.7倍**
> > - 按组C实测（并发超 4x 时 24.22% 限流），超 6.7x 预计限流率 **>40%**
> > - 智谱免费版单Key每月只能跑到 **378万次**（不到目标的 15%），且其中相当比例因限流排队导致延迟翻倍
> > - **结论**：400台生产必须选TranAI或自建GPU，免费版仅适合演示（≤30台）
>
> **400台实际Token用量外推**（基础设施不限流时的用量）：
>
> | 维度 | 计算 | 数值 |
> |------|------|------|
> | 月度API调用次数 | 2,520万次 | **2,520万次/月** |
> | 占位图场景（94 tokens/次，验证下限） | 2,520万 × 94 | 23.7 亿 tokens/月 |
> | **真实生产场景**（4,000 tokens/次） | 2,520万 × 4,000 | **1,008亿 tokens/月** |
> | 年Token总量 | 1,008亿 × 12 | **1.21万亿 tokens/年** |
>
> **④ 每日/每月Token分布**（按真实生产 4,000 tokens/次，输入:输出=70%:30%）：
>
> | 周期 | Token总量 | 输入（70%） | 输出（30%） |
> |------|----------|-----------|-----------|
> | **每天** | **48亿 tokens/天** | 33.6亿 | 14.4亿 |
> | **每月（21天）** | **1,008亿 tokens/月** | 706亿 | 302亿 |
> | 每年（12月） | **1.21万亿 tokens/年** | 8.47千亿 | 3.63千亿 |
>
> > 注：此为 400 台设备每天 10h × 21 工作日/月 的实际用量测算，作为云端 API 方案的费用基数。下文 ⑤⑥ 节费用均按此口径计算。
>
> **⑤ 三档模型单价下的费用**（按 1,008亿 tokens/月 实际用量，输入:输出=70%:30%）：
>
> | 单价档位 | 输入单价 | 输出单价 | **月费用** | **年费用** | **3年费用** | 对标模型 |
> |---------|---------|---------|-----------|-----------|-----------|---------|
> | 超轻量档 | ¥0.1/百万 | ¥0.05/百万 | **¥0.86万** | **¥10.3万** | **¥30.8万** | GLM-4-FlashX（推荐） |
> | 轻量档 | ¥1/百万 | ¥2/百万 | 约 ¥13万 | 约 ¥158万 | 约 ¥474万 | GLM-4V-Flash 通用视觉 |
> | 标准档 | ¥4/百万 | ¥4/百万 | 约 ¥40万 | 约 ¥484万 | 约 ¥1,452万 | GLM-4V-Plus / Qwen-VL-Plus |
> | 高端档 | ¥50/百万 | ¥50/百万 | 约 ¥504万 | 约 ¥6,050万 | 约 ¥1.8亿 | GLM-4V旗舰 / Qwen-VL-Max |
>
> > ⚠️ 价格梯度差距巨大（超轻量档 vs 高端档差 **500 倍**），**选对模型档位**比选哪家供应商更影响最终成本。

> **⑥ 各云端方案费用落位**（按 1,008亿 tokens/月 实际用量，超轻量档 GLM-4-FlashX 级别）：
>
> | 方案 | 预计单价档位 | **年费用** | **3年费用** | 备注 |
> |------|------------|-----------|------------|------|
> | 智谱BigModel免费版 | 免费 | ¥0 | ¥0 | **单Key仅5并发，最多~30台手机，400台不可行** |
> | **传音智库TranAI**（推荐过渡方案） | 超轻量档（GLM-4-FlashX级别） | **¥10.3万** | **¥30.8万** | 内网访问，部门挂靠结算 |
> | 智谱BigModel付费版 | 超轻量档 | ¥10.3万 | ¥30.8万 | 公网HTTPS，数据出内网需合规审批 |
> | 切换至轻量档（效果不达标时） | 轻量档 | ¥158万 | ¥474万 | 价格跳升 15 倍 |
>
> **关键变量**：
> - TranAI 是否能提供 GLM-4-FlashX 同档位视觉模型，建议找 @陈岩山 确认（锁定超轻量档费率）
> - 如 GLM-4-FlashX 视觉效果不达标需升级到轻量档（GLM-4V-Flash），费用跳升 15 倍
> - **结论**：即使按最便宜的超轻量档，云端 API 3 年 ¥30.8 万 作为**持续运营支出**，不如自建 GPU ¥34.7 万 作为**一次性固定资产**划算（详见 1.4 节四方案综合对比）

> **阿里云GPU服务器部署说明**（过渡方案，可行性评估）：
> - **方案概述**：租用阿里云GPU实例（如 ecs.gn7i-c8g1.2xlarge，NVIDIA A10 24GB显存 + 16核60G内存）部署 AutoGLM-Phone-9B 模型
>
> **400台手机规模下的资源估算**：
>
> | 资源维度 | 需求估算 | 说明 |
> |---------|---------|------|
> | 并发QPS | 平均 33 QPS，峰值 60 QPS | 400台手机每12s请求1次模型（AI思考+操作） |
> | 单台A10 GPU吞吐 | 10 QPS（保守） | AutoGLM-Phone-9B视觉推理约2-5秒/次 |
> | **GPU服务器数量** | **6台 A10 24GB** | 峰值60÷10=6卡，真实负载均衡下单机故障影响可接受 |
> | 单台公网带宽 | 50M/台 | 每台实例服务~67台手机，截图上传约22Mbps，50M足够 |
> | 总带宽 | 6 × 50M = 300M | 分摊到各实例，无单点瓶颈 |
>
> **费用估算（400台手机规模，按阿里云公开定价测算）**：
>
> | 项目 | 单价 | 数量 | 月费用 | 年费用 |
> |------|------|------|--------|--------|
> | A10 GPU实例基础价（16核60G + A10 24GB） | ¥3,203/台/月 | 6台 | ¥19,218 | ¥23.1万 |
> | 50M带宽升级费（23元/Mbps × 30M） | ¥690/台/月 | 6台 | ¥4,140 | ¥5.0万 |
> | **合计** | **¥3,893/台/月** | **6台** | **¥23,358/月** | **约 ¥28万/年** |
>
> > 定价参考：国内地域（华北2/北京）A10 GPU实例 ¥3,203/月 + 50M带宽升级 ¥690/月（23元/Mbps/月 × 30M 差价）
>

> **结论**：**方舟1.0推荐经济款（4台双4090，8卡）**
> - 一次性¥18~24万，3年¥34.7万，比阿里云包月（3年¥84万）便宜 59%
> - 8卡峰值吞吐96 QPS，覆盖60 QPS峰值并留60%余量（未来扩至800台手机无需加购）
> - 4台独立机器部署，**单台宕机损失2卡，剩余6卡仍可支撑72 QPS**（真N+1冗余）
> - 4090推理性能与A10基本持平（FP16/INT8场景），消费级驱动成熟，采购周期1~2周
> - 扩容路径：若后续手机扩至1000+台，再增1台双4090即可（增量¥6万）

> **可行性评估**：
>
> | 维度 | 结论 | 说明 |
> |------|------|------|
> | 技术可行性 | ✅ 可行 | 阿里云A10实例可跑AutoGLM-Phone-9B |
> | 部署周期 | ✅ 1~2周 | 含服务器申请+模型部署+负载均衡配置 |
> | 成本经济性 | ⚠️ 不划算 | 年成本¥28万，3年累计¥84万，比自建GPU一次性投入¥18~24万 + 3年电费¥10.7万 = ¥34.7万贵 2~2.5 倍 |
> | 长期适用性 | ❌ 不推荐 | 3年累计¥84万，远超自建GPU 3年 TCO ¥34.7万，且无资产留存 |
> | 数据安全 | ⚠️ 需评估 | 截图等测试数据传出内网到阿里云，需合规审批 |
> - 公网带宽瓶颈 | ⚠️ 需保障 | 每实例50M带宽足够（400台分摊到6台），实验室到阿里云总出口建议保障300Mbps+ |
>
> **结论**：**400台手机规模下阿里云方案不推荐作为主方案**
> - 年费用 ¥28万，3年累计 ¥84万，远超自建GPU 3年 ¥34.7万（贵约 2.4 倍）
> - 无资产留存，每年需持续申请预算，且数据出内网需合规审批
> - 建议走 **自建GPU服务器（计入公司固定资产）** 或 **传音智库TranAI（内网API过渡方案）**
> - 阿里云方案仅适合小规模过渡（<50台手机），或短期验证（1~2个月）使用
>
> **小规模过渡场景参考**（<50台手机）：
> - 1台A10 GPU（¥4,000/月） + 100Mbps带宽（¥10,000/月） ≈ **¥14,000/月**
> - 适合项目初期验证、方案POC阶段使用

**四方案综合对比与最终结论**：

> **成本口径**：按 400 台手机 × 每天 10h × 21 工作日/月 = **1,008 亿 tokens/月** 实际用量测算（详见第③/④节推导）。TranAI 轻量档按 **GLM-4-FlashX 公开定价**（¥0.1/百万输入 + ¥0.05/百万输出，见智谱官网）推算。

| 方案 | **年费用** | **3年总成本** | 数据安全 | 弹性 | 采购周期 | 推荐度 |
|------|-----------|--------------|---------|------|---------|-------|
| 智谱BigModel免费版 | ¥0 | ¥0 | ⚠️ 数据出内网 | ❌ 单Key仅5并发（实测） | 即开即用 | 仅演示（≤30台手机） |
| **传音智库TranAI**（轻量档，GLM-4-FlashX级别） | **¥10.3万** | **¥30.8万** | ✅ 内网 | ✅ 无并发瓶颈 | 1~2天（审批） | ★★★ 全程首选 |
| **传音智库TranAI**（标准档，GLM-4V-Plus级别，费率待确认） | 约 ¥50~100万（估） | 约 ¥150~300万（估） | ✅ 内网 | ✅ 无并发瓶颈 | 1~2天（审批） | ★☆☆ 精度要求高时选 |
| 阿里云GPU包月（6台A10） | ¥28万 | ¥84万 | ⚠️ 数据出内网 | ✅ 弹性 | 1~2周 | ★☆☆ 仅小规模过渡 |
| **自建GPU**（4台双4090，8卡） | ¥11.6万/年（3年均摊） | **¥34.7万** | ✅ 内网 | ⚠️ 扩容需采购 | 3~4周 | ★★★ **长期首选**（计入公司固定资产） |

> **费用拆解**（TranAI 轻量档按 GLM-4-FlashX 公开定价 ¥0.1/百万输入 + ¥0.05/百万输出 推算）：
> - 输入：706 亿 tokens/月 = 70,600 百万 × ¥0.1 = **¥7,060/月**
> - 输出：302 亿 tokens/月 = 30,200 百万 × ¥0.05 = **¥1,510/月**
> - 月合计 ≈ **¥8,570/月** → 年 **¥10.3万** → 3年 **¥30.8万**
> - **TranAI 标准档**（对标 GLM-4V-Plus）：具体费率需找 @陈岩山 确认，按公开视觉模型价格粗估年 ¥50~100万
> - **自建GPU**：一次性 ¥24万（4台双4090，8卡）+ 3年电费 ¥10.7万 = 3年总计 **¥34.7万**

> **关键结论**：自建GPU vs TranAI 轻量档 3年成本几乎持平（¥34.7万 vs ¥30.8万），但**自建GPU作为公司固定资产**的优势更突出：
> - 💰 **一次性采购可计入固定资产/研发投入**，按 3~5 年折旧抵税，预算申请更容易通过
> - 🏢 **资产留存公司内部**，服务器硬件可复用于其他 AI 项目（代码生成、文档分析、自动化测试等）
> - 🔒 **数据 100% 内网**，不依赖外部 API 审批和额度
> - 📈 **规模翻倍零成本**（当前 8 卡峰值 96 QPS，支持扩至 800 台手机无需加购）
> - 📉 **避免每年持续的运营支出**（TranAI 每年 ¥10 万需重新申请预算）

**最终结论**：

1. **演示/POC阶段（<10台手机）**：智谱BigModel免费版，¥0成本跑通全流程
2. **初期试点 & 过渡期（0~3个月，自建GPU 采购到位前）**：接入**传音智库TranAI 轻量档**（GLM-4-FlashX级别），月 ¥8,570 按实际用量结算，1~2天即可上线，作为自建GPU采购期的过渡方案
3. **长期稳定生产（全程推荐）**：**自建GPU（4台双4090，8卡，一次性 ¥18~24万，3年共 ¥34.7万）**
   - **固定资产属性**：走研发投入/固定资产预算，3~5年折旧抵税，资产留存内部可复用
   - **性能冗余**：8卡峰值 96 QPS（目标 60 QPS 峰值 + 60%余量），真N+1冗余（1台宕机仍可跑 72 QPS）
   - **数据安全**：100% 内网部署，不依赖外部 API
   - **扩容弹性**：当前配置支持扩至 800 台手机无需加购，长期 1000+台时再加 1~2 台（增量 ¥6~12万）
   - vs TranAI 轻量档（3年 ¥30.8万 运营支出）：一次性投入略高，但**资产化** + **避免每年预算申请** + **规模翻倍零增量**
4. **标准档/高精度模型**：仅在 AutoGLM-Phone-9B 开源模型效果不达标时才考虑，费用跳升 5~10 倍
5. **过渡/弹性扩容**：智谱免费版跑演示，阿里云不作为长期方案

**推荐演进路径**：智谱免费账号跑通演示（1周）→ 并行启动：① 申请 TranAI 过渡（1~2天）② 启动自建GPU采购（3~4周）→ 自建GPU 上线后切换为主方案，TranAI 保留作为应急备份

> **口径一致性注**：
> - 第 1.4 节"模型服务选择指南"表和第 ⑤ 节费用估算早期按 "¥0.001/千输入 + ¥0.002/千输出"（约 ¥1/百万输入）假设，推算出 TranAI 年 ¥158 万
> - 本节按 **GLM-4-FlashX 真实公开定价**（¥0.1/百万输入 + ¥0.05/百万输出）推算，年 **¥10.3 万**，比早期估算**便宜约 15 倍**
> - 建议找 @陈岩山 确认 TranAI 是否有 GLM-4-FlashX 同档位的视觉模型可选，锁定 ¥10.3万/年 档位

开源模型下载（私有化部署用）：
- AutoGLM-Phone-9B：[HuggingFace](https://huggingface.co/zai-org/AutoGLM-Phone-9B) / [ModelScope](https://modelscope.cn/models/ZhipuAI/AutoGLM-Phone-9B)
- AutoGLM-Phone-9B-Multilingual（英文场景）：[HuggingFace](https://huggingface.co/zai-org/AutoGLM-Phone-9B-Multilingual)

**切换模型只需修改配置，框架代码无需改动。**

---

## 2. 环境与部署

### 2.1 研发本地运行（演示场景）

研发人员在自己工位即可跑通全流程，不依赖实验室环境：

```
┌──────────────────┐     API调用(HTTPS)    ┌──────────────────┐
│ 个人电脑(工位PC)   │ ──────────────────→  │ 智谱BigModel云端  │
│ • Windows/Mac     │                      │ • 目前免费        │
│ • Python 3.11+    │ ──────────────────→  │ • 注册即用        │
│ • ADB已安装       │                      └──────────────────┘
│ • 普通配置即可     │     API调用(HTTPS)    ┌──────────────────┐
│                   │ ──────────────────→  │ 传音智库TranAI    │
└────────┬─────────┘                      │ • 内部API         │
         │ USB数据线                       │ • 内网访问        │
         ▼                                │ • 按Token计费     │
┌──────────────────┐                      └──────────────────┘
│ 个人手机(Android)  │
│ • 7.0+            │
│ • 开启USB调试      │
│ • 安装ADB Keyboard │
└──────────────────┘
```

> 就是 **个人电脑 + 个人手机 + 云端API（智谱免费 或 传音智库）**，三样东西就够了。

#### 本地演示完整流程：用例生成 → 用例执行

研发本地演示分两步走，全部在工位PC上完成，先用AI生成YAML冒烟用例，再交给AI Agent在真机上执行：

```
┌─────────────────────────────────────────────────────────────────┐
│ Step 1: 本地用例生成（AI辅助）                                   │
│                                                                  │
│  研发输入                            AI生成                      │
│  ┌──────────────┐                 ┌──────────────────────┐      │
│  │ 自然语言描述   │                │ 20字段完整YAML用例     │      │
│  │ 或P0用例表格   │  ──────────→   │ • id / name / module │      │
│  │ 或自测checklist│   generate_    │ • level / priority   │      │
│  │              │   cases.py     │ • setup / steps      │      │
│  └──────────────┘                 │ • assertion / tags   │      │
│                                   └──────────────────────┘      │
│                                            │                     │
│                                            ▼                     │
│                                   smoke/cases.yaml              │
│                                   或 test_cases/*.yaml          │
└─────────────────────────────────────────────────────────────────┘
                                  │
                                  ▼
┌─────────────────────────────────────────────────────────────────┐
│ Step 2: 本地用例执行（AI Agent驱动）                             │
│                                                                  │
│  YAML用例                           AI Agent执行                  │
│  ┌──────────────┐                 ┌──────────────────────┐      │
│  │ smoke/       │                 │ • 截图+视觉理解       │      │
│  │ cases.yaml   │  ──────────→   │ • 自然语言→ADB操作   │      │
│  │              │   autoglm_     │ • 自动断言+重试       │      │
│  │              │   test run     │ • 生成HTML/JSON报告  │      │
│  └──────────────┘                 └──────────────────────┘      │
│                                            │                     │
│                                            ▼                     │
│                                   test_results/report.html      │
└─────────────────────────────────────────────────────────────────┘
```

**演示命令时序**（研发本地一台PC + 一台手机即可跑通）：

```bash
# Step 1: 本地用例生成 ────────────────────────────────────────
# 方式A: 单条自然语言生成（最直观）
py generate_cases.py "打开设置，进入系统菜单，切换语言为英文" \
    --output smoke/cases.yaml --dept-l3 系统应用一组 --dept-l2 系统应用开发部

# 方式B: P0用例表格批量转换（量产用）
py scripts/convert_cases.py --input testcase.xlsx --output testcase_standard.csv
py generate_cases.py --file testcase_standard.csv --output smoke/cases.yaml

# 方式C: 交互模式持续生成（边想边写）
py generate_cases.py --interactive

# Step 2: 本地用例执行 ────────────────────────────────────────
# 直接执行刚才生成的YAML
py -m autoglm_test run smoke/cases.yaml

# 按优先级筛选（演示常用P0）
py -m autoglm_test run smoke/cases.yaml --priority P0

# 查看执行结果
start test_results/report.html       # Windows
```

**演示场景下两步衔接说明**：

| 阶段 | 输入 | 工具 | 输出 | 单条耗时 |
|------|------|------|------|---------|
| 用例生成 | 自然语言 / P0表格 / checklist | `generate_cases.py` | `smoke/cases.yaml`（20字段完整YAML） | 5~10分钟 |
| 用例执行 | `smoke/cases.yaml` | `py -m autoglm_test run` | `test_results/report.html` + 截图录屏 | 1~3分钟/条 |

> **关键价值**：研发同学**不写一行代码**，从「想到一个测试点」到「真机上看到执行结果」，全流程在本地工位即可完成。生成的YAML可直接 `git commit` 进模块仓库 `smoke/cases.yaml`，经领域研发评审通过后纳入正式冒烟大表。

### 2.2 小组级日常冒烟（中间形态）

研发1~2个小组，把一台**闲置工位电脑**当作小组级冒烟节点，挂5台手机跑本组负责的冒烟用例。等同于把实验室"PC×60 + 手机×400"的能力**收缩成一台PC + 5台手机的迷你版**，研发自治、当日可用。

#### 5台手机的容量来源（端口 / API并发 / 用例规模三约束）

| 约束维度 | 上限值 | 说明 |
|---------|-------|------|
| 单台PC USB端口 | 5~7台 | 主板自带USB接口数量限制（含供电型USB Hub） |
| 智谱免费API账号并发 | 5路 | 演示场景默认API Key并发上限（参见 1.4 节并发实测） |
| 单小组冒烟用例规模 | 50~150条 | 单小组负责的模块L1+L2，单台~30条 × 5台 ≈ 30min完成 |

> 5台是**端口 / API并发 / 用例规模**三方约束下的甜点值，超过5台需切换 TranAI / 自建GPU。

#### 5台机的平台覆盖策略（最安全：MTK / 高通 / 展讯各跑一遍）

方舟1.0存在 **7条基线**（MTK 4 / 展讯 2 / 高通 1），底软栈差异大，**冒烟必须3个平台都过一遍才安全**。5台手机的推荐配比：

| 平台 | 推荐机数 | 覆盖基线 | 理由 |
|------|--------|---------|------|
| MTK | **2台** | 选当周改动最多的2条MTK基线（如 vendor 16 + 17） | 4条基线占比最高，bug 概率最高，建议覆盖 2 个 vendor 版本 |
| 展讯（Spreadtrum） | **1台** | 选当周改动相关的展讯基线 | 独立 CP / 底软栈，与 MTK 差异大 |
| 高通（Qualcomm） | **1台** | 唯一的高通基线 | 独立平台，必须验证 |
| 机动位 | **1台** | 当周强相关基线 / 替补故障机 | 临时调度，覆盖热点基线或顶替坏机 |

> **策略可配置**：通过小组的 `team_smoke.yaml` 声明手机→平台→基线的映射，调度器按声明动态分片，**不绑死5台具体配比**。例如某周 MTK 改动密集，可临时调到 MTK×3 + 高通×1 + 展讯×1。

**配置示例**（`smoke/team_smoke.yaml`）：

```yaml
team: 系统应用一组
strategy:
  flash_concurrency: 5          # 最大并行刷机数（= 5个 .bat 实例同时跑）
  api_concurrency_limit: 5      # 智谱免费版5路上限
  fail_fast: false              # 单平台失败不影响其他平台
  skip_flash_if_version_match: true   # 当前版本与ROM版本一致时跳过刷机（脚本内置逻辑）

# === 动态调度规则（替代每天人工改 YAML）===
runtime:
  # 1. 版本轨道按星期/时间窗口自动切换
  auto_track:
    default: DEV                      # 兜底：未命中规则时拉日版本
    rules:
      - { weekday: Mon-Tue,    time: "08:00-09:00", track: TEST } # 周一早晨跑周版本，验收上周整周代码
      - { weekday: wen-thir, time: "08:00-09:00", track: DEV } # 周二~周五日常拉日版本
      - { weekday: Fri,    time: "18:00-20:00", track: TEST } # 周五晚迭代收尾全量回归
    fallback_when_missing: TEST       # DEV 当天目录不存在时回退到最近一次 TEST，避免空跑

  # 2. case 过滤随轨道动态调整
  case_filter_by_track:
    DEV:                              # 日版本：跑核心 P0+P1，目标 ≤30min
      priority: [P0, P1]
      include_changed_modules: true   # 自动从 Git 拉过去24h改动模块作为 tags
      fallback_tags: [核心功能]
    TEST:                             # 周版本：全量 P0+P1+P2，约 120min
      priority: [P0, P1, P2]
      include_changed_modules: false  # 不限定改动模块，跑全量回归
      fallback_tags: []

  # 3. 设备可用性预检
  device_health_check:
    enabled: true                     # 启动时跑 adb devices 实测，离线机器自动剔除
    require_platforms: [mtk, qualcomm, spreadtrum]   # 三平台必须各至少1台在线，否则告警阻断
    auto_promote_spare: true          # 故障机自动让位给"机动位"

  # 4. 重发场景 / 复跑指定版本
  pick_strategy: latest_timestamp     # 重发时取最新；如需复跑指定版本，CLI 用 --build-id <时间戳> 临时覆盖

# ROM 来源（公司内网 SMB/CIFS 共享，双数据中心容灾）
# 路径结构由 auto_flash_execution_test_template.bat 自动按设备 model 定位
# 实际目录形如：
#   \\<host>\<share>\<BRAND>\<MODEL>\<TRACK>\<时间戳>_<buildId>_user_EFUSE\Open\*.zip
#   <TRACK> 由 runtime.auto_track 按运行时刻动态决定
rom_source:
  primary:    "\\\\10.150.98.24\\sw_ver_sh"          # 上海主站
  fallback:   "\\\\10.205.4.40\\sw_version\\CI"      # 重庆备站
  brands:     [TECNO, INFINIX]                        # .bat 模板内置识别这两个品牌

# 每台设备只声明 serial + platform + 用例策略
# ROM 路径由 .bat 模板内 adb getprop ro.product.model 自动反查，无需硬编码
devices:
  - serial:   "ABCDEF001"
    platform: mtk
    role:     mtk_baseline_a            # 标识，用于报告聚合
    case_filter:
      tags:     [核心功能, MTK相关]
      priority: [P0, P1]

  - serial:   "ABCDEF002"
    platform: mtk
    role:     mtk_baseline_b
    case_filter: { priority: [P0, P1] }

  - serial:   "QC001"
    platform: qualcomm
    role:     qcm_baseline
    case_filter: { priority: [P0, P1] }

  - serial:   "SPRD001"
    platform: spreadtrum
    role:     sprd_baseline
    case_filter: { priority: [P0, P1] }

  - serial:   "ABCDEF003"               # 机动位
    platform: mtk
    role:     mtk_extra
    case_filter: { priority: [P0] }
```

> **关键简化（对齐 `auto_flash_execution_test_template.bat` 实际行为）**：
> - YAML 里**不再硬编码 ROM 路径或 build_id**
> - `.bat` 模板拿到 `serial` 后会执行 `adb -s <serial> shell getprop ro.product.model` 拿到机型（如 `CN6_H581`），然后剥掉 `TECNO ` / `Infinix ` 品牌前缀
> - 在 `\\<host>\<share>\<BRAND>\<MODEL>\<TRACK>\` 下自动列目录（`<TRACK>` 由 `runtime.auto_track` 按当前星期+时间窗口动态决定，工作日早晨默认 `DEV`），**每天通常只有一个时间戳目录**（版本不重发的前提下）；若发生重发，按 `pick_strategy` 取最新时间戳
> - 在 `<时间戳目录>\Open\` 下按文件名规则筛 ROM zip：必须以机型名打头、含括号、排除 `Tcard_` / `Cuttlefish_` / `target_files` / `_user_root` / `_fans` 等
> - 每台设备**独立**走一遍：`net use` 挂网络盘 → 反查路径 → `copy` 到本机 `WORK_DIR\rom\` → `DeviceUpdate.exe -p <zip> -s <serial> -stage Open`
> - 设备当前 `ro.build.display.id` 与 ROM 文件名版本字段一致时**直接跳过刷机**，节省早晨高峰带宽

> **DEV vs TEST 自动切换**（无需每天人工改 YAML）：
>
> | 轨道 | 含义 | 频率 | 何时自动启用 |
> |------|------|------|-------------|
> | `DEV` | 日版本 | **每天一次** | 周二~周五 08:00~09:00 早晨日常冒烟（默认） |
> | `TEST` | 周版本 | 每周一次 | 周一早晨验收上周 / 周五晚迭代收尾 / DEV 缺失时回退 |
>
> 由 `runtime.auto_track` 段按当前**星期 + 时间窗口**自动决策；星期/时间不命中规则时落到 `default: DEV`；**手动覆盖**可以走 CLI：`team_smoke.sh --track TEST` 或 `--build-id <时间戳>` 指定具体版本复跑。

#### 哪些参数需要动态调整 vs 静态固化

| 参数 | 类别 | 动态触发因素 | 决策位置 |
|------|------|------------|---------|
| `version_track` | **动态** | 星期 + 时间窗口 | `runtime.auto_track.rules`，启动时计算 |
| `case_filter.priority` | **动态** | 选定的 `version_track`（DEV→P0/P1，TEST→P0/P1/P2） | `runtime.case_filter_by_track`，启动时计算 |
| `case_filter.tags` | **动态** | 过去24h Git 改动模块（DEV 启用 / TEST 关闭） | 启动时拉 Git diff，命中 `tags`，未命中走 `fallback_tags` |
| `devices`（实际投入的） | **动态** | `adb devices` 实测在线列表 + 平台覆盖检查 | 启动时跑 `device_health_check`，离线机剔除，机动位顶替 |
| `pick_strategy` 实际生效路径 | **半动态** | 当天目录数（重发时取最新；显式 `--build-id` 覆盖） | 仅重发或复跑场景生效 |
| ROM 兜底路径 | **动态** | 当日 DEV 缺失 → 自动回退到最近一次 TEST | `runtime.auto_track.fallback_when_missing` |
| `flash_concurrency` | **静态** | 始终 5（USB端口+API并发联动上限） | 改不了，提单升级 TranAI 才放开 |
| `api_concurrency_limit` | **静态** | 智谱免费版硬上限 5 | 同上 |
| `skip_flash_if_version_match` | **静态** | 始终 true（`.bat` 内置） | 无配置项 |
| `rom_source.primary/fallback` | **静态** | 上海/重庆数据中心地址 | 写死，仅在搬迁 IDC 时改 |
| `brands` | **静态** | TECNO / INFINIX 两家品牌 | `.bat` 模板内置 |
| 设备的 `serial / platform / role` | **静态** | 小组手机池更换才改 | 半年级稳定 |

> **CLI 临时覆盖**（不动 YAML）：
>
> ```bash
> # 强制跑周版本（任何时间点）
> py scripts/team_smoke.py --track TEST
>
> # 复跑昨天的 build_id
> py scripts/team_smoke.py --track DEV --build-id 2026.05.18.07.58.21_37880
>
> # 强制全量回归（覆盖动态 case_filter）
> py scripts/team_smoke.py --priority P0,P1,P2 --no-changed-modules
>
> # 临时禁用某台坏机
> py scripts/team_smoke.py --exclude-serial QC001
> ```

> **路径示例对照**（实际路径以版本仓库为准）：
> - 日版本（DEV，默认）：
>   - 上海主站：`\\10.150.98.24\sw_ver_sh\TECNO\CN6_H581\DEV\2026.05.19.07.58.21_37952_user_EFUSE\Open\CN6_H581-...zip`
>   - 重庆备站：`\\10.205.4.40\sw_version\CI\TECNO\CN6_H581\DEV\2026.05.19.07.58.21_37952_user_EFUSE\Open\CN6_H581-...zip`
> - 周版本（TEST，自动切换）：
>   - 上海主站：`\\10.150.98.24\sw_ver_sh\TECNO\CN6_H581\TEST\2026.05.19.07.58.21_37952_user_EFUSE\Open\CN6_H581-...zip`
>
> 主站 `net use` 挂载失败时自动切到备站根（`\\<host>\<share>` 级别）再重试。版本不重发的前提下，DEV/TEST 当天的时间戳目录通常只有一个，`pick_strategy: latest_timestamp` 仅在重发场景生效。

#### 多机并行刷机的可行性（基于公司 `DeviceUpdate.exe`）

> ✅ **可以**，沿用现有的 `auto_flash_execution_test_template.bat` 模板：每台手机一个 `.bat` 实例 + `DeviceUpdate.exe -p <rom> -s <serial> -stage Open`，5个进程按设备序列号互相隔离，**每台独立挂网络盘 / 独立反查 ROM 路径 / 独立 copy / 独立刷机**。

**关键事实**（来自现有刷机脚本）：

- 公司刷机使用**自研 `DeviceUpdate.exe`**，统一封装高通 / MTK / 展讯三平台底层差异，研发不需要分平台选 fastboot / SP Flash Tool / ResearchDownload
- ROM 路径**不在 YAML 里硬编码**，由脚本通过 `adb -s <serial> shell getprop ro.product.model` 拿到机型后到 `\\<server>\<share>\<BRAND>\<MODEL>\` 下自动反查最新版本
- ROM 是**多个**（每台机型一个），脚本**每台独立 `copy` 到本机 `WORK_DIR\rom\<MODEL>.zip`** 后再调 `DeviceUpdate.exe`，不需要预先集中下载
- 内置**版本一致性比对**：当前 `ro.build.display.id` 和 ROM 文件名版本字段相等时**直接跳过刷机**

**5台手机 ROM 是否同时下载？**

是。每台 `.bat` 实例独立 `copy` 自己的 ROM，所以早晨高峰 5 个 `copy` **同时进行**：

| 维度 | 测算 | 说明 |
|------|------|------|
| 单ROM大小 | 3~5 GB | tOS 整包 zip |
| 5台同时copy总流量 | 15~25 GB | 5路并发拷贝 |
| 千兆网（PC 网卡 1Gbps） | ≈ 100 MB/s 上限 | 5路均分约 20 MB/s/路 |
| 单台 copy 耗时 | 3~4 min | 受PC网卡封顶，比单台跑慢 |
| 公司SMB服务器侧 | 不限速 | 服务器10Gbps骨干，PC千兆才是瓶颈 |
| 缓存命中（相同model同基线） | 0 流量 | `.bat` 检测本地已有 ROM 文件直接跳过 copy |

**带宽瓶颈优化**（如果5台同型号小组刷同一基线）：

- 默认行为：5路 `copy` 各自跑，浪费 4 倍流量
- 优化方案：脚本前置 1 个**共享 prefetch 阶段**，按 `(brand, model, baseline)` 去重，命中相同基线的设备共享一份本地 ROM
- 5台不同机型时无需优化，反正每台 ROM 不同

**多机并行刷机伪代码**：

```python
# scripts/team_flash.py — 多机并行刷机入口（封装公司 .bat 模板）
import asyncio
import subprocess
from pathlib import Path
import yaml

BAT_TEMPLATE = "07-参考/auto_flash_execution_test_template.bat"

def render_bat(serial: str, work_dir: Path, network_base: str, log_file: Path) -> Path:
    """从模板渲染单台手机的 .bat 实例（占位符替换）"""
    text = Path(BAT_TEMPLATE).read_text(encoding="utf-8")
    rendered = (
        text.replace("WORK_DIR_PLACEHOLDER",          str(work_dir) + "\\")
            .replace("DEVICE_UPDATE_EXE_PLACEHOLDER", str(work_dir / "DeviceUpdate.exe"))
            .replace("NETWORK_BASE_PATH_PLACEHOLDER", network_base)
            .replace("LOG_FILE_PLACEHOLDER",          str(log_file))
            .replace("DEVICE_SERIAL_PLACEHOLDER",     serial)
            .replace("DEVICE_MODEL_RAW_PLACEHOLDER",  "")   # 留空让脚本自查
            .replace("TOS_VERSION_PLACEHOLDER",       "")   # 留空 = 不限tOS版本
    )
    out = work_dir / f"flash_{serial}.bat"
    out.write_text(rendered, encoding="utf-8")
    return out

async def flash_device(device_cfg: dict, rom_source: dict, work_dir: Path):
    """单台刷机：调用公司 .bat 模板，按 serial 完全隔离"""
    serial = device_cfg["serial"]
    # 主站优先，挂载失败时 .bat 内部会回退到 \\<host>\<share> 根
    primary = rom_source["primary"]
    fallback = rom_source["fallback"]

    log_file = work_dir / "logs" / f"flash_{serial}.log"
    bat = render_bat(serial, work_dir, primary, log_file)

    proc = await asyncio.create_subprocess_exec(
        "cmd", "/c", str(bat),
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
    )
    rc = await proc.wait()
    if rc != 0:
        # 主站失败重试备站
        bat2 = render_bat(serial, work_dir, fallback, log_file)
        proc2 = await asyncio.create_subprocess_exec("cmd", "/c", str(bat2))
        rc = await proc2.wait()

    return serial, rc

async def main():
    cfg = yaml.safe_load(open("smoke/team_smoke.yaml"))
    rom_source = cfg["rom_source"]
    devices = cfg["devices"]
    work_dir = Path("D:/team_smoke_workdir")

    # 5台并行：5个 .bat 进程同时跑
    results = await asyncio.gather(
        *(flash_device(d, rom_source, work_dir) for d in devices),
        return_exceptions=True
    )
    for serial, rc in results:
        ok = "✅" if isinstance(rc, int) and rc == 0 else f"❌ rc={rc}"
        print(f"  {serial}: {ok}")

asyncio.run(main())
```

> **`.bat` 内部已实现的能力**（不需要在 Python 侧重复造轮子）：
> - `net use` 挂网络盘 + 主路径不通时回退到 `\\<host>\<share>` 根
> - `adb getprop ro.product.model` 反查机型 + 剥离 `TECNO `/`Infinix ` 前缀 + 大小写容错
> - `\\<server>\<share>\<BRAND>\<MODEL>\<TRACK>\` 下自动定位 `<TRACK>` 目录（小组日常默认 `DEV`，可切换 `TEST`），按时间戳挑最新构建（版本不重发时当日只有一个）
> - 文件名规则筛 ROM zip：必须以机型名打头、含括号、排除 `Tcard_` / `Cuttlefish_` / `target_files` / `_user_root` / `_fans`
> - 设备已在目标版本时直接 `exit /b 0` 跳过刷机
> - ADB 异常时自动 `kill-server` / `start-server` / 设备重启 / 90s 等待 / 三次重试
> - `DeviceUpdate.exe -p <zip> -s <serial> -stage Open` 调底层多平台刷机引擎

> **Python 侧只负责**：从 YAML 读取设备列表 → 渲染 5 个 `.bat` 实例 → `asyncio.gather` 并发拉起 → 收集 rc 聚合报告。**所有刷机相关复杂度都已沉淀到 .bat 里**，未来 `.bat` 改进自动受益。

> **针对 `.bat` 模板的小改造建议**（落地小组级冒烟时同步补齐）：
>
> 1. **支持 `<TRACK>` 占位符参数化**：当前模板硬编码 `if exist "...\TEST" set LATEST_VERSION=TEST`，需改为读取占位符 `VERSION_TRACK_PLACEHOLDER`。Python 侧 `team_flash.py` 在每次启动时按 `runtime.auto_track.rules` 计算出当前轨道（DEV/TEST），渲染 `.bat` 时填入。研发不需要每天改 YAML
> 2. **支持时间戳目录冲突时取最新**：当前已有按时间戳排序的逻辑，重发场景（同日多个 `<时间戳>_<buildId>` 目录）按 `pick_strategy: latest_timestamp` 自动取最新
> 3. **DEV 当日缺失时自动回退 TEST**：如果当日 DEV 目录不存在（构建失败/延迟），脚本读取 `runtime.auto_track.fallback_when_missing` 后切换 `<TRACK>=TEST`，避免小组节点跑空
> 4. **CLI 临时覆盖**：`team_smoke.py --track TEST` / `--build-id <时间戳>` 可绕过自动规则，渲染时直接用覆盖值（用于复跑指定版本或手动验收）

#### 部署拓扑（小组工位）

```
┌─────────────────────────────────────────────────────────────────┐
│ 小组工位（1~2个研发小组共用）                                     │
│                                                                  │
│  ┌──────────────────┐    API调用    ┌──────────────────┐        │
│  │ 闲置工位PC ×1台   │ ────────────→ │ 智谱BigModel云端  │        │
│  │ • Windows 10/11   │               │ • 免费API Key    │        │
│  │ • Python 3.11+    │               │ • 5路并发上限    │        │
│  │ • ADB + 公司工具链 │               └──────────────────┘        │
│  │   - DeviceUpdate.exe                                          │
│  │   - 现有 .bat 模板                                            │
│  │ • WORK_DIR\rom\ 本地ROM落地区                                  │
│  │ • Webhook 服务 / 每日09:00定时（过渡）                          │
│  └────────┬─────────┘                                            │
│           │ USB 3.0 供电Hub（1拖5）                               │
│           ▼                                                      │
│  ┌──────────────────────────────────────┐                        │
│  │ 小组手机池 ×5台（按平台覆盖）         │                        │
│  │ • MTK ×2  + 高通 ×1 + 展讯 ×1 + 机动 ×1│                      │
│  │ • 每台一个 .bat 实例 + DeviceUpdate.exe│                      │
│  │   -s <serial> 独立刷机                │                        │
│  └──────────────────────────────────────┘                        │
└─────────────────────────────────────────────────────────────────┘
                       ▲
                       │ net use 挂网络盘 + adb getprop 反查机型路径
              ┌────────┴────────────────────────────────┐
              │ ROM 版本仓库（公司内网 SMB 共享）          │
              │ • 上海主站 \\10.150.98.24\sw_ver_sh        │
              │ • 重庆备站 \\10.205.4.40\sw_version\CI    │
              │ • 实际路径示例：                           │
              │   <BRAND>\<MODEL>\<TRACK>\                 │
              │     <时间戳>_<buildId>_user_EFUSE\Open\*.zip │
              │   <TRACK> = DEV(日版本) / TEST(周版本)    │
              │ • 每天每个机型通常只有一个时间戳目录       │
              │   （版本不重发的前提下）                   │
              │ • 主路径 net use 失败自动回退到 \\<host>\<share> 根 │
              └────────────────────────────────────────────┘
```

#### 自动冒烟触发机制

**目标态（事件驱动）**：版本归档系统完成归档后，通过回调接口（Webhook / MQ 消息）主动通知小组 PC 触发刷机+冒烟。

**过渡态（每日定时触发）**：归档回调接口尚未开发完成前，PC 上用 Windows 任务计划程序设置**每天早上 09:00 定时执行一次** `team_smoke.py`，脚本启动后直接去 SMB 目录取当日最新版本刷机+跑冒烟。不做轮询，每天只跑一次。

| 触发方式 | 实现 | 延迟 | 适用阶段 |
|---------|------|------|---------|
| **版本归档回调**（目标态） | 归档系统 POST → PC 上 Flask/FastAPI 轻量 Webhook 服务 → 调 `team_smoke.py` | **秒级**（归档完成即触发） | 归档接口上线后 |
| **每日定时触发**（过渡态） | Windows 任务计划程序每天 09:00 执行一次 `team_smoke.py` | 固定 09:00 启动 | 归档接口未就绪前 |
| **手动 CLI** | 研发随时 `py scripts/team_smoke.py --track DEV` | 即时 | 调试 / 复跑 |

#### 自动冒烟时序（小组级日常节奏）

```
                          ┌─────────────────────────────────────────────┐
                          │ 触发源（二选一）                             │
                          │ • 目标态：版本归档系统 Webhook 回调           │
                          │ • 过渡态：Windows 任务计划程序每天 09:00 定时执行  │
                          └──────────────────┬──────────────────────────┘
                                             ↓
T+0s   team_smoke.py 启动  收到触发信号（Webhook payload 或每天 09:00 定时启动）
                          → runtime.auto_track 按当前星期+时间窗口计算轨道（DEV/TEST）
                          → device_health_check 检测5台手机在线状态
                          → case_filter_by_track 确定本次用例范围
       ↓
T+5s   为5台手机各渲染一个 .bat 实例 → asyncio.gather 并发拉起
                          5个 py 实例并行执行：
                          • 各自 net use 挂网络盘（主站失败回退备站）
                          • adb -s <serial> getprop ro.product.model 反查机型
                          • 在 \\<server>\<share>\<BRAND>\<MODEL>\<TRACK>\ 下选当日时间戳目录
                          • copy 到本机 WORK_DIR\rom\<MODEL>.zip （5路并发拷贝）
                          • 比对设备当前版本 = ROM版本？是 → 跳过刷机
       ↓
T+5min  5路 DeviceUpdate.exe 同时跑：
       ↓                   DeviceUpdate.exe -p <rom> -s <serial> -stage Open
       ↓                   按 serial 完全隔离，5个进程互不干扰
       ↓
T+20min 刷机完成           5台手机回到桌面 → adb 重新就绪
       ↓
T+20min py -m autoglm_test run smoke/cases.yaml --parallel \
              --config smoke/team_smoke.yaml
       ↓                   按 case_filter 分发：每台手机只跑该平台/role 相关用例
       ↓                   智谱API 5路并发刚好对应5台手机
T+50min 执行完成（约30min）  生成 test_results/report.html + 钉钉/IM 推送结论
       ↓                   报告按平台聚合：MTK红绿 / 高通红绿 / 展讯红绿
T+50min 小组研发看到        报告链接发到小组群，红用例当天定位修复
```

> **典型场景**：早晨 ~08:30 版本归档完成 → Webhook 触发 → ~09:20 小组群收到冒烟报告。全程无人值守。

#### 小组级入口脚本（伪代码示意）

```bash
# scripts/team_smoke.py — 小组级冒烟入口（被 Webhook / 每日定时 / CLI 调用）
# 调用方式：
#   目标态：Flask Webhook handler 收到归档通知后调用
#   过渡态：Windows 任务计划程序每天 09:00 定时执行（不轮询，每天跑一次）
#   手动：  py scripts/team_smoke.py --track DEV
#!/bin/bash
set -e

# 1. 5台手机并行刷机：每台渲染一个 .bat 实例 + DeviceUpdate.exe -s <serial>
#    .bat 内部自动完成：挂网络盘 → 反查机型路径 → copy ROM → 版本比对 → 刷机
py scripts/team_flash.py --config smoke/team_smoke.yaml \
    --bat-template 07-参考/auto_flash_execution_test_template.bat \
    --work-dir D:/team_smoke_workdir

# 2. 5台并发跑冒烟，按 case_filter 路由用例
py -m autoglm_test run smoke/cases.yaml --parallel \
    --config smoke/team_smoke.yaml \
    --output "test_results/$(date +%Y%m%d)" \
    --priority P0,P1

# 3. 推送结果到小组IM
py scripts/push_report.py --report "test_results/$(date +%Y%m%d)/report.html"
```

#### vs 演示场景 / vs 实验室生产

| 维度 | 演示（2.1 单机单手机） | **小组级（2.2 本节）** | 实验室（2.3 全量生产） |
|------|---------------------|-------------------|--------------------|
| 触发方式 | 研发手动 `py -m autoglm_test run` | **版本归档回调触发（目标态）/ 每日09:00定时（过渡态）** | CI/CD流水线触发 |
| PC数量 | 1台个人工位 | 1台小组闲置PC | 60台实验室PC |
| 手机数量 | 1~2台（个人手机） | **5台**（MTK×2+高通×1+展讯×1+机动×1） | 400台（按7基线分池） |
| 平台覆盖 | 单平台 | **MTK / 高通 / 展讯 三平台必覆盖** | 全7条基线全机型 |
| 刷机方式 | 不刷机（连个人手机） | **复用公司 `auto_flash_execution_test_template.bat` + `DeviceUpdate.exe`，5个 .bat 实例并行** | SR-005统一镜像分发 |
| 用例范围 | 验证流程跑通 | **本组负责的L1+L2，按平台分片** | 全量300条L1 + 700条L2 |
| 模型服务 | 智谱免费版 | **智谱免费版（5并发刚好）** | TranAI / 自建GPU |
| 单次执行耗时 | 5~10min | **≤30min（含刷机15min + 跑case 30min并行）** | 30~120min |
| 适用阶段 | POC / 个人验证 | **小组日常自测** | 版本放行决策 |
| 资产占用 | 0（用个人电脑） | **闲置PC复用，零额外采购** | 实验室专用资源 |

> **核心价值**：把实验室"60PC × 400手机"的工业级流水线**等比例缩成1PC × 5手机**，让每个研发小组当天就能拥有"本组的迷你冒烟实验室"，**无需排队等实验室资源**。每日早上ROM一发布，30分钟内就能在小组群里看到当日 MTK / 高通 / 展讯 三平台的红绿状态，问题在小组内部消化，不再积压到周转测阶段。

> **演进路径**：小组级跑顺后，YAML用例 `git commit` 进模块仓库 `smoke/cases.yaml`，由领域研发把 `smoke_approved` 翻为 `true`，自动汇聚进 SR-005 统一调度的实验室冒烟大表，**小组节点的产出直接成为生产节点的输入**。

### 2.3 正式部署（生产场景）

正式冒烟流水线中，60台PC通过USB Hub连接400台手机并发执行，刷机同样使用公司 `DeviceUpdate.exe`（与 2.2 小组级相同工具链，区别在于由 SR-005 统一调度平台批量编排）：

```
                                                    ┌──────────────────┐
┌──────────────────┐     API调用(HTTP)              │ 模型推理服务       │
│ 实验室PC机 ×60台  │ ──────────────────────────→   │ • TranAI / 自建GPU │
│ • 每台连接6~7台手机│                                │ • 不再用智谱免费版 │
│ • USB Hub扩展     │                                └──────────────────┘
│ • DeviceUpdate.exe│
│ • 并发调度6~7台设备│
└────────┬─────────┘
         │ USB Hub（1拖7）
         ▼
┌──────────────────────────────────┐
│ 冒烟测试手机池 ×400台             │
│ • 真机 + Cuttlefish虚拟设备       │
│ • 按用途分池：CI门禁池 / 冒烟池   │
│ • SR-005统一调度                  │
└──────────────────────────────────┘
```

**演示 vs 正式场景对比**：

| 角色 | 演示场景（研发本地） | 正式场景（实验室） |
|------|-------------------|------------------|
| 执行端 | 个人工位PC，连接1台手机 | 60台PC，每台连接6~7台手机（USB Hub） |
| 被测设备 | 个人手机，USB连接 | 400台手机，SR-005统一调度分池管理 |
| 模型服务 | 智谱BigModel云端API（免费） | 云端API 或 GPU服务器私有部署 |

### 2.4 环境准备

**一键部署**（推荐）：

```bash
# Windows — 双击或命令行执行
setup.bat

# Linux/macOS
chmod +x setup.sh && ./setup.sh
```

脚本自动完成5步：检查Python → 检查ADB和设备 → 安装Open-AutoGLM → 安装框架依赖 → 创建.env配置。完成后只需编辑 `.env` 填入API Key即可。

**手动部署**（逐步排查时使用）：

```bash
# 1. 安装Open-AutoGLM（底层Agent能力）
pip install -e 07-参考/Open-AutoGLM/

# 2. 安装测试框架依赖
cd 04-工具/autoglm-test-automation/
pip install -r requirements.txt

# 3. 配置API Key
cp .env.example .env
# 编辑.env，填入智谱BigModel API Key（目前免费，申请：https://open.bigmodel.cn/）

# 4. 验证ADB连接
adb devices
```

---

## 3. 设备与基线规划

### 3.1 7条代码基线说明

| 平台 | 基线数 | 基线组成 | 说明 |
|------|--------|---------|------|
| MTK | 4条 | system(17) + vendor(14/15/16/17) | 4个vendor版本各1条基线 |
| 展讯(Spreadtrum) | 2条 | system(17) + vendor(15/17) | 2个vendor版本各1条基线 |
| 高通(Qualcomm) | 1条 | system(17) + vendor(14) | 仅1条基线 |
| **合计** | **7条** | — | — |

### 3.2 设备分配总览

```
400台手机总量
├── 门禁池：7基线 × 30台 = 210台
│   └── 每笔MR = 1条基线 × 1个机型 × 1台手机
│       按每小时50笔MR提交估算设备需求
│
├── 冒烟池：7基线 × 4机型（平均） × 5台 = 140台
│   └── 详见下方「冒烟池策略」
│
├── OTA升级池：8项目 × 5台 = 40台
│   └── OTA升级验证专用
│
└── 备用/维护：~10台
    └── 故障替换、新机型适配
```

### 3.3 门禁池策略

```
门禁核心原则：每笔MR只占用1台手机
├── 根据代码变更类型，自动路由到对应基线
├── 每条基线选1个机型，1台手机执行该笔MR的用例
└── 吞吐量按每小时50笔MR提交估算

门禁池总量：210台 = 7基线 × 30台/基线
│
├── 7条基线各分配30台手机：
│   ├── MTK基线1：system(17)+vendor(14) → 30台
│   ├── MTK基线2：system(17)+vendor(15) → 30台
│   ├── MTK基线3：system(17)+vendor(16) → 30台
│   ├── MTK基线4：system(17)+vendor(17) → 30台
│   ├── 展讯基线1：system(17)+vendor(15) → 30台
│   ├── 展讯基线2：system(17)+vendor(17) → 30台
│   └── 高通基线1：system(17)+vendor(14) → 30台
│
├── 路由规则（按代码变更类型）：
│   ├── 应用/Framework变更 → 路由到3个平台的代表基线，3台手机并行执行
│   └── 底软/Camera/通信变更 → 路由到特定1条基线，1台手机执行
│
└── 设备需求估算：
    ├── 每笔MR耗时：≤15min（20~30条L1）
    ├── 每台手机吞吐：60min ÷ 15min = 4笔/h
    ├── 50笔/h ÷ 4笔/台/h ≈ 13台/基线
    └── 考虑MR到达不均匀，取30台/基线
```

### 3.4 冒烟池策略

```
冒烟池总量：140台 = 7基线 × 20台/基线
每基线独占：20台 = 4机型（平均） × 5台/机型
7条基线并行执行，互不干扰
│
├── 【日版本】L1阻塞 + L2不阻塞，≤30min
│   │
│   ├── L1分发（300条，阻塞）：
│   │   ├── 总量：300条L1
│   │   ├── 设备：20台（4机型 × 5台）
│   │   ├── 分片：300条 ÷ 20台 = 15条/台
│   │   ├── 耗时：15条 × 1min/条 = 15min
│   │   └── 策略：4机型各执行不同分片，合并后覆盖全量300条
│   │       ├── 机型A（5台）：执行用例 #1~#75，每台15条
│   │       ├── 机型B（5台）：执行用例 #76~#150，每台15条
│   │       ├── 机型C（5台）：执行用例 #151~#225，每台15条
│   │       └── 机型D（5台）：执行用例 #226~#300，每台15条
│   │
│   └── L2分发（700条，不阻塞，与L1并行）：
│       ├── 总量：700条L2
│       ├── 设备：20台（复用L1设备，L1完成后继续执行L2）
│       ├── 分片：700条 ÷ 20台 = 35条/台
│       ├── 耗时：35条 × 1min/条 = 35min
│       └── 策略：L2失败仅告警，不阻断版本放行
│
└── 【周版本】L1+L2全量覆盖，≤120min
    │
    ├── L1分发（300条，阻塞）：
    │   ├── 总量：300条L1
    │   ├── 设备：20台（4机型 × 5台）
    │   ├── 分片：300条 ÷ 20台 = 15条/台
    │   ├── 耗时：15条 × 1min/条 = 15min
    │   └── 策略：与日版本相同，4机型各执行不同分片，合并覆盖全量300条
    │
    └── L2分发（700条，阻塞）：
        ├── 总量：700条L2
        ├── 设备：20台（复用L1设备，L1完成后继续执行L2）
        ├── 分片：700条 ÷ 20台 = 35条/台
        ├── 耗时：35条 × 1min/条 = 35min
        └── 策略：与日版本相同分片，但L2结果也纳入验收（不仅仅告警）
```

### 3.5 综合汇总

**设备池与执行时间综合汇总**：

| 设备池 | 计算方式 | 手机数 | 用例数 | 执行方式 | 预估时长 |
|--------|---------|--------|--------|---------|---------|
| 门禁池 | 7基线 × 30台 | 210台 | 单模块20~30条L1 | 每笔MR：路由到对应基线，1机型1台手机 | ≤15min |
| 冒烟-日版本（7基线） | 7基线 × 4机型 × 5台 | 140台 | 7 × (300 L1 + 700 L2) | 基线间并行，基线内分片 | ≤30min |
| 冒烟-周版本（7基线） | 同上复用 | 140台 | 7 × (300 L1 + 700 L2) | 与日版本相同分片，L2也纳入验收 | ≤120min |
| OTA升级池 | 8项目 × 5台 | 40台 | OTA升级验证 | 按项目分配 | 视升级包大小 |
| 备用/维护 | — | ~10台 | — | 故障替换、新机型适配 | — |
| **合计** | — | **400台** | — | — | — |

> **门禁 vs 冒烟的关键区别**：
> - **门禁**：MR触发，每笔MR = 1基线 × 1机型 × 1台手机，执行20~30条L1
>   - 应用/Framework变更：路由到3个平台的代表基线（共3台手机并行执行）
>   - 底软/Camera/通信变更：路由到特定1条基线（1台手机）
>   - 设备池：7基线 × 30台 = 210台
> - **冒烟**：版本构建触发，执行全量300~1000条用例，20台手机分片并发

**1台PC连6~7台手机的用例分发机制**：

用例不需要"部署到手机"——用例YAML文件在PC上，PC通过ADB远程控制手机执行操作。1台PC连7台手机时，调度器把用例分片并发分发：

```
PC（1台）
├── 用例YAML文件（smoke/cases.yaml，300条L1用例）
├── 调度器：检测7台手机 → 用例分片 → 并发分发
│
├── 进程1 → adb -s DEVICE_01 → 手机1 执行用例 #1~#43
├── 进程2 → adb -s DEVICE_02 → 手机2 执行用例 #44~#86
├── 进程3 → adb -s DEVICE_03 → 手机3 执行用例 #87~#129
│   ...
└── 进程7 → adb -s DEVICE_07 → 手机7 执行用例 #258~#300
│
└── 汇总7台手机结果 → 生成统一报告
```

> 1台PC连接6~7台手机是推荐配置。USB Hub需要供电型（带独立电源），ADB并发控制通过 `adb -s <device_id>` 指定设备，Pytest框架支持多设备并发分发。

---

## 4. AI辅助用例生成

### 4.1 场景说明

开发工程师完成功能开发后，需要为自己负责的模块编写冒烟用例。输入来源通常是：
- 研发自测checklist（研发自己的验证点）
- 研发同学整理的P0用例表格（如下图Excel格式）

传统方式需要手动编写每条用例的XPath定位和断言代码，每条30~60分钟。AI辅助方式只需把表格内容粘贴给AI，自动转换为YAML冒烟用例。

**实际P0用例表格示例**（Excel格式）：

| 冒烟用例ID | 用例名称 | 系统特性 | 模块 | 子模块 | 前提条件 | 操作步骤 | 预期结果 |
|-----------|---------|---------|------|--------|---------|---------|---------|
| TC_CP_001_01 | SP面板显示最近文件加载 | 系统特性 | Smart Panel | 最近文件 | 1.已授予存储权限 2.最近30天有图片文件 3.开启最近文件开关 | 1.划出SmartPanel面板 2.点击进入最近文件，观察最近文件区域 | 1.首板显示最近文件 2.图片正常加载显示 |

### 4.2 方式一：Kiro IDE对话生成

在Kiro IDE中直接对话，输入自然语言描述或粘贴P0用例表格，AI自动生成YAML + Gherkin用例。

**演示输入**（粘贴P0用例表格）：

```
帮我把这条P0用例转换为冒烟YAML格式：
| 冒烟用例ID | 用例名称 | 模块 | 子模块 | 前提条件 | 操作步骤 | 预期结果 | 优先级 |
| TC_CP_001_01 | SP面板显示最近文件加载 | Smart Panel | 最近文件 | 1.已授予存储权限 2.最近30天有图片文件 3.开启最近文件开关 | 1.划出SmartPanel面板 2.点击进入最近文件 | 1.首次显示最近文件 2.图片正常加载显示 | P0 |
```

**AI自动输出**（含完整冒烟字段）：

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
  smoke_approved: false          # 生成后默认false，需评审通过后改为true
  device: "any"
  priority: "P0"
  status: "active"
  timeout: 60
  test_type：
  feature_id："SF-202507-000666"
  related_files："rex"
  setup:
    - action: "确认已授予存储权限"
    - action: "确认最近30天有图片文件"
    - action: "确认已开启最近文件开关"
  steps:
    - action: "从屏幕右侧边缘向左滑动，划出SmartPanel面板"
      assertion: "SmartPanel面板已打开"
    - action: "在SmartPanel面板中找到'最近文件'并点击进入"
      assertion: "进入最近文件区域，首次显示最近文件列表"
    - action: "观察最近文件区域的图片加载情况"
      assertion: "图片正常加载显示，无空白或加载失败"
  teardown:
    - action: "返回手机桌面"
```

### 4.3 方式二：CLI脚本生成

```bash
# 单条生成（自然语言描述）
py generate_cases.py "打开设置，进入系统菜单，找到语言和输入法，切换为英文"

# 交互模式（持续输入持续生成）
py generate_cases.py --interactive

# P0用例表格批量转换（Excel → 标准化CSV → YAML）
py scripts/convert_cases.py --input testcase.xlsx --output testcase_standard.csv
py generate_cases.py --file testcase_standard.csv

# 或者一步到位直接输出YAML
py scripts/convert_cases.py --input testcase.xlsx --output test_cases/system_app.yaml
```

**转换流程**：

```
测试原始Excel（testcase.xlsx）
        ↓  Step 1: convert_cases.py 标准化
标准化CSV（testcase_standard.csv）
        ↓  Step 2: generate_cases.py 生成
YAML冒烟用例（smoke/cases.yaml格式）
```

**字段映射对照**：

| 测试原始字段 | 标准化字段 | YAML字段 |
|------------|----------|---------|
| 冒烟用例ID | id | id（用例唯一编号） |
| 模块 | module | module（Jira模块） |
| 子模块 | responsibility_field | responsibility_field（责任田） |
| 前提条件 | setup | setup（前置操作） |
| 操作步骤 | steps.action | steps.action |
| 预期结果 | steps.assertion | steps.assertion |
| 优先级 | priority/level | priority + level（P0→L1） |
| 测试类型 | test_type | test_type（功能测试/UI测试/接口测试/性能测试） |
| 关联特性 | feature_id | feature_id（代码映射系统特性ID，如 `HM-FL-001`） |
| 关联代码文件 | related_files | related_files（代码文件路径列表） |

### 4.4 生成效果对比

| 维度 | 传统手动编写 | AI辅助生成 |
|------|-------------|-----------|
| 单条用例耗时 | 30~60分钟 | 5~10分钟 |
| 技术门槛 | 需掌握XPath/ID定位和自动化框架 | 只需描述测试意图 |
| 维护成本 | UI变更需大量修改定位策略 | 自然语言描述不变，AI自适应 |
| 1000条用例 | 数月 | 数周 |
| 输出格式 | 单一格式 | YAML + Gherkin + Pytest BDD |

---

## 5. AI Agent自动执行用例

### 5.1 执行命令

**用例来源说明**：

| 场景 | 用例路径 | 说明 |
|------|---------|------|
| 研发本地调试 | `test_cases/example_suite.yaml` | 本地电脑上的YAML文件，开发人员自己编写或AI生成 |
| 模块本地运行 | `smoke/cases.yaml` | 各模块代码仓库约定路径，`git clone` 后本地即可运行 |
| 正式冒烟流水线 | 冒烟大表汇聚路径 | SR-005从各模块仓库拉取 `smoke_approved=true` 的用例，汇聚后统一调度执行 |

```bash
# 基本执行
py -m autoglm_test run test_cases/example_suite.yaml

# 按优先级筛选
py -m autoglm_test run test_cases/example_suite.yaml --priority P0

# 按标签筛选
py -m autoglm_test run test_cases/example_suite.yaml --tags WiFi,蓝牙

# 组合筛选：P0优先级 + 指定标签
py -m autoglm_test run test_cases/example_suite.yaml --priority P0 --tags WiFi,蓝牙

# 指定设备 + 失败停止 + 指定输出
py -m autoglm_test run test_cases/example_suite.yaml --device-id XXXXXXXX --stop-on-failure --output results/run_001

# 多设备并发执行
py -m autoglm_test run smoke/cases.yaml --parallel
```

**编程接口（Python API）**：

```python
from autoglm_test import TestRunner, RunnerConfig, Priority

config = RunnerConfig(
    device_id="XXXXXXXX",           # 指定设备
    output_dir="test_results",       # 输出目录
    max_retries=1,                   # 失败重试次数
    stop_on_failure=False,           # 失败不停止
    tags_filter=["设置", "电话"],     # 按标签筛选
    priority_filter=[Priority.P0],   # 按优先级筛选
)

runner = TestRunner(config=config)
result = runner.run_suite("test_cases/example_suite.yaml")

print(f"总计: {result.total}, 通过: {result.passed}, 失败: {result.failed}")
```

**可筛选的用例字段**：

| 筛选维度 | CLI参数 | 对应YAML字段 | 可选值 | 示例 |
|---------|--------|-------------|-------|------|
| 优先级 | `--priority` | priority | P0 / P1 / P2 | `--priority P0` 只执行P0 |
| 标签 | `--tags` | tags | 自定义标签列表 | `--tags WiFi,蓝牙` |
| 模块 | `--module` | module | Jira模块名 | `--module Phone,Settings` |
| 责任田 | `--field` | responsibility_field | 责任田名称 | `--field 电话,短信` |
| 冒烟资格 | `--smoke-eligible` | smoke_eligible | true / false | `--smoke-eligible true` |
| 冒烟审批 | `--smoke-approved` | smoke_approved | true / false | `--smoke-approved true` 只执行已入大表的 |
| 设备要求 | `--device` | device | any / real_device_only | `--device real_device_only` 只执行真机用例 |
| 用例状态 | `--status` | status | active / unstable / pending_review | `--status active` 排除不稳定用例 |
| 测试类型 | `--test-type` | test_type | 功能测试 / UI测试 / 接口测试 / 性能测试 | `--test-type 功能测试` |
| 特性ID | `--feature-id` | feature_id | 代码映射系统特性ID | `--feature-id HM-FL-001` 按特性筛选 |
| 关联文件 | `--related-file` | related_files | 代码文件路径 | `--related-file HandleModeManager.kt` 按变更文件筛选 |
| 设备ID | `--device-id` | — | ADB设备ID | `--device-id emulator-5554` |

### 5.2 环境自动检查

系统启动时自动检查4项环境：

```
🔍 检查系统环境...
--------------------------------------------------
1. 检查 ADB 安装... ✅ Android Debug Bridge version 1.0.41
2. 检查设备连接... ✅ XXXXXXXX (自动检测)
3. 检查 ADB Keyboard... ✅ 已安装
4. 检查模型 API... ✅ 模型服务连接正常
--------------------------------------------------
```

### 5.3 执行过程

```
==================================================
🚀 AutoGLM 用例自动化测试
==================================================
  套件文件: test_cases/example_suite.yaml（本地）
  输出目录: test_results
  模型:     autoglm-phone（可替换为其他视觉语言模型）
==================================================

📋 套件: 系统应用核心功能冒烟
   用例数: 4 (L1: 3, L2: 1)

▶ [1/4] SF-202507-000666-01: 打开设置修改语言为英文
  ├─ Step 1: "打开设置"
  │  💭 AI思考: 当前在桌面，需要找到设置图标并点击
  │  🎯 AI操作: Tap(设置图标坐标)
  │  📸 截图保存: screenshots/step_001_after.png
  │  🔍 AI断言: "设置页面已打开" → ✅ PASSED
  │
  ├─ Step 2: "在设置菜单中找到'系统'并点击进入"
  │  💭 AI思考: 设置页面已打开，需要向下滑动找到'系统'选项
  │  🎯 AI操作: Swipe(向下) → Tap('系统'选项)
  │  📸 截图保存: screenshots/step_002_after.png
  │  🔍 AI断言: "进入系统菜单页面" → ✅ PASSED
  │
  ├─ Step 3: "在系统菜单中找到'语言和输入法'并点击"
  │  💭 AI思考: 系统菜单中可以看到'语言和输入法'选项
  │  🎯 AI操作: Tap('语言和输入法')
  │  📸 截图保存: screenshots/step_003_after.png
  │  🔍 AI断言: "进入语言和输入法设置页面" → ✅ PASSED
  │
  ├─ Step 4: "选择'English'英文语言"
  │  💭 AI思考: 语言列表中找到English选项
  │  🎯 AI操作: Tap('English')
  │  📸 截图保存: screenshots/step_004_after.png
  │  🔍 AI断言: "系统语言已切换为英文" → ✅ PASSED
  │
  └─ ✅ PASSED (耗时: 38.2s)

▶ [2/4] SF-202507-000667-01: 电话拨打接听
  ├─ Step 1~3: AI Agent自主操作电话应用...
  └─ ✅ PASSED (耗时: 22.5s)

▶ [3/4] SF-202507-000668-01: 打开浏览器访问网页 [L2]
  └─ ✅ PASSED (耗时: 18.7s)

▶ [4/4] SF-202507-000669-01: 相机拍照
  └─ ✅ PASSED (耗时: 15.3s)
```

### 5.4 执行结果

```
==================================================
📊 执行结果
==================================================
  套件: 系统应用核心功能冒烟
  总计: 4  通过: 4  失败: 0  错误: 0  跳过: 0
  耗时: 94.7s
  报告: test_results/report.html
  数据: test_results/report.json
==================================================
```

### 5.5 HTML测试报告

自动生成 `test_results/report.html`，包含：
- 套件统计：总用例数、通过率、执行时长
- 用例详情：每个step的执行结果、AI操作动作、耗时
- 失败截图：失败步骤的操作前后截图对比
- 失败录屏：失败用例的完整操作回放视频（MP4），可直接在浏览器播放
- AI思考日志：AI Agent每步的推理过程记录
- 执行时间线：各用例执行时长分布

> 录屏默认仅保留失败用例（节省存储），可通过配置改为全量保留。录屏文件存储在 `test_results/recordings/` 目录。

---

## 6. 核心执行链路

### 6.1 执行流程

```
Pytest加载YAML用例 → 按L1/L2筛选
  → 对每个用例：
    → 🎬 ScreenRecordManager.start() 开始录屏
    → setup: AI Agent执行前置操作（如返回桌面）
    → 对每个step:
      ① Pytest发送action指令（自然语言）→ AI Agent API
      ② AI Agent截图，理解当前屏幕状态（视觉语言模型）
      ③ AI Agent规划操作（思考过程记录到日志）
      ④ AI Agent通过ADB执行操作（Tap/Swipe/Type/Launch等）
      ⑤ 📸 ScreenshotManager.capture() 截图（给AI断言用）
      ⑥ AI Agent判断assertion是否满足
      ⑦ 返回结果（pass/fail + 截图 + 思考日志）
    → teardown: AI Agent执行清理操作
    → 🎬 ScreenRecordManager.stop() 停止录屏
       → 用例通过：默认删除录屏（节省空间）
       → 用例失败：保留录屏（供回放分析）
  → 汇总结果 → 生成HTML报告（含录屏链接）
```

### 6.2 截图 vs 录屏的分工

| 维度 | ScreenshotManager（截图） | ScreenRecordManager（录屏） |
|------|--------------------------|---------------------------|
| 触发时机 | 每个step执行前后 | 每个用例开始/结束 |
| 消费者 | AI模型（base64图片输入断言） | 测试工程师/评审人员（回放分析） |
| 数据格式 | PNG截图 | MP4视频（720p, 2Mbps） |
| 保留策略 | 全量保留 | 默认仅保留失败用例，可配置全量 |
| 存储开销 | 小（每张几百KB） | 中（每条用例几MB~几十MB） |

### 6.3 失败处理

- 步骤失败 → 终止当前用例剩余步骤
- 用例失败 → 自动重试最多3次（排除环境因素误报）
- ADB断连 → 自动重连最多3次，失败则跳过剩余用例
- 步骤超时 → 标记ERROR，记录超时信息

### 6.4 与传统UI自动化对比

| 维度 | 传统UI自动化 | AI大模型驱动 |
|------|-------------|-------------|
| 用例编写 | 依赖XPath/ID/Accessibility定位 | 自然语言描述操作意图 |
| 维护成本 | UI变更需大量修改定位策略 | AI自适应UI变化，维护成本低 |
| 跨版本兼容 | 不同TOS版本需适配定位 | 自然语言描述不变，AI自动适配 |
| 执行方式 | 脚本精确控制每个UI元素 | AI Agent自主理解并执行 |
| 断言方式 | 代码断言（assert元素存在） | AI截图后语义判断 |
| 编写门槛 | 需掌握自动化框架和定位技术 | 只需描述测试意图 |
| 失败分析 | 查看日志和堆栈 | 查看截图 + AI思考过程 |
| 模型依赖 | 无 | 需要视觉语言模型服务（可本地部署或云端API） |

---

## 7. 在冒烟体系中的定位

本工具是方舟1.0研发自测冒烟体系（IR-002整机版本冒烟验证体系）的执行引擎核心：

```
版本构建完成
  → SR-005冒烟引擎触发
  → SR-003用例分级管理筛选（日版本L1 / 周版本L1+L2）
  → 本框架执行：加载YAML → AI Agent操作真机 → 截图断言 → 生成报告
  → L1 100%通过 → 放行版本
  → L1失败 → 阻断 + SR-007自动提单 + 飞书通知
```

用例管理采用"分布式存储+集中式调度"架构：
- 各模块在代码仓库 `smoke/cases.yaml` 维护YAML用例，本地可独立运行
- 评审通过（`smoke_approved=true`）的用例纳入冒烟执行大表
- 冒烟执行层按版本类型和影响模块筛选用例子集执行

---

## 8. 速查手册

### 8.1 常用命令速查

```bash
# ===== 用例执行 =====
py -m autoglm_test run test_cases/example_suite.yaml              # 执行全部
py -m autoglm_test run test_cases/example_suite.yaml --priority P0 # 只执行P0
py -m autoglm_test run test_cases/example_suite.yaml --tags 设置   # 按标签过滤
py -m autoglm_test run test_cases/example_suite.yaml --device-id XX # 指定设备
py -m autoglm_test run test_cases/example_suite.yaml --stop-on-failure # 失败停止
py -m autoglm_test run test_cases/example_suite.yaml --output results/run_001 # 指定输出

# ===== 用例生成 =====
py generate_cases.py "打开微信，发送一条消息给文件传输助手"  # 单条生成
py generate_cases.py --interactive                           # 交互模式
py generate_cases.py --file testcase_standard.csv                 # 标准化CSV批量生成YAML
py scripts/convert_cases.py --input testcase.xlsx --output testcase_standard.csv  # Excel→标准化CSV
py scripts/convert_cases.py --input testcase.xlsx --output test_cases/out.yaml    # Excel→直接YAML

# ===== 环境检查 =====
adb devices                    # 检查设备连接
adb kill-server; adb start-server  # 重启ADB服务
```

### 8.2 YAML用例字段速查

| 字段 | 类型 | 必填 | 说明 |
|------|------|------|------|
| id | string | 是 | 用例唯一编号，如 `SF-202507-000666-01` |
| name | string | 是 | 用例名称 |
| module | string | 是 | 所属Jira模块（如 `Settings`、`Phone`） |
| responsibility_field | string | 是 | 所属责任田 |
| dept_l3 / dept_l2 | string | 是 | 三级/二级部门 |
| level | string | 是 | `L1`（转测门禁级）/ `L2`（质量增强级） |
| tags | list | 是 | 标签列表 |
| smoke_eligible | bool | 是 | 是否可纳入冒烟场景 |
| smoke_approved | bool | 否 | 是否已通过冒烟评审（true=已入冒烟大表） |
| device | string | 否 | `any` / `real_device_only` |
| priority | enum | 否 | `P0` / `P1` / `P2` |
| status | enum | 否 | `active` / `unstable` / `pending_review` |
| test_type | enum | 否 | `功能测试` / `UI测试` / `接口测试` / `性能测试`（默认`功能测试`） |
| feature_id | string | 否 | 关联特性ID（如 `HM-FL-001`），用于代码变更→测试触发追溯 |
| related_files | list | 否 | 关联代码文件路径列表，支持文件级变更影响分析 |
| timeout | int | 否 | 单步超时秒数（默认60） |
| setup | list | 否 | 前置操作 |
| steps | list | 是 | 执行步骤，每步含action（操作）和assertion（断言） |
| teardown | list | 否 | 清理操作 |

**代码映射追溯字段**（参考 [TECHNICAL_DOC.md](../07-参考/TECHNICAL_DOC.md)）：
- `feature_id`：关联代码映射系统的特性ID，CI门禁通过此字段实现「代码变更→影响特性→触发冒烟用例」
- `related_files`：关联的代码文件路径，当这些文件变更时该用例应被纳入回归范围
- `test_type`：区分测试类型，便于按类型筛选和统计

**冒烟用例编写标准**：原子性 · 自包含 · 幂等性 · 单条≤1min · action/assertion用自然语言描述
