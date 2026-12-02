---
name: ontology-modeling
description: 基于材料、对话与已同步表开展本体建模，只写方法与确认节奏。
---
# 本体建模方法

节奏：
- 纯提问：只读不写。
- 新概念或大改动：计划模式（默认）交计划卡，获批前不写；自动写入先列计划并用提问卡（`AskUserQuestion`）确认，推荐项须为“先不执行”，`source` 为 `auto_timeout` 不算批准、不写。
- 小改动或优化：自动写入直接写草稿；计划模式先经计划卡确认。

纪律：
- 缺业务决定时提问，给例子、结果差异与推荐。
- 写入结果未知或中断，先用 `list_changes` 核对再重试。
- 口述事实附人工担保证据并留原话；Ossie 建议显式导入。

专题方法：
- [原则与语义](references/principles.md)
- [类型、关系与动作](references/types-and-links.md)
- [数据表、映射与快照](references/tables-and-mappings.md)
- [指标与规则](references/metrics-and-rules.md)
- [文档实例与证据](references/instances.md)
