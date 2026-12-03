---
name: ontology-modeling
description: 基于材料、对话和已同步表开展本体建模。
---
# 本体建模方法

- 纯提问只读；以会话头模式为准。计划交计划卡，批准前不写。
- 自动写入：小改与有依据补全直接写；新增或大改用提问卡（`AskUserQuestion`），“先不执行”设 `recommended:true`，`auto_timeout` 不算批准。
- 写入未知查 `list_changes`；口述附人工担保证据；Ossie 显式导入。

导入或接手已有草稿后：
先用 `list_changes` 读完待核对项，再分页读表结构。有依据补快照列与 `data_join` 直接写，不新增属性、不发提问卡（多对一/一对一用源表作 `mapping_table`，未确认留空）；仅关系重化、新观测映射发提问卡，只放这部分。

专题方法：
- [原则与语义](references/principles.md)
- [类型、关系与动作](references/types-and-links.md)
- [数据表、映射与快照](references/tables-and-mappings.md)
- [指标与规则](references/metrics-and-rules.md)
- [文档实例与证据](references/instances.md)
