# 架构简化实施计划

日期：2026-12-01。设计：[架构简化：草稿直写与会话级建模 MCP](../design/2026-12-01-modeling-mcp.md)（下称“设计”，MM-xx 指其第 4 节决定）。

## 0. 分支与协作

验收修正（2026-12-03）：在建模 MCP 的 `list_changes` 增加会话待核对视图，复用转换报告、当前草稿和已同步表结构计算。补全 `apply_changes` 的分操作 Schema、批量参数错误和示例，并补充建模技能的接手核对方法。覆盖待核对项出现、分页及消失和写入契约，运行后端全量测试与 DataAgent 集成校验。

- 集成分支 `feat/simplify`（从 main 切出，含本计划和设计）。各工作线从它切自己的分支，PR 目标是 `feat/simplify`，CI 通过并经 Codex 评审后合入。全部完成并通过第 4 节验收后，`feat/simplify` 一次合入 main 并发布（MM-15：一次切换，不留中间版本）。
- 每条工作线只改自己负责的文件；需要改别人负责的文件时，在结果里写明，不直接改。
- 本期不删除提案相关表和会话旧列；它们在第 3 阶段统一删除，保证集成分支在中间阶段仍能运行。
- 数据库迁移：只有工作线 A（第 1 阶段）和第 3 阶段的清理新增 Alembic 迁移，避免并行迁移分叉。
- 工作目录注意事项：
  - 后端测试在工作目录里用 `PYTHONPATH=src .venv/bin/python -m pytest`，不要 `uv run`（会改写共享虚拟环境）；先确认 `ontofoundry_api.__file__` 指向本工作目录。
  - 前端类型检查用 `npx tsc -b`（`tsc -p .` 什么都不查）；`node_modules` 是软链时 Vitest 加 `--cache=false`。
  - 提交时只暂存明确路径（如 `apps/api/src apps/api/tests apps/web/src docs integrations`），不要 `git add apps` 或 `.`。
  - 文档、测试只用虚构的工作空间名和业务表名。

## 1. 第 1 阶段（并行）

### A. 草稿写入管线（后端核心）

范围：MM-01、MM-02、MM-03、MM-05 的人工保存部分、MM-14 之外的发布检查。

1. 新服务 `services/draft_writes.py`：`apply_changes(db, session, ops, actor) -> {written, issues}`。`ops` 为有类型的 `create` / `patch`（只改给出的字段）/ `delete`，复用 `contracts/proposals.py` 的元素类型、引用解析和分组，复用 `proposal_apply.py` 的试算与应用。结构错误整次拒绝；完整性问题（含原接受时的实例检查）随结果返回，不拒绝。实例一律暂存（AI-11）。一个事务内写草稿、写实例、追加变更记录。
2. 变更记录（`change_events`）新增两列：所属原子组、撤销标记；一条 Alembic 迁移。
3. 撤销服务：整元素级联撤销（逻辑参照 `proposal_decisions.py:117-166`），数据源改为变更记录；依赖方按当前草稿引用图实时计算；同一原子组一起撤销。
4. 未发布修改查询：本会话变更记录（前后值、修改人、原子组、是否已撤销），供 MCP 的 `list_changes` 和前端修改清单使用。
5. 人工保存改走 `apply_changes`：`element_save.py` 保留编辑范围、改名重写引用、影响指标；去掉 `changes.py` 中的批次与合并链；`/element-saves` 与 `/element-saves/preview` 迁到会话接口（`api/sessions.py`），路径不变或在结果中写明新路径。
6. 发布：发布预览和发布接入原接受时的实例检查（`accept_checks.py`）；“发布前问题”接口（按当前草稿实时计算）。
7. 测试：写入成功/结构拒绝/完整性提示、实例暂存、撤销（含互换英文标识的原子组、级联、他人修改被一并撤销的现有行为）、人工保存、发布拦截。

不做：MCP 端点、前端、删除提案层代码（第 3 阶段）。

### B. 建模 MCP 端点与读工具

范围：MM-05 鉴权、MM-07（不含写工具）、MM-09 搜索、MM-14、设计第 6 节读工具。

1. 端点 `POST /api/v1/mcp/modeling`；配置项建模专用令牌（`config.py`，未配置时端点返回 503）；每个工具带 `session_id`，按会话找工作空间，按会话创建人的编辑权限检查、会话未废弃。问数 `/mcp` 不接受该令牌。
2. `api/mcp_rpc.py`：工具按自身声明读写注解（写工具 `readOnlyHint: false, destructiveHint: false`）；业务错误返回 `isError: false` 加字段级错误；请求体上限 2 MB。保持问数 MCP 行为不变。
3. 共用检索：把 `services/ontology_search.py`、`services/mcp_ontology.py` 中检索、读取、反查抽成只依赖传入内容（定义 + 实例）的函数；问数传已发布版本与 `instance_store.visible()`，建模传会话草稿与 `baseline(..., session_id)`。
4. 读工具：`list_changes`（先读现有变更记录列，A 合入后补新列）、`list_tables`（搜表名、表注释、列名、列注释，分页）、`describe_tables`、`read_material`（无 id 时按名称搜索）、`search_elements`、`get_element`；单页 12 KB，超大单个元素整份返回。
5. 测试：鉴权（令牌、问数端点拒绝）、各读工具、分页、问数 MCP 回归不变。

不做：写工具（第 2 阶段）。

### C. 前端第一批（不依赖新后端）

范围：设计第 7 节中不依赖新接口的部分、MM-06 前端、MM-10 前端。

1. 建模页删除左侧“构建配置”（业务场景标签、业务知识、业务数据、选表弹窗），布局改为左对话、右草稿两栏。
2. 删除右栏计划面板 `PlanPanel` 及展开事件接管，计划在对话计划卡里看和确认。
3. 权限模式沿用现有选择器，选项从四档收成“计划 / 自动写入”两档，默认计划：前端 `BuilderPage.tsx:411-415`，后端兜底 `api/agent_conversation.py:662` 改为 `plan`（只改这一行）。
4. “新建会话”只清空当前选择、显示空对话；首次发送或上传时经 `endpointResolver` 的 `ensure` 创建（`BuilderPage.tsx:394`）。
5. 文档管理页只列上传的文档，去掉“表结构收据”“对话需求”筛选项（`DocumentMaterials.tsx:98-120`）。
6. 1440×900 截图对比，`npm run test:visual`；更新受影响的视觉基线并在结果中列出。

### E. 技能与集成包

范围：MM-13、MM-06 配置、MM-15 升级步骤。

1. 两个建模技能合并为一个只写方法的技能（如何识别对象和关系、计划确认节奏、何时问用户、写入结果未知时先 `list_changes` 再重试、口述事实附人工证据），工具用法不写进技能。
2. 删除 `integrations/dataagent/shared/scripts/` 9 个脚本、`generate_output_schemas.py`、建模技能 `output-schema.json`、`extract-kit/`、`steps/` 及对应测试；同步 `Makefile`、`build_packages.py`、`install.sh`、`scripts/check_conventions.py`、`offline_budget.py`（保留问数技能检查）。
3. 更新 `plugin.json`（建模 MCP 登记说明、去掉运行级 MCP 与修正轮次）、`agents/agent_ontofoundry.md`（关闭计划超时自动批准、先 `list_changes`）、`迁移说明.md`（建模 MCP 登记、建模令牌配置、已有话题快照刷新 SQL、升级前先发布）。
4. `integrations/dataagent/tests` 全部通过。

### G. 固定回归集

范围：设计第 9 节第 1 步。

1. 一条命令可重放：164 表 Doris 模拟（`~/.local/odw-doris/arch-gov-sim/`）加五类情况（纯提问、改一条说明、无 DDL 主键的 OLAP 表、Doris v2/v3 类型、超出旧表清单截断的表）。记录回合数、耗时、工具调用数、修改数、快照列识别、物理关联、单次写调用最长耗时。
2. 脚本与说明放 `scripts/regression/`（不含真实内网名称），可分别对旧版（v0.6.0）和新版运行。
3. 在 v0.6.0 跑出基线并写进结果；环境起不来时写明卡在哪一步。

## 2. 第 2 阶段（A 合入后并行）

- **B2 写工具**：`apply_changes`、`add_objects_from_tables`（服务端展开对象、属性、值域、表数据集、单表映射，参照 `expand_tables.py` 的规则），调用 A 的服务；口述事实允许智能体新增人工证据（作者为会话创建人）。
- **D 对话后端**：`api/agent_conversation.py` 去掉工作包、续做、结单、运行凭据、会话模式和自动存对话材料；同一会话有运行中任务时拒绝发送（读 DataAgent 话题当前任务）；转发时在消息开头写当前会话 id 和附带材料；`ConversationMessageRequest` 增加附件、允许只带附件；`present_messages` 从转发头还原附件；`readFile` 区分材料与 DataAgent 文件。
- **F 导入**：显式导入预览后直接调 `apply_changes` 写草稿；删除发消息时的隐式导入和确认后的补全流程。
- **C2 前端第二批**：右栏未发布修改清单与撤销、发布前问题展示（替换提案面板）；对话附件（`uploadFiles`、`uploadBeforeConversation`、打开附件显示）。

## 3. 第 3 阶段：清理

删除设计第 8 节列出的代码、提案相关表与会话旧列（一条迁移；升级脚本发现待审批次时拒绝）；导入报告去掉批次外键；更新 `docs/concepts/` 剩余引用；发布说明。

## 4. 验收

按设计第 9 节第 5 步：回归集对比基线，核心功能逐项走通，局域网 IP 访问验证一次。通过后 `feat/simplify` 合入 main。
