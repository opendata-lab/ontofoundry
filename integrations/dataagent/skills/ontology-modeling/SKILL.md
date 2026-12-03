---
name: ontology-modeling
description: 基于材料、对话和已同步表开展本体建模。
---
# 本体建模方法

- 纯提问只读；以会话头模式为准。计划先交计划卡，批准前不写。
- 自动写入：小改与有依据补全直接写；新增概念或大改用提问卡（`AskUserQuestion`），推荐“先不执行”，`auto_timeout` 不算批准。
- 写入未知查 `list_changes`；口述附人工担保证据；Ossie 显式导入。

导入或接手已有草稿后：
先用 `list_changes` 读完待核对项，再分页读完相关表结构。有依据就补全快照列、物理连接（`data_join`）直接写；仅需新增元素（新外键属性、关系重化成对象、新观测映射）的业务取舍才用提问卡，卡片只放这部分。

专题方法：
- [原则与语义](references/principles.md)
- [类型、关系与动作](references/types-and-links.md)
- [数据表、映射与快照](references/tables-and-mappings.md)
- [指标与规则](references/metrics-and-rules.md)
- [文档实例与证据](references/instances.md)
