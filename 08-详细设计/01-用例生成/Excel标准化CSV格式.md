# Excel 标准化 CSV 格式

> **归属**：04-详细设计/01-用例生成
>
> **作用**：定义测试P0用例Excel表格转换到标准化CSV的字段映射，为 `generate_cases.py` 提供统一输入格式。

---

## 1. 转换流程

```
研发自测原始Excel（testcase.xlsx）
        ↓  Step 1: convert_cases.py 标准化字段映射
标准化CSV（testcase_standard.csv）
        ↓  Step 2: generate_cases.py 调用AI生成
YAML冒烟用例（smoke/cases.yaml）
```

## 2. 标准化CSV列定义

| 列名 | 类型 | 必填 | 说明 | 对应YAML字段 |
|------|------|------|------|-------------|
| 冒烟用例ID | string | 是 | 用例唯一ID | `id`（关联特性编码） |
| 用例名称 | string | 是 | 简短描述 | `name` |
| 系统特性 | string | 否 | 所属系统特性 | — |
| 模块 | string | 是 | Jira模块名 | `module` |
| 子模块 | string | 否 | 责任田 | `responsibility_field` |
| 前提条件 | string | 否 | 分号或换行分隔 | `setup[].action` |
| 操作步骤 | string | 是 | 分号或换行分隔 | `steps[].action` |
| 预期结果 | string | 是 | 分号或换行分隔 | `steps[].assertion` |
| 优先级 | enum | 是 | P0/P1/P2 | `priority` + `level` |

## 3. 示例 CSV

```csv
冒烟用例ID,用例名称,系统特性,模块,子模块,前提条件,操作步骤,预期结果,优先级
TC_CP_001_01,SP面板显示最近文件加载,系统特性,Smart Panel,最近文件,"1.已授予存储权限 2.最近30天有图片文件","1.划出SmartPanel面板 2.点击进入最近文件","1.首板显示最近文件 2.图片正常加载显示",P0
TC_CP_002_01,电话拨打10086,系统特性,Phone,拨号,"1.已插入SIM卡","1.打开电话应用 2.拨打10086 3.等待5秒挂断","1.电话拨出成功 2.挂断正常",P0
TC_CP_003_01,WiFi连接断开,系统特性,WiFi,连接,"1.WiFi AP可用","1.打开设置WiFi 2.连接AP 3.断开连接","1.连接成功 2.断开成功",P0
```

## 4. 字段映射规则

### 4.1 列名别名识别（convert_cases.py）

```python
COLUMN_ALIASES = {
    "id":                    ["冒烟用例ID", "用例ID", "TestCase ID", "TC_ID", "Case ID"],
    "name":                  ["用例名称", "TestCase Name", "Case Name", "标题"],
    "module":                ["模块", "Module", "一级模块"],
    "responsibility_field":  ["子模块", "SubModule", "责任田", "二级模块"],
    "setup_raw":             ["前提条件", "Precondition", "前置条件", "Setup"],
    "steps_raw":             ["操作步骤", "Steps", "测试步骤", "Operation"],
    "assertion_raw":         ["预期结果", "Expected Result", "断言", "Expected"],
    "priority":              ["优先级", "Priority", "Level", "等级"],
}
```

### 4.2 优先级→level映射

| Excel优先级 | YAML level | YAML priority |
|------------|-----------|--------------|
| P0 | L1 | P0 |
| P1 | L1 | P1 |
| P2 | L2 | P2 |
| 其他 | L2（默认） | — |

### 4.3 多步操作拆解

原始Excel操作步骤字段可能是：
```
1.打开电话应用 2.拨打10086 3.等待5秒挂断
```

拆解规则：
- 优先按 `1.`、`2.`、`3.` 数字编号拆分
- 次优按 `;`、`；`、换行符拆分
- 拆解后每一步作为独立step的action，对应位置的预期结果作为assertion

## 5. CLI 使用

```bash
# 方式一：两步转换
py scripts/convert_cases.py --input testcase.xlsx --output testcase_standard.csv
py generate_cases.py --file testcase_standard.csv

# 方式二：一步到位
py scripts/convert_cases.py --input testcase.xlsx --output test_cases/system_app.yaml
```

## 6. 常见问题

| 问题 | 解决方案 |
|------|---------|
| Excel字段名非标准（如"用例ID" vs "TC_ID"） | `convert_cases.py`通过别名表自动识别 |
| 操作步骤只有1步但没编号 | 整体作为一个step的action |
| 预期结果条数与操作步骤不匹配 | 多余的assertion并入最后一个step，缺失的assertion为空 |
| 优先级字段空值 | 默认按L2处理，并记录warning |

详见 [用例生成-详细设计.md](用例生成-详细设计.md)
