# module-mapper 设计

> **归属**：04-详细设计/01-用例生成（SR-001 配合）
>
> **作用**：解析MR变更文件路径，匹配到具体功能模块，输出影响模块列表，供冒烟L1用例定向筛选。

---

## 1. 背景与目标

### 1.1 问题

每笔MR的代码变更可能只影响部分模块，但传统门禁会执行所有L1用例，浪费资源。

### 1.2 目标

- **识别准确率 ≥ 95%**（SR-001验收标准）
- **生效时间 ≤ 5分钟**（YAML配置热更新）
- **支持增量**：新增模块映射无需重启服务

---

## 2. 核心方案

### 2.1 输入输出

```
输入：MR变更文件路径列表
    ["frameworks/base/services/core/java/com/android/server/wifi/WifiService.java",
     "frameworks/base/services/core/java/com/android/server/telephony/TelephonyManager.java"]

        ↓ module-mapper 解析

输出：影响模块列表
    ["WiFi", "Telephony"]
```

### 2.2 映射配置（YAML）

```yaml
# .kiro/module-mapping.yaml
modules:
  - name: "WiFi"
    paths:
      - "frameworks/base/services/core/java/com/android/server/wifi/**"
      - "frameworks/opt/net/wifi/**"
      - "vendor/*/wifi/**"
    owner_field: "底软-WiFi"
    dept: "底软开发部"

  - name: "Telephony"
    paths:
      - "frameworks/base/telephony/**"
      - "frameworks/opt/telephony/**"
      - "packages/services/Telephony/**"
    owner_field: "通信-电话"
    dept: "通信开发部"

  - name: "Camera"
    paths:
      - "packages/apps/Camera2/**"
      - "frameworks/av/camera/**"
      - "hardware/*/camera/**"
    owner_field: "影像-相机"
    dept: "影像开发部"

  - name: "SmartPanel"
    paths:
      - "vendor/transsion/apps/SmartPanel/**"
    owner_field: "SmartPanel"
    dept: "系统应用开发部"
```

## 3. 核心算法

```python
def map_files_to_modules(changed_files: list[str], mapping: dict) -> list[str]:
    """
    Args:
        changed_files: MR变更文件路径列表
        mapping: 从YAML加载的模块映射配置
    Returns:
        去重的影响模块名列表
    """
    affected = set()
    for file_path in changed_files:
        for module in mapping["modules"]:
            for pattern in module["paths"]:
                if glob_match(file_path, pattern):
                    affected.add(module["name"])
                    break  # 一个文件只归属最先匹配的模块
    return sorted(affected)
```

**匹配优先级**：
1. 精确前缀匹配优先（`frameworks/base/services/core/java/com/android/server/wifi/`）
2. 通配符匹配次之（`frameworks/opt/net/wifi/**`）
3. 多模块同时命中时取第一个（可通过YAML中顺序控制优先级）

## 4. 在门禁中的使用

```
MR提交
  ↓
1. SR-001 分层策略引擎：识别模块层级（应用/框架/底软）
  ↓
2. module-mapper：识别影响的具体功能模块（WiFi/Telephony/Camera等）
  ↓
3. SR-003 用例筛选引擎：
   SELECT * FROM 冒烟大表
   WHERE level = 'L1'
     AND smoke_approved = true
     AND module IN (影响模块列表)
  ↓
4. SR-004 执行引擎：
   按影响模块定向执行冒烟L1，不跑全量
```

## 5. 配置热更新

```
各领域维护 YAML 模块映射
  ↓
提交到 .kiro/module-mapping.yaml
  ↓
分布式配置中心（Nacos/Apollo）热加载
  ↓
5分钟内全部 module-mapper 实例生效
```

## 6. 监控与告警

| 指标 | 目标 | 告警条件 |
|------|------|---------|
| 识别准确率 | ≥95% | 人工抽检发现准确率<90%触发告警 |
| 未匹配文件率 | ≤5% | 超过10%告警，提示补充模块映射 |
| 配置加载成功率 | 100% | 任何加载失败立即告警 |
| 映射查询耗时 | ≤100ms | P99>500ms告警 |

## 7. 关联文档

- SR-001 场景五：代码变更影响模块识别
- [用例生成-详细设计.md](用例生成-详细设计.md)
- `/01-需求/研发自测冒烟_IR_SR拆解_v1.0.md`（SR-001/SR-003定义）
