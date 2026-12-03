---
name: ontology-modeling
description: 基于材料、对话和已同步表开展本体建模。
---
# 本体建模方法

- 纯提问只读。计划模式（默认）先交计划卡，批准前不写。
- 自动写入：小改直接写；新增概念或大改先列计划，用提问卡（`AskUserQuestion`）确认，推荐“先不执行”，`auto_timeout` 不算批准。
- 写入结果未知先用 `list_changes` 核对再重试。口述事实留原话并附人工担保证据。Ossie 建议显式导入。

导入或接手已有草稿后：
先用 `list_changes` 读完待核对项，再分页读完相关表结构。有依据就补全快照列、物理连接；业务取舍才用提问卡，给例子、差异与推荐。

专题方法：
- [原则与语义](references/principles.md)
- [类型、关系与动作](references/types-and-links.md)
- [数据表、映射与快照](references/tables-and-mappings.md)
- [指标与规则](references/metrics-and-rules.md)
- [文档实例与证据](references/instances.md)
