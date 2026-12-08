# 以 Apache Gravitino 为语义底座

日期：2026-12-08。状态：决定全部确认（GV-01～GV-03 用户 2026-12-07，GV-04～GV-11 用户 2026-12-08）。基线：main `94cff45`（v0.7.0 之后）。

来源：Apache Gravitino `2.0.0`（2026-12-07 发布）新增业务语义层：业务域、术语表、知识库文章、语义模型、本体与映射，交换格式采用 Apache Ossie。用户 2026-12-07 决定集成 Gravitino：语义的存储和治理交给 Gravitino，OntoFoundry 只做界面和建模流程。表结构和文档本来只是为了辅助建模，交给 Gravitino 后，我们不再自己维护。

本文取代同名草稿的“双平面分层共生”方案（GS-01～GS-12）。那个方案同时保留了我们自己的连接、表同步和材料库，又另加一套 Gravitino 同步。本文只保留一种模式。

## 1. 边界

| 放在 Gravitino | 留在 OntoFoundry |
|---|---|
| 数据源与表结构（Catalog → Schema → Table → Column，含注释和主键），连接在 Gravitino 自带的 Web 界面里配置 | 全部建模界面：本体浏览和编辑、建模对话、未发布修改、发布；以及 Gravitino 业务语义的查看和编辑界面：表浏览、术语、知识库文章（§9）。Gravitino 2.0 没有语义层界面 |
| 建模材料和术语：知识库文章（Markdown）、术语表 | 建模会话、建模 MCP、技能 |
| 已发布的本体、语义模型和映射（Ossie）：其他团队、引擎和智能体读取的权威版本 | 会话草稿、变更记录与撤销、已发布版本快照（三方合并的基线）|
| 外部映射对本体的引用保护（`409`） | Ossie 表达不了的内容：动作定义、文档实例、证据、元素 UUID、中文显示名，见 §4 |
| | 问数 MCP（只读已发布版本），见 §6 |

一句话概括分工：Gravitino 管“存什么、谁能看”，OntoFoundry 管“怎么建、怎么改、怎么审”。

## 2. 实测结论（2026-12-08，本地 `apache/gravitino:2.0.0`）

用虚构的「星港销售」数据实测：在临时 Postgres 中建 `mart.customers`、`mart.orders`、`crm.agents` 三张表，Gravitino 的 Catalog 指向它，元数据库用默认的内置 H2。

| 检查 | 结果 |
|---|---|
| 版本 | `/api/version` 返回 `2.0.0`，提交 `8c686b8`，发布时间 2026-12-07 07:47 UTC（GitHub release） |
| 内存 | 单容器空闲约 504 MiB |
| JDBC 驱动 | 镜像不带驱动：`jdbc-postgresql/libs` 里只有 Gravitino 自己的 jar，需要另外放入驱动（本次用 `postgresql-42.7.4.jar`）。Doris Catalog 同理，需要 MySQL 驱动 |
| 表结构 | `GET .../tables/orders` 返回列名、类型（如 `decimal(12,2)`）、注释，以及 `indexes` 里的 `PRIMARY_KEY` |
| 导入本体 | `POST /ontologies/ossie`，YAML 请求体，`0.3.0.dev0`：200 |
| 导入语义模型 | `POST .../schemas/mart/semantic-models/ossie`：200，`revision: 1`；`version` 写成 `0.2.0.dev0` 或 `0.3.0.dev0` 都接受。`source` 指向 `crm` schema 的表也接受（跨 schema 可行）；指向不存在的表时返回 `IllegalSemanticModelException: ... does not exist` |
| 导入映射 | `POST .../semantic-models/sales_model/ontology-mappings/ossie`：200 |
| 改本体 | 整份替换用 `PUT /ontologies/{o}`，请求体为 `{"updates":[{"@type":"replaceDefinition","definition":…}]}`，`definition` 是 Gravitino 返回的驼峰 JSON 形式，不是 Ossie YAML。`PUT /ontologies/{o}/ossie` 返回 405 |
| 引用保护 | 删掉被映射引用的关系 `Customer.name` 后替换：返回 `OntologyInUseException`（code 1010），点名 `sales_pg.mart.sales_model.sales_mapping` 和 JSON 路径。只改说明时返回 200。**自己的映射也会挡住自己的本体修改**，所以推送要排顺序，见 §5 |
| 删映射后再改本体 | 先删自己的映射，再做同样的破坏性替换：200；之后按新本体重建映射：200 |
| 本体版本 | 本体没有版本号和历史（只有审计时间）；语义模型有 `revisions` |
| Ossie 版本 | Ossie 没有 0.3.0 正式版（只有 `osi-0.1.1-rc1` 标签）；上游 main（`921c866`，2026-12-08）的三份 Schema 与 Gravitino 固定的 `3719487` 一致。Gravitino 内部也不统一：本体和映射用 0.3 写法，语义模型仍是 0.2 写法——带 `nonportable_extensions` 被拒（`property is not defined`），带 `custom_extensions` 通过 |
| 视图 | JDBC Catalog 不支持建逻辑视图（`Catalog does not support view operations`）；数据库里已有的视图也不在表清单里。所以 SQL 数据集无法作为 Gravitino 数据集来源 |
| 知识库 | `POST /kb-articles` 写 Markdown，`GET .../content` 读正文和 `revisionToken`，`?q=` 按标题、同义词和正文子串检索（中文可用）。文章在 Metalake 级，按 Domain 过滤。正文上限默认 1 MiB；只能读当前版本 |

## 3. 已确认决定

| 编号 | 决定 | 依据 |
|---|---|---|
| GV-01 | **边界按 §1 划分。** Gravitino 存表结构、材料和已发布语义；OntoFoundry 做界面和建模流程 | 用户：“语义的管理就都在那边，我们就是实现 UI 和建模流程，边界很清晰” |
| GV-02 | **Gravitino 是必需组件。** 随离线包部署，不保留无 Gravitino 的独立模式。连接、表同步、材料库只有一套，都在 Gravitino | 用户：“可以部署多一个 Java 服务”。两套模式并存会让每个功能都写两遍 |
| GV-03 | **不迁移已有空间。** 本版按全新安装交付，旧空间的连接、表快照、材料和本体都不搬到 Gravitino | 用户：“已有空间的数据要做一次迁移，这个不需要” |
| GV-04 | **平台不连业务库，看表走 Gravitino。** 去掉连接管理、表数据预览、指标试跑，以及 `get_object` / `resolve_entity` 从业务库取行。界面保留「表」页，经 Gravitino 浏览表和元数据，并可跳转到 Gravitino（§9.1）。没有样例行 | 用户 2026-12-08：“平台不连，但 UI 需要，并且需要链接 Gravitino 看表和元数据”。问「客户 C-1001 是谁」时，问数 MCP 只返回本体定义和文档实例，那一行由问数 Agent 用 DataAgent 的 Doris 工具查 |
| GV-05 | **只支持 Ossie 0.3 三文档，去掉 0.2 内嵌格式** | 不迁移旧数据（GV-03）后没有 0.2 存量；旧版 `sales.ossie.zip` 要先用上游工具转成 0.3 |
| GV-06 | **术语表首版就做，并在 OntoFoundry 里查看和编辑。** 术语和知识库文章的查看、编辑对齐 Gravitino 的业务语义层（§9.2）；建模 Agent 能读术语 | 用户 2026-12-08：“对齐 Gravitino 的语义模型，增加术语等编辑、查看功能”。例：业务方在 OntoFoundry 录入「净销售额 = 含税销售额 − 退款」，写进 Gravitino；建模 Agent 建指标时读到它 |
| GV-07 | **Gravitino 调用用一个服务账号**，权限在 OntoFoundry 一侧判断 | Gravitino 侧逐用户鉴权要先有统一身份认证 |
| GV-08 | **不把 Gravitino 中别人对本体的修改合回。** 检测到外部修改时暂停推送，空间管理员确认后覆盖 | OntoFoundry 是本空间本体的唯一写入方；要从 Gravitino 拿变更走显式导入 |
| GV-09 | **去掉 SQL 数据集。** 数据集只能来自表（`source_kind` 只剩 `table`） | 用户 2026-12-08 选择去掉而不是“保留但不推送”。Gravitino 的 JDBC Catalog 建不了视图，库里的视图也不在表清单里。例：`select … from orders where channel = 'B2B'` 要由数据团队落成表 `mart.orders_b2b` 后再建数据集 |
| GV-10 | **问数读最近一个已同步版本** | 发布 V8 时 Gravitino 故障，问数继续按 V7 回答，同步完成后切到 V8。问数和 Gravitino 读者口径一致 |
| GV-11 | **保留核心模型，加 Ossie 0.3 转换器**，固定上游 `3719487` | 见 §12 |

## 4. 一个工作空间对应什么

一个工作空间对应 Gravitino 中的以下几样东西：

- 一个 Ontology（Metalake 级），名称取空间英文标识；
- 一个 Semantic Model；
- 这个模型下的一个 Mapping；
- 一个 Domain：本空间的材料文章都挂在它下面。

Semantic Model 放在空间设置里指定的 `catalog.schema` 下。它的数据集可以引用其他 schema 的表（已实测）。Gravitino 要求语义模型至少有一个数据集：空间还没有数据集时只推送本体；已有的模型后来失去全部数据集时，删除远端的映射和模型。

**表来源改用三段式名称。** 数据集的 `connection_id` + `schema_name` 改为 `catalog_name` + `schema_name` + `table_name`，Metalake 放在空间配置里。两个 Catalog 都有 `mart.orders` 时，靠 Catalog 名区分。

**数据集只能来自表**（GV-09）。SQL 数据集（`source_kind: query`）去掉：Gravitino 不支持视图（§2），这类数据集无法推送。建模 MCP 写入 SQL 来源时直接拒绝，提示请数据团队先落成表。

### 4.1 核心模型与 Ossie 的对应

| 核心模型元素 | 推送到 Gravitino | 只留在 OntoFoundry |
|---|---|---|
| 对象类型、属性、值类型、关系 | Ontology 的 concept 和 relationship | 元素 UUID、中文显示名、证据 |
| 规则 | Ontology 的 `requires`（能表达的部分） | 表达不了的写进推送报告 |
| 数据集、指标 | Semantic Model 的 datasets 和 metrics | — |
| 映射 | Mapping 的 concept_mappings | — |
| 动作定义 | — | 全部（Ossie 尚无动作，`apache/ossie#106` 未合入） |
| 文档实例 | — | 全部 |

中文显示名和元素 UUID 写进 Gravitino 平台扩展字段：Ontology 用 `annotations.gravitino_properties`，Mapping 用 `nonportable_extensions`。这样别人在 Gravitino 中看得到名字，以后我们读回时也能按 UUID 对上元素。动作和文档实例不进 Gravitino，问数仍从我们这里读（§6）。

还有几类内容不能直接一一对应：继承与成员条件、命名值类型的约束、规则名、桥表复合键的列顺序、比例指标的分子分母、快照列。处理办法是沿用现有 Ossie 导出的转换规则（`adapters/ossie/exporter.py`、`export_metrics.py`），表达不了的部分写进扩展字段。发布预览逐项列出“推送到 Gravitino 时会丢失的语义”。比如“按日人均余额”依赖快照列，Gravitino 侧的读者看到的只是普通表达式，预览中要提示这一点。

核心模型本身不变，Gravitino 的 Metalake、Catalog、revision 都不进入 `CoreDraft`。

## 5. 发布推送

发布照旧：会话草稿经检查、三方合并后，生成不可变版本 `Vn`。生成后由同步任务推送到 Gravitino，确认成功后，`Vn` 才算“已同步”。

### 5.1 同步任务

- **每个工作空间一个同步任务，串行执行。** 任务只推“本空间最新的已发布版本”。例如 V7 还没推完时又发布了 V8，V7 不再单独推送，下一轮直接推 V8。这样不会出现重试 V7 时覆盖 V8 的情况。
- **每一轮先读回再写。** 先读 Gravitino 中本空间的本体、语义模型和映射，规范化后与目标版本编译的结果比较，已经一致的步骤跳过。写入请求成功了但响应丢失时，重试读回就会发现已写入，不会重复写，也不会拿旧的 `expectedRevision` 去写。
- **写入顺序：**
  1. 删除自己的映射（已实测：删掉以后，本体和模型可以做任意改动）；
  2. 替换语义模型，`expectedRevision` 取刚读回的值；
  3. 替换本体；
  4. 按新版重建映射；
  5. 读回三个对象，与目标一致时记 `Vn` 已同步。
- **外部映射挡住删除。** 第 3 步收到 `OntologyInUseException` 时，说明其他团队的映射引用了要删的内容。这时改为写入“旧版 ∪ 新版”：同名概念取新版，只在旧版里有的保留。然后照常重建映射，记 `Vn` 为“已同步，N 项删除被外部映射阻挡”，并列出 Gravitino 返回的映射名和路径。外部引用迁走后，下一轮自动删除。如果是同名概念的标识方式改了（比如 `Customer` 的标识从 `id` 改为 `(tenant, id)`），并集写不进去，记为同步失败，提示先让外部团队改映射。
- **外部修改：** 读回时，如果 Gravitino 中的本体与上次推送的摘要不一致，说明有人在 Gravitino 里直接改过。此时暂停推送，版本页提示外部修改，由空间管理员确认后覆盖（GV-08）。
- **推送过程中的中间状态：** 第 1 步到第 4 步之间，Gravitino 的读者可能看到没有映射、或者模型新而本体旧的状态。整个过程通常是几秒。首版接受这一点，并在部署说明里写明：以“已同步”标记为准。

### 5.2 问数读哪个版本

问数 MCP 读本空间**最近一个已同步的版本**，而不是最近一个已发布的版本（GV-10）。这样问数和 Gravitino 读者看到的是同一版口径。Gravitino 故障时，问数继续用上一个已同步版本，不受影响；新版本等同步恢复后才对问数生效。

### 5.3 记录

`gravitino_sync_state`：每个空间一行，记录目标版本、最后确认已同步的版本、上次推送内容的摘要、语义模型 revision、被阻挡的删除和最近错误。它属于集成状态，不是业务语义；删掉的话，就无法判断“已同步”，也无法检测外部修改。

推送用一个部署时配置的服务账号；权限由 OntoFoundry 自己的空间权限决定，不逐用户透传（GV-07）。

## 6. 读取路径

| 谁 | 读什么 | 从哪里读 |
|---|---|---|
| 建模 MCP `list_tables` / `describe_tables` | 表、列、类型、注释、主键 | Gravitino 表接口（空间设置里的 Catalog 范围），带短时缓存 |
| 建模 MCP `read_material` | 材料正文，带行号 | Gravitino 知识库文章 `content`。证据记录 `(文章名, revisionToken, 行号)`，文章之后改过时，证据旁提示“原文已更新” |
| 建模 MCP `read_material` | 术语：定义、同义词、上下位与相关术语、绑定的表和列 | Gravitino 术语表，按本空间 Domain 过滤，按名称和同义词匹配（`match`）。证据记录 `(术语名, version)` |
| 写入检查（列存在、类型） | 表结构 | 同上 |
| 表结构变化影响 | 已发布版本引用的列是否还在、类型是否兼容 | 读 Gravitino 当前表结构对比。不再存元数据快照，所以只能报“缺列”和“类型不兼容”，不再显示“旧类型 → 新类型” |
| 问数 MCP（`search_ontology`、`get_ontology`、`get_object`、`resolve_entity`） | 本体定义、动作、文档实例 | OntoFoundry 最近一个已同步版本（§5.2） |
| 其他团队、Spark/Trino、Gravitino MCP | 已发布的本体、语义模型、映射 | Gravitino |

材料上传：建模对话的加号上传 Markdown 或文本，直接写成 Gravitino 知识库文章，挂在本空间的 Domain 下（MM-08 的入口不变，存储换掉）。「术语与文章」页列出本空间 Domain 下的文章和术语（§9.2）。

**材料按空间隔离。** 知识库文章在 Metalake 级，服务账号能读到所有空间的文章。因此列表、检索都带 `domain` 过滤；`read_material`、附件和证据校验按文章名读取时，先检查文章属于本空间 Domain，否则按不存在处理。这样「星港销售」不会凭文章名读到「星港财务」的材料。证据记录不可变的文章名、`revisionToken`、行范围和原文摘录。

## 7. 删除的部分

| 删除 | 现有代码（示例） | 由谁替代 |
|---|---|---|
| 连接管理、连接池、密码托管 | `services/connections.py`、`readonly.py`、`api/connections.py` | Gravitino Catalog 及其 Web 界面；表浏览见 §9.1 |
| 表同步与元数据快照 | `metadata_sync.py`、`metadata_catalog.py`、`MetadataSnapshotRecord` | 直接读 Gravitino 表接口 |
| 本地材料库 | `material_store.py`、`material_source.py`、`api/materials.py` | Gravitino 知识库文章和术语（§9.2） |
| 表数据预览、指标试跑 | `table_preview.py`、`metric_preview.py` | 无（GV-04） |
| 按业务库取实例和邻域 | `instance_plan.py`、`source_rows.py`、`instance_query.py:242-261` 的邻域查询，以及 `get_object` / `resolve_entity` 的取数部分 | 问数 Agent 通过 DataAgent 已有的数据源查数（GV-04） |
| SQL 数据集及其探测与预览 | `source_kind: query`、`dataset_validation.py:25-75` | 无（GV-09）：数据团队先落成表 |
| 本地材料的其他读者 | 证据校验 `materials_lookup.py`、原生包导出 `exports.py:163`、导入记录 `imports.py:215`，以及 `db_models.py:231,339` 的材料外键 | 改读知识库文章；外键随材料表删除 |
| Ossie 0.2 内嵌格式的导入导出 | `adapters/ossie/` 的 0.2 路径 | 0.3 三文档，与 Gravitino 读写同一套编译器（GV-05） |

新增的是 Gravitino 客户端、推送、一张同步表，以及表浏览、术语和文章界面（§9）；删掉的是连接、表同步、材料库和取数链路。

## 8. 部署

- `compose.yaml` 和离线包用的 `scripts/offline-compose.yaml` 都增加 `apache/gravitino:2.0.0`。它的元数据库用我们已有的 Postgres（初始化脚本单独建一个库），不用内置 H2；后端启动前等待 Gravitino 就绪（健康检查）。
- 离线包带上 Gravitino 镜像和 JDBC 驱动：Doris 用的 MySQL 驱动、PostgreSQL 驱动。
- 空间设置新增 Metalake、Catalog 范围、语义模型所在的 `catalog.schema`。
- 服务账号放在部署配置里，不进数据库。

## 9. 业务语义界面

Gravitino 2.0 没有业务语义层的界面（§1），这部分由 OntoFoundry 提供。全部经 Gravitino 接口读写，按本空间 Domain 隔离，用服务账号调用、按 OntoFoundry 空间权限放行（GV-07）：查看权限能看，编辑权限能改。

### 9.1 表（GV-04）

- 「表」页按 Catalog → Schema → 表 → 列浏览空间设置里 Catalog 范围内的表：列名、类型、注释、主键，以及 Gravitino 的统计信息。
- 每张表标出被本空间哪些数据集引用；列上显示已绑定的术语。
- 每张表带「在 Gravitino 中打开」链接，Gravitino 地址取部署配置。具体跳转路径在 PR 1 按 2.0.0 的 Web 界面核实。
- 没有样例行：Gravitino 不提供数据行，平台也不连业务库。
- 数据源连接在 Gravitino 中配置，OntoFoundry 不提供连接管理。

### 9.2 术语和知识库文章（GV-06）

原「材料」页改为「术语与文章」，两组内容都存在 Gravitino：

| 对象 | 查看 | 编辑 |
|---|---|---|
| 术语 | 列表（按名称、同义词检索，按状态筛选）；详情含定义、同义词、状态、上下位与相关术语、链接、绑定的表/列和指标、修订历史 | 新建、改定义和同义词、改状态（草稿 / 已批准 / 已废弃）、设上下位和相关术语、绑定到表或列、删除 |
| 知识库文章 | 列表（按 `q` 检索）、正文、绑定的术语 | 新建、上传 Markdown 或文本、编辑正文、删除；正文超过 1 MiB 拒绝 |

- 建模对话的加号上传照旧写成文章（MM-08）。
- 建模 Agent 通过 `read_material` 读取文章和术语（§6）；首版不让 Agent 写术语。
- 术语绑定到指标：发布推送后，指标在 Gravitino 语义模型里才存在，所以在已同步的版本上才能绑定；替换语义模型后这些绑定是否保留，在 PR 4 用真实 Gravitino 验证；不保留时，推送任务按指标名重新绑定。
- 首版不做 Gravitino 的术语发布审批（`SUBMITTED` / `REJECTED` 流程）和 Domain 管理；每个空间的 Domain 在空间设置里建好后不再改动。

## 10. 风险

| 风险 | 缓解 |
|---|---|
| Gravitino 的 Ontology 和 Mapping 是实验接口，Ossie 仍是 `0.3.0.dev0` | Gravitino 调用都放在 `integrations/gravitino/` 一个模块；版本固定在 `2.0.0`，升级时先跑推送集成测试 |
| 知识库只能读当前正文，证据行号会随文章修改漂移 | 证据带 `revisionToken`，对不上时提示“原文已更新”，不静默跳错行 |
| 知识库正文上限 1 MiB | 上传时超限直接拒绝，提示拆分；现有大材料按章节拆分上传 |
| 部署多一个 JVM 服务（约 500 MiB） | 用户已接受（GV-02）；元数据库复用已有 Postgres |
| 镜像不带 JDBC 驱动 | 离线包带驱动，部署说明写明路径 |

## 11. 修订的既有决定

| 文档 | 修订 |
|---|---|
| [草稿直写与建模 MCP（12-01）](2026-12-01-modeling-mcp.md) | MM-08 材料存储改为 Gravitino 知识库；MM-09 `list_tables` 改读 Gravitino；其他不变 |
| [数据源连接池（11-06）](2026-11-06-source-connection-pool.md)、[表结构变化影响（10-22）](2026-10-22-schema-change-impact.md) | 连接池删除；结构变化改为按需对比，不存快照 |
| [核心模型与格式适配器（10-14）](2026-10-14-core-model-and-format-adapters.md) §5–§7、[Ossie 兼容说明](../concepts/ossie-compatibility.md) | Ossie 适配器改为 0.3 三文档，去掉 0.2 |
| [Ossie 上游跟进待办（10-20）](../plans/2026-10-20-ossie-upstream-alignment-todo.md) | 由本文取代 |

## 12. 与 Ossie 0.3 对齐（GV-11）

核心模型不是完整的 Ossie：它按元素增量建模，比 Ossie 多出一部分，也少一部分。

**能否直接用 Ossie 0.3 取代核心模型？不能。** 这一结论来自 Gemini 4 Neon 2026-12-08 的逐元素对照调研，依据已抽查核实：

- **规范还不能用于生产。** 0.3.0.dev0 尚未发布，规范写明“Schema is mutable; do not depend on this version in production”（`core-spec/spec.md:880`）。
- **Ossie 按名称引用，没有稳定 ID。** 改名要跨三份文档重写所有引用的名称和表达式；按元素的变更记录、级联撤销和三方合并（`services/merge.py:32` 按 `id` 合并列表）都没有依托。
- **Ossie 只接受完整的发布态。** `verbalizes` 必填、映射必须带标识表达式，而草稿需要允许“未选键”这类未完成状态（MM-02）。
- **扩展字段承载不了核心语义。** 动作、证据、文档实例、快照列都只能放进扩展字段，而规范规定扩展“MUST NOT”承载核心语义，消费者“MAY ignore”（`spec.md:569-583`）。
- **替换后转换层也省不掉。** Gravitino 的语义模型仍是 0.2 写法，并且拒绝查询来源（`semantic-models.yaml:674`），所以换掉核心模型之后，转换层依然要保留。

如果要让核心模型成为 Ossie 的严格超集，就要支持多父继承、多元角色和嵌套映射，估计改动 8,000～12,000 行，还会打破 MM-17 的扁平写入契约。在本空间只由我们写入（GV-08）的前提下，这样做收益很低。

| 方向 | 差异 | 影响 |
|---|---|---|
| 我们 → Ossie（推送） | 动作、文档实例、证据、快照列语义、比例指标的分子分母 | Gravitino 读者看到的语义比问数少；动作和文档实例由问数 MCP 提供，其余在发布预览中列出 |
| Ossie → 我们（导入） | [核心模型与格式适配器](2026-10-14-core-model-and-format-adapters.md)“首版不承载的 Ossie 能力”表中的约 13 类，例如多父继承、多元关系、文档级规则、多层映射、跨数据集指标、字段的 dimension/datatype | 只影响导入别人写的本体。按 GV-08，本空间的本体只由我们写入，所以平时推送不受影响 |

推荐：

1. **推送方向补齐 Gravitino 读者用得到的部分。** 字段 `datatype` 由列类型推导；快照列输出为时间维度（`dimension.is_time`）。其余差异照现有规则报告。
2. **导入方向不扩核心模型。** 首版导入别人写的本体时，照现有转换报告列出不承载的部分。等真有团队需要在 OntoFoundry 里接着编辑外部本体时，再按出现的构造逐个补上。
3. **对齐目标固定为上游 `3719487`（`0.3.0.dev0`）。** 语义模型按 Gravitino 2.0.0 实际接受的写法输出 `custom_extensions`。Ossie 发布 0.3.0 正式版、或 Gravitino 升级语义模型写法后，只调整适配器。
