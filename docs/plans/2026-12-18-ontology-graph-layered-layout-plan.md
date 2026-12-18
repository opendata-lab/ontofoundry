# 本体图分层布局计划

设计见 `docs/design/2026-12-18-ontology-graph-layered-layout.md`。

1. `lib/graphLayout.ts`：ELK 分层布局、端口、正交路由与圆角、分量按画布比例排列、标签位置、缩放阈值。
2. `components/OntologyGraph.tsx`：卡片、连线、标签、图例、缩放与缩略图，悬停与选择突出，加载状态与过期结果保护。
3. `ModelResults`、`SemanticView` 传入搜索词并缓存派生图，避免重复布局。
4. `tokens.css` 增加画布变量；视觉规范第 4.1 节补充画布规则。
5. 验证：Vitest、`tsc -b`、lint、构建、`npm run test:visual`；100 个类型及单节点连 10 个关系的压测截图（临时脚本，不提交）。
