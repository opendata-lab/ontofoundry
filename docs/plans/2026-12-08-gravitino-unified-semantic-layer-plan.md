# 以 Apache Gravitino 为语义底座：实施计划

日期：2026-12-08。设计见[以 Apache Gravitino 为语义底座](../design/2026-12-08-gravitino-unified-semantic-layer.md)。GV-01～GV-11 已全部确认。

按依赖顺序分四个 PR。每个 PR 合并后主干都能部署：前两个 PR 先接上 Gravitino 读取，再删旧代码。

| PR | 内容 | 依赖 |
|---|---|---|
| 1 | 部署与客户端 | — |
| 2 | 表和材料改从 Gravitino 读写，表页、术语与文章页，删除连接、表同步、材料库、按业务库取数、SQL 数据集 | 1 |
| 3 | Ossie 0.3 编译器（导入、导出共用），删除 0.2 | — |
| 4 | 发布推送 | 1、3 |

PR 3 可以和 PR 1、2 并行开发，但要在 PR 2 定下数据集来源和材料契约之后再合并。PR 2 同时发布 DataAgent 技能和提示词，并在 Doris 上验证一次问数。

## PR 1：部署与客户端

- `compose.yaml` 和 `scripts/offline-compose.yaml` 都增加 `apache/gravitino:2.0.0`：
  - 元数据库用已有 Postgres 的单独库（初始化脚本建库）；
  - 挂载 MySQL 和 PostgreSQL JDBC 驱动；
  - 后端等待 Gravitino 健康检查通过后再启动。
- 离线包脚本带上 Gravitino 镜像和驱动。
- 新增 `apps/api/src/ontofoundry_api/integrations/gravitino/client.py`：基于 `httpx` 的薄客户端，只实现用到的接口：
  - 列 Catalog、Schema、表；读表；
  - 知识库文章的建、读、搜；
  - 术语的建、读、改、删、检索、修订和绑定；Domain 的建和读；
  - 本体、语义模型、映射的导入、读取、替换。
  Gravitino 返回的错误码映射为 `ServiceError` 子类，`OntologyInUseException` 单独成类并带上映射名和路径。
- 部署配置：Gravitino 地址和服务账号。
- 空间设置增加 Metalake、Catalog 范围、语义模型所在的 `catalog.schema` 和本空间 Domain（Alembic 迁移；保存时 Domain 不存在则创建）。不配置时，建模页提示先配置。
- 测试：客户端用录制的响应做单测；另加一个集成测试，起真实的 `apache/gravitino:2.0.0` 和临时 Postgres，在 CI 中可选执行。

## PR 2：表和材料走 Gravitino，删除旧数据链路

- 数据集来源改为 `catalog_name` + `schema_name` + `table_name`，去掉 `connection_id` 和 `source_kind: query`（GV-09）。核心模型、契约 JSON Schema、Pydantic 和前端类型同步修改；建模 MCP 写入 SQL 来源时报错，提示先落成表。
- `list_tables`、`describe_tables`、写入检查（列是否存在、类型）改读 Gravitino 表接口，按空间做短时缓存。
- 表结构变化影响改为对比 Gravitino 当前表结构与已发布版本引用的列，删除元数据快照表。
- 材料：
  - 对话上传和 `read_material` 改为写入、读取 Gravitino 知识库文章，文章挂在本空间 Domain 下；
  - 列表和检索带 `domain` 过滤（检索参数 `q`）；按名读取时先检查文章属于本空间 Domain；
  - 证据定位增加 `revision_token`，文章改过后，证据旁提示“原文已更新”；
  - 正文超过 1 MiB 时拒绝上传，提示拆分；
  - `read_material` 同时能列出和读取本空间术语（按名称、同义词匹配），证据记录术语名和 `version`。
- 界面（设计 §9）：
  - 「表」页：Catalog → Schema → 表 → 列，含类型、注释、主键、统计、引用它的数据集、列上绑定的术语，以及「在 Gravitino 中打开」链接（先核实 2.0.0 Web 界面的跳转路径）；
  - 「术语与文章」页替换「材料」页：术语的列表、详情、新建、编辑、状态、上下位和相关术语、绑定到表或列、修订历史、删除；文章的列表、检索、正文、新建、上传、编辑、删除。
- 删除：
  - 连接管理（后端与页面）、连接池、表同步、本地材料库；
  - 表数据预览、指标试跑；
  - `instance_plan.py`、`source_rows.py`，以及 `get_object` / `resolve_entity` 和实例邻域（`instance_query.py:242-261`）的取数分支；
  - SQL 数据集及其探测与预览（`dataset_validation.py:25-75`）；
  - 证据校验（`materials_lookup.py`）、原生包导出（`exports.py:163`）、导入记录（`imports.py:215`）改为读取知识库文章，删除材料外键（`db_models.py:231,339`）；
  - 相应表的 Alembic 迁移（按 GV-03 不迁移数据）。
- 同步更新：
  - 建模技能和问数 Agent 提示词（`integrations/dataagent/`）：问数取数改由 DataAgent 数据源完成；
  - `docs/concepts/`：`datasets-and-binding.md`、`evidence-and-instances.md`。
- 界面改动按视觉规范在 1440×900 下截图对比，并跑 `npm run test:visual`。

## PR 3：Ossie 0.3 编译器

- 内置上游 `0.3.0.dev0`（与 Gravitino 2.0.0 相同的 `3719487`）的三份 Schema，更新 `PROVENANCE.md`。
- 核心模型与 Ossie 0.3 的双向转换：
  - 导出用设计 §4.1 的对应关系，沿用现有转换规则（`exporter.py`、`export_metrics.py`）；字段 `datatype` 由列类型推导，快照列输出为时间维度（设计 §12）。中文显示名和 UUID 写进 `annotations.gravitino_properties` / `nonportable_extensions`；动作、文档实例、表达不了的规则写进转换报告。
  - 导入读三文档（JSON 或 YAML，ZIP 或多文件），按 `ontology_ref`、`semantic_model_ref` 解析，缺依赖的写进报告。
- 语义模型按 Gravitino 2.0.0 接受的写法输出 `custom_extensions`，本体和映射用 `nonportable_extensions`（设计 §2）。
- 输出两种序列化：
  - 交换文件用 Ossie YAML；
  - 推送用 Gravitino 的驼峰 JSON（`replaceDefinition` 只接受这种）。两种由同一中间结构生成。
- 删除 0.2 内嵌格式的导入导出和对应测试样例。
- 测试：
  - 核心 → 0.3 → 核心的往返测试；
  - 上游 `examples/flights.*` 能导入；
  - 导出文件通过内置 Schema 校验。

## PR 4：发布推送

- 按设计 §5 实现每个空间一个串行同步任务：
  - 只推最新已发布版本；
  - 先读回再写，一致的步骤跳过；
  - 写入顺序：删自己的映射 → 替换模型（带读回的 `expectedRevision`）→ 替换本体 → 重建映射 → 读回确认。
- 第 3 步收到外部映射的 409 时，改写“旧版 ∪ 新版”，并记录被阻挡的删除。
- 新增 `gravitino_sync_state`（每个空间一行）。问数 MCP 改读最近一个已同步版本（GV-10）。
- 读回时，Gravitino 中的本体与上次推送摘要不一致：暂停推送，版本页提示外部修改，空间管理员确认后覆盖（GV-08）。
- 发布预览列出“推送到 Gravitino 时会丢失的语义”。
- 术语与指标的绑定（设计 §9.2）：已同步版本上可绑定；验证替换语义模型后绑定是否保留，不保留则推送后按指标名重新绑定。
- 测试（集成测试，真实 Gravitino）：
  - 首次推送；
  - 增加概念；
  - 删除自己映射引用的关系；
  - 标识方式变更；
  - 删除外部映射引用的关系：本体停在“旧版 ∪ 新版”，记录被阻挡的删除；
  - 写入成功但响应丢失后重试：读回后跳过，不重复写；
  - V7 推送期间发布 V8：只推 V8；
  - 已绑定术语的指标在重新推送后仍带着术语。

## 验收

1. 全新安装的离线包能起来，空间设置里能选中 Gravitino Catalog；「表」页能看到表和列，能跳到 Gravitino。
2. 在「术语与文章」页录入术语「净销售额」并绑定到列，再用全流程脚本 `scripts/e2e/run_fullflow.py` 跑一遍（改成从 Gravitino 读表、材料写进知识库），建模 Agent 能读到该术语。建模结束后发布，Gravitino 里能看到本体、语义模型和映射；问数仍然能答对。
3. 在 Gravitino 中建一个引用本空间本体的外部映射，再发布一个删除该概念的版本：版本页显示被阻挡的删除和外部映射名，问数不受影响。
