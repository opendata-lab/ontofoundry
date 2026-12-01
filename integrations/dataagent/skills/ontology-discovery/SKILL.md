---
name: ontology-discovery
description: 从文档、表结构发现实体类型、属性、关系、数据集、映射、指标、规则、动作，判断新增还是复用已有定义，提出供审阅的增量提案。
---
# 建模路由

先定范围：新概念经批准后再展开属性、关系、实例。

先在工作区（/mnt/workspace）用 `"$DATAAGENT_PYTHON_BIN"` 运行本技能 `scripts/init_workflow.py --work-pack <工作包>`，照抄路径、模板和命令，不列目录或读源码。

初始化打印“已保留其成果”时先读[续做](references/steps/resume.md)；否则只读一步骤文件：
- 会新增概念：[计划](references/steps/plan.md)，获批准后同轮读[抽取](references/steps/extract.md)。
- 不加材料的整体优化：[优化](references/steps/optimize.md)，批准后读[增量](references/steps/incremental.md)。
- 不新增概念的小改动：[增量](references/steps/incremental.md)。
- 仅答疑：`prepare_result.py --work-pack <工作包> --no-changes` 后作答。

写完片段读[收尾](references/steps/finish.md)。
