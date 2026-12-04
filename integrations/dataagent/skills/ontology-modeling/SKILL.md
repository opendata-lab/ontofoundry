---
name: ontology-modeling
description: 基于材料与已同步表建模。
---
# 本体建模方法

- 纯提问只读；以会话头模式为准。计划交计划卡，批前不写。
- 自动写入：小改与补全直接写；新增/大改发提问卡（`AskUserQuestion`），“先不执行”设 `recommended:true`，`auto_timeout` 不算批准。
- 未知查 `list_changes`；口述附人工担保证据；Ossie 显式导入。

导入或接手已有草稿后：
先读 `list_changes` 待核对总览，按类读完连接候选与待核对，再分页读表结构；有依据原样提交 `apply_op`，写后重读总览。补快照列与连接直接写，不为连表新增外键属性、不发提问卡，不足留空；仅关系重化、新观测映射发提问卡，只放这部分。

专题方法：
- [原则与语义](references/principles.md)
- [类型、关系与动作](references/types-and-links.md)
- [数据表、映射与快照](references/tables-and-mappings.md)
- [指标与规则](references/metrics-and-rules.md)
- [文档实例与证据](references/instances.md)
