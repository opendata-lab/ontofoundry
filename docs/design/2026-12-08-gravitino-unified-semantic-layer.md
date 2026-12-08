# 基于 Apache Gravitino 2.0 的企业统一语义层与新版 Ossie 适配架构设计

日期：2026-12-08。状态：草案待审。适用基线：`v0.7.0`（`94cff45`）。

来源：Apache Gravitino `2.0.0` 于 2026-12-07 正式发布，在原有湖仓统一元数据目录之上新增了完整的业务语义层（Domains、Business Glossary、Knowledge Base Articles、Semantic Models、Ontologies & Mappings）与 MCP Server，并同样以 Apache Ossie 为语义与本体交换标准。本文从企业统一语义层的整体架构出发，重新审视 OntoFoundry 与 Apache Gravitino 2.0 的边界与分工，给出“双平面分层共生”目标架构、新版 Apache Ossie 三文档适配方案，以及面向 DataAgent 的统一语义调用路径。

本文同时承接并升级[Ossie 上游结构跟进待办](../plans/2026-10-20-ossie-upstream-alignment-todo.md)，实施步骤与分期验收见[实施计划](../plans/2026-12-08-gravitino-unified-semantic-layer-plan.md)。

---

## 1. 背景与核心问题

经过 `v0.7.0` 架构简化（[草稿直写与会话级建模 MCP](2026-12-01-modeling-mcp.md)），OntoFoundry 已经具备清晰的建模与消费闭环：面向建模的会话级草稿直写、6 读 2 写建模 MCP、实时完整性检查、未发布修改清单与级联撤销、三方合并发布、动作定义、文档实例，以及面向问数和外部智能体的个人令牌 MCP 网关（`/api/v1/mcp`）与 `submit_feedback` 纠偏回流。

但在企业级湖仓环境中，纯独立运行的 OntoFoundry 面临三个结构性瓶颈：

1. **底层元数据重复维护**：企业湖仓通常已有统一的元数据目录（如 Apache Gravitino）托管 Iceberg/Hive/JDBC/Paimon/Lance 表结构、业务域（Domains）、术语表（Glossary）与标签权限；OntoFoundry 另行直连业务库手工同步表结构，容易与湖仓资产脱节。
2. **企业级权限与多引擎治理重造代价高**：基于标签的访问控制（TBAC）、行列级权限过滤、全湖审计、跨引擎（Spark/Trino/Flink/Doris）元数据统一，并不适合在本体建模平台里从零重造。
3. **Ossie 版本滞后导致生态不互通**：OntoFoundry 当前的 Ossie 适配器仍停留在 `0.2.0.dev0`（上游提交 `88e0011`，2026-07-31），仅支持旧版内嵌 `ontology_mappings` JSON/ZIP；而 Apache Gravitino `2.0.0` 已直接支持新版分离式 Apache Ossie 三文档（Ontology / Semantic Model / Mapping）并开放 REST、SDK 与 MCP。

由此引出核心架构命题：**能否站在 Apache Gravitino 2.0 之上补齐本体建模与协同治理能力，将两者结合作为企业统一语义层提供给 DataAgent 和外部智能体调用？**

---

## 2. Apache Gravitino 2.0.0 能力与 Ossie 整合方式实测分析

基于 Apache Gravitino `v2.0.0`（发布日期 2026-12-07，追踪 Epic `#14984`、`#15255`）官方发布说明、设计文档及源码核查，其业务语义层与 Ossie 整合的真实状态如下：

### 2.1 Gravitino 2.0.0 的五层业务语义栈

| 层级 | Gravitino 2.0.0 实现 | 作用域与治理 | 官方状态 |
|---|---|---|---|
| **Domains** | 业务域嵌套分组，通过 Tag 向下继承，关联表、术语与知识库文章 | Metalake 级，受 RBAC/TBAC 治理 | 2.0 正式 |
| **Business Glossary** | 业务术语词典，支持同义词、`broader/narrower/related` 层级、草稿/发布状态，双向绑定表/列/指标 | Metalake 级 | 2.0 正式 |
| **Knowledge Base Articles** | Markdown/HTML 长文本说明，关联域、术语和物理资产 | Metalake 级 | 2.0 正式 |
| **Semantic Models** | 遵循 Apache Ossie 核心规范（datasets/fields/relationships/metrics/aiContext）；保留最多 100 个 Revision 及乐观锁 `expectedRevision`；提供延迟发布（deferred publication）扩展点 | `catalog.schema` 级；校验 `source` 表/视图存在性 | 2.0 正式（无 UI，无公开审批 API） |
| **Ontologies & Mappings** | `Ontology` 为共享业务词表，`OntologyMapping` 为绑定特定 Semantic Model 的映射；支持跨团队引用完整性保护（修改/删除本体破坏外部映射时返回 `409`） | Ontology 在 Metalake 级；Mapping 挂在 Semantic Model 下（1 模型对 1 本体至多 1 映射） | **Experimental**（无 UI、无版本历史、无草稿） |

### 2.2 Gravitino 2.0.0 整合 Apache Ossie 与底层存储实测（关键参考）

已在本地 Podman 实机启动 `apache/gravitino:2.0.0` + `apache/gravitino-mcp-server:2.0.0` + `postgres:16-alpine` 并完成全套语义层灌数与 Ossie 导入导出实测（三容器总内存仅约 **573 MB**，其中 Gravitino Server 约 482 MB、MCP Server 约 84 MB、PostgreSQL 约 7 MB），核实结果如下：

1. **技术栈与接口完备度**：
   - 服务端为 **Java 17 + Gradle + Jetty + Jersey + MyBatis**（为深度复用 Iceberg/Hive/Spark/Trino/Ranger 等 JVM 湖仓 SDK 与多 Catalog ClassLoader 隔离）；
   - `web-v2` 为 **Next.js 14 + React 18 + Ant Design 5**，仅包含 Catalogs、Compliance（Tags/Policies）、Jobs、Access 四个模块，**未实现 Domains / Glossary / KB Articles / Semantic Models / Ontologies / Mappings 页面**；
   - `docs/open-api/` 提供全套标准 REST OpenAPI 规范；官方 `client-python`（`v2.0.0`）已覆盖 Catalog / Domain / Semantic Model / Ontology，但**尚未封装 Glossary（`terms`）与 KB Articles（`kb-articles`）**。
2. **内部元数据库表结构（`schema-2.0.0`）**：
   - **完整关系化拆表**：物理目录（`metalake_meta` / `catalog_meta` / `schema_meta` / `table_meta` / `table_column_version_info`）、业务域（`domain_meta` / `domain_rel` / `domain_member_rel`，物理表经 `backing_tag` 走 `tag_relation_meta` 自动继承）、业务术语（`glossary_term_meta` / `glossary_term_revision_*` / `glossary_term_synonym` 含规范化 `synonym_key` 索引 / `glossary_term_rel` / `glossary_term_binding`）、知识库文章（`kb_article_meta` / `kb_article_relation_meta`）；
   - **混合块存储（Semantic Model）**：`semantic_model_version_info` 将 `datasets`/`relationships`/`metrics`/`ai_context`/`custom_extensions` 按块存为 JSON CLOB，同时抽了 `semantic_model_metric_meta`（稳定 `metric_id` 供术语绑定）与 `semantic_model_source_rel`（反查物理表依赖）；
   - **整文档 JSON 存储（Ontology & Mapping）**：`ontology_version_info.definition` 与 `ontology_mapping_version_info.definition` 直接将整份 Ossie 定义存为单条 `MEDIUMTEXT` JSON，未拆对象/属性/关系表；仅在 `ontology_mapping_meta` 冗余索引 `ontology_id` 以支持反查与 `409` 删除拦截。
3. **三文档分离与归属分层**：
   - `Ontology` 放在 Metalake 级（全湖共享、独立鉴权对象 `ONTOLOGY`），不含物理表名；
   - `SemanticModel` 放在 `catalog.schema` 级，承载数据集、关系与指标；
   - `OntologyMapping` 作为 `SemanticModel` 的子对象，用稳定 ID 引用 Ontology（导出时回填当前名称，避免改名断链）；
   - 实测校验：`0.3.0.dev0` 的 `link_mappings` 严格校验关系元数深度——二元关系必须两层嵌套（第 1 层 `object_mapping` 映射主体，第 2 层 `children[]` 声明 `relationship` 与客体映射）。
4. **上游 Pin 与版本错位现实（重要！）**：
   - **Ontology & Mapping** 固定在上游 `3719487`（2026-11-20，`0.3.0.dev0`），支持 YAML/JSON 导入导出；Ontology 的平台扩展写入 `annotations.gravitino_properties`，Mapping 的平台扩展写入 `nonportable_extensions` 的 `GRAVITINO_PROPERTIES` 条目；
   - **Semantic Model** 在 `v2.0.0` 中仍停留在 `1ea545c`（2026-10-04，`0.2.0.dev0`），扩展字段名为 `custom_extensions`（尚未升级为 `0.3.0.dev0` 的 `nonportable_extensions`）；
   - 两者均把导入文档的 `version` 存入 `ossie-version` 属性，**导入时只校验非空字符串，不硬拒绝临近开发版本**。
5. **存储与更新模式**：
   - 修改接口 `alter_ontology` 仅支持 `rename`、`updateComment`、`setProperty`、`removeProperty` 和**整份覆盖的 `replaceDefinition`**；
   - 显式拒绝导入旧版内嵌 `ontology_mappings`（因内嵌模型不指定目标 `catalog.schema` 且上游已弃用）。
6. **MCP Server 现状**：
   - 实测 `apache/gravitino-mcp-server:2.0.0` 共暴露 **102 个工具**（覆盖 `domain`、`glossary`、`kb_article`、`semantic_model`、`ontology` 等），支持按对象类型 Tag 过滤及调用审计；
   - 工具形态偏**元数据 CRUD**（包含直接 `create`/`alter`/`drop`，且 `--include-tool-tags` 无法产生纯只读工具集），缺少面向问数 Agent 的跨空间语义全文检索、实体 1–2 跳子图聚合、实体实例查询与“发现口径争议 → 回流审阅”的反馈机制。

### 2.3 Gravitino 2.0.0 明确不做的范围（与 OntoFoundry 互补边界）

对照 Gravitino `v2.0.0` 官方设计文档的 Non-Goals 与源码：

- **不做建模与语义 Web UI**：`web-v2` 不提供 Semantic Model 和 Ontology 的目录、图谱、编辑器与审阅流程。
- **不做元素级增量建模与多人协同分支**：Ontology 没有草稿、没有版本历史、没有元素稳定 UUID、没有三方合并与逐条撤销；Semantic Model 虽有 Revision，但无公开审批流、无 Diff 计算、无变更影响分析，且 Mapping 不随 Model Revision 绑定。
- **不做 AI 辅助抽取与证据追溯**：没有从业务制度文档（Markdown/文本）与库表结构联合抽取、实时完整性校验、按材料行号追溯证据的建模引擎。
- **不做文档实例事实、业务动作定义与实例级查询**：不存 `material_objects` / `material_links`，不承载动作定义（`actions`），也不执行数据查询或实体解析（`resolve_entity` / `get_object`）。

---

## 3. 架构决策：为什么采用“双平面分层共生”而非“强耦合寄生”

面对 Gravitino 2.0.0，有三种可能的架构方向：

| 方案 | 架构方式 | 核心利弊 | 结论 |
|---|---|---|---|
| **A. 独立闭环（现状）** | OntoFoundry 独立登记库表、独立建模、独立发布与 MCP | 轻量、可控，但在湖仓企业存在元数据割裂、难复用 TBAC/Glossary/KB | 保留为 **Standalone 轻量模式** |
| **B. 强耦合寄生** | 废掉 `core-1` 草稿存储，前端与建模 Agent 直接读写 Gravitino API；DataAgent 直连 Gravitino 原生 MCP | 丧失元素级 UUID、多会话草稿、逐条撤销、三方合并、材料行号证据、文档实例与动作定义；强绑重型 JVM 湖仓底座；Gravitino `experimental` API 与 `0.2`/`0.3` 错位直接冲击主干 | **否决** |
| **C. 双平面分层共生** | **建模平面**保留 OntoFoundry（`core-1` + 建模 MCP + 协同审阅）；**元数据底座与权威发布平面**可选对接 Gravitino 2.0；**消费平面**统一服务 DataAgent 与外部 Agent | 既不重复造湖仓目录与权限轮子，又不牺牲 AI 增量建模、协同审阅、轻量独立部署与 Agent 消费体验；中间以标准 **Apache Ossie 三文档** 解耦 | **推荐目标架构** |

### 3.1 目标架构全景图（双平面分层共生）

```mermaid
flowchart TB
    subgraph Gravitino["企业元数据与治理底座 · Apache Gravitino 2.0（可选接入）"]
        G_CAT["多湖仓物理 Catalog / 表 / 视图 / 列"]
        G_KNOW["Domains / Business Glossary / KB Articles"]
        G_REG["权威发布注册中心：Ossie Ontology + Semantic Models + Mappings"]
        G_AUTH["统一安全治理：RBAC / TBAC / 审计"]
    end

    subgraph Authoring["智能本体建模与协同工作台 · OntoFoundry（建模平面）"]
        OF_MAT["业务材料库（制度文档 / 同步的术语与知识库文章）"]
        OF_TBL["物理表登记（直连只读库 或 同步自 Gravitino Catalog）"]
        OF_MCP["会话级建模 MCP（6 读 2 写，直写草稿 + 实时检查）"]
        OF_CORE["core-1 元素级引擎（独立草稿 / 未发布修改与撤销 / 三方合并 / 不可变版本）"]
        OF_EXT["扩展语义资产：文档实例事实 / 动作定义 / 实例只读查询"]
        OF_OSSIE["Apache Ossie 0.3 三文档编译器（含 Gravitino 2.0 兼容 Profile）"]
        OF_MAT --> OF_MCP
        OF_TBL --> OF_MCP
        OF_MCP <--> OF_CORE
        OF_CORE --> OF_EXT
        OF_CORE --> OF_OSSIE
    end

    subgraph Serving["企业统一语义消费层（面向 Agent / BI / 应用）"]
        GW["Unified Semantic MCP Gateway（/api/v1/mcp）\n跨空间检索 · 子图精读 · 融合术语/KB · 版本标识 · 纠偏反馈"]
    end

    G_CAT -->|"1. 同步表结构/列/三段式来源"| OF_TBL
    G_KNOW -->|"1. 同步域/术语/知识库作建模材料"| OF_MAT
    OF_OSSIE -->|"2. 发布审批后，经影响预检推送三文档"| G_REG
    G_REG -->|"3. 权威语义与血缘"| GW
    G_KNOW -->|"3. 术语词典与长文说明"| GW
    G_AUTH -->|"3. 权限与可见性过滤"| GW
    OF_CORE -->|"3. 已发布本体 / 指标 / 映射"| GW
    OF_EXT -->|"3. 文档事实 / 动作定义 / 实体解析"| GW
    GW -->|"4. 统一语义协议"| DA["DataAgent / Claude Code / ZCode / 应用"]
    DA -.->|"5. submit_feedback 口径纠偏回流"| OF_CORE
```

### 3.2 整合方式选型：应用级整合 + 薄 REST 客户端

| 整合方式 | 做法 | 评估 | 结论 |
|---|---|---|---|
| **代码级整合** | Fork Gravitino 源码改造或尝试合库开发 | Java 17 (Gradle/Jetty/MyBatis) 与 Python 3.13 (FastAPI) 异构；Gravitino 演进极快（1.3 → 2.0 逾 1,300 commits），Fork 维护与跟进升级成本不可控 | **否决** |
| **纯官方 Python SDK** | 直接依赖 `apache-gravitino` Python 包封装全部交互 | `v2.0.0` `client-python` 缺少 Business Glossary 与 KB Articles 封装；同步客户端与 FastAPI 异步栈及逐请求 OAuth Token 透传不契合 | **不单靠** |
| **应用级整合 + 薄 REST 客户端** | 官方 `apache/gravitino:2.0.0` 镜像零修改源码随 Compose/K8s 编排部署；OntoFoundry 后端通过 `integrations/gravitino/` 薄 `httpx` 异步客户端直调 Gravitino OpenAPI REST | 零侵入上游源码、随时平滑升级镜像；一套薄客户端覆盖全部 8 类接口（含 Glossary / KB / Ossie YAML）；天然支持逐请求透传调用者 OAuth/Bearer 凭据；前端统一收口在 OntoFoundry（React + Ant Design 5） | **采用** |

### 3.3 职责大减法：基于 Gravitino 2.0 的产品瘦身路线

鉴于实测单容器 `apache/gravitino:2.0.0` 仅占约 **482 MB** 内存（可直接编排进 `compose.yaml`），且 Gravitino 2.0 已完整实现物理 Catalog、Domains、Business Glossary、KB Articles 的关系化存储与治理，OntoFoundry 可以借此做彻底的**职责瘦身**，不再重复造轮子：

| 能力模块 | 传统自建方式 | 瘦身后分工（以 Gravitino 2.0 为标配底座） | 需确认的取舍 |
|---|---|---|---|
| **业务术语（Glossary）& 业务域（Domains）** | 零散存在对象/指标 `synonyms` 或待自建 | **全交 Gravitino 存储与治理**；OntoFoundry 仅提供薄前端浏览/维护透传界面，不自建存储表 | 已明确不自建 |
| **数据源连接 & 表结构同步** | 自建多库连接池、密码托管、方言表扫描器与表管理页 | **交由 Gravitino Catalog 统一托管**；OntoFoundry 不再重复维护库表连接与同步器（见 `GS-10`） | `GS-10`（是否收敛/淘汰 Standalone 直连模式）<br/>`GS-11`（指标预览与直查实例归属下游查询平台） |
| **文档库 & 建模材料上传** | 自建 `material_store` 本地文件存储与独立文档管理页 | **存储层交给 Gravitino KB Articles，保留极薄上传入口**：因 Gravitino 2.0 无 KB 上传 UI，建模对话保留“上传 Markdown → 直写 Gravitino `kb-articles`”入口，证据改为引用 `(kb_article_name, revision, line_range)`；外部 Ossie 文件保持一次性导入弹窗（见 `GS-12`） | `GS-12`（砍本地文档库，上传直写 Gravitino KB） |
| **OntoFoundry 核心聚焦** | 全栈大而全 | 专注 Gravitino 明确不做的 3 件事：**① AI + 可视化本体建模工作台**（图谱、会话草稿、修改清单、级联撤销、三方合并）；**② Ossie 编译器与 Gravitino 发布同步**；**③ 面向 DataAgent 的统一语义 MCP 网关与反馈闭环** | 核心护城河不变 |

> 在 `GS-10` 评审拍板前，设计同时保留 **Gravitino 标配瘦身模式（推荐目标）** 与 **Standalone 过渡兼容** 的演进路径：P1（新版 Ossie 三文档适配）完全独立无前置阻塞；P2 按 `GS-10`–`GS-12` 决定执行对应瘦身或双模式交付。

---

## 4. 核心模型边界与产品原则核查

严格遵守项目核心原则（`AGENTS.md`）：

- **核心模型 `core-1` 不加 Gravitino 私有概念**：Metalake、Catalog、Tag 策略、Gravitino Revision 号、Ossie 文件拆分方式属于**集成与交换细节**，不进入 `CoreDraft` 业务语义模型。
- **新增集成元数据表（仅存在于平台集成层，非 `core-1` 字段）**：
  - `gravitino_workspace_bindings`（空间与 Gravitino Metalake/Ontology/目标 Catalog.Schema 的绑定配置）与 `gravitino_sync_records`（OntoFoundry 发布版本 `version_id` 与 Gravitino 目标对象/Revision 的同步回执）。
  - **来源**：Gravitino 2.0 集成需求（自创集成配置，非业务语义）。
  - **删掉会失去什么**：失去空间与外部 Gravitino 实例的自动同步目标定位、同步状态追溯与 `409`/乐观锁冲突重试上下文。
  - **已有结构能否表达**：现有 `ConnectionRecord` 只表达直连数据库 JDBC/驱动信息，无法表达 Metalake、目标 Ontology 名和发布同步回执；因此独立建集成表，不影响未启用 Gravitino 的空间。
- **数据集物理来源定位兼容三段式**：现有 `Dataset` 已有 `schema_name`、`table_name` 与连接标识；接入 Gravitino Catalog 时，通过连接元数据记录 `catalog_name`（导出为 Ossie `source: "<catalog>.<schema>.<table>"`），不强迫修改普通只读库数据集的业务语义字段。

---

## 5. 第一期设计：新版 Apache Ossie 三文档适配与 Gravitino 互通

本节直接取代[原 Ossie 上游跟进待办](../plans/2026-10-20-ossie-upstream-alignment-todo.md)中的暂缓状态，作为整个统一语义层架构**最优先、零外部依赖的基石**。

### 5.1 上游 Pin 策略（参考 Gravitino 2.0）

- **固定目标提交**：对齐上游 Apache Ossie `0.3.0.dev0`（以 Gravitino 2.0.0 相同的 `3719487` 或实施开工当日验证通过的 `main` 提交为准，核查显示截至 2026-12-08，`core-spec/ossie-schema.json`、`ontology/ontology.json`、`ontology/mapping.json` 三份 Schema 与 `3719487` 结构一致）。
- **三份内置官方 Schema**：在 `apps/api/src/ontofoundry_api/adapters/ossie/assets/vendor/apache-ossie/` 下完整内置：
  1. `core-spec/ossie-schema.json`（替代旧 `osi-schema.json`）
  2. `ontology/ontology.json`
  3. `ontology/mapping.json`
  同时保留 `0.2.0.dev0` 的兼容读取校验逻辑，确保历史导出包可继续无障碍导入。
- **版本字段宽容度（借鉴 Gravitino）**：导入时不再硬编码 `value.get("version") != "0.2.0.dev0"`，改为校验 `version` 为非空字符串，再按文档结构（是否含 `ontology` / `datasets` / `concept_mappings` 及是否含 `custom_extensions` 或 `nonportable_extensions`）路由到对应版本校验器与转换器，把原始版本记入转换报告。

### 5.2 JSON 与 YAML 双格式支持

- 导入同时支持 `.json`、`.yaml`、`.yml` 以及包含多份文档的 `.zip` 交换包（使用安全加载 `yaml.safe_load`，禁止任意标签反序列化，并构造行号定位器以复用现有转换报告的 `locator` 与 `original` 摘要）。
- 导出支持选择 `json` 或 `yaml`（Gravitino 2.0 文档与 CLI 普遍使用 YAML，API 两者皆可）。

### 5.3 三文档导入与引用解析

支持四种输入形态，统一进入现有的**草稿写入管线（MM-01 / MM-12）**并生成转换报告：

| 输入形态 | 识别特征 | 处理规则 |
|---|---|---|
| **旧版内嵌单文档（`0.2.0.dev0`）** | 顶层含 `ontology` 与内嵌 `ontology_mappings[].semantic_model` | 保留完整兼容导入；内嵌 `semantic_model` 缺 `version` 时自动规范化并记入报告 |
| **新版内嵌单文档（`0.3.0.dev0`）** | 顶层含 `ontology` 且内嵌 `semantic_model` 带 `version` 及 `nonportable_extensions` | 兼容导入，并在报告中提示上游已弃用内嵌映射，建议导出为三文档 |
| **三文档组合包（ZIP 或多文件）** | 同时含 Ontology（`ontology`）、Semantic Model（`datasets`）、Mapping（`ontology_ref` + `semantic_model_ref` + `concept_mappings`） | 按 `ontology_ref.name` 与 `semantic_model_ref.name` 解析依赖顺序（Ontology → Semantic Model → Mapping）；缺依赖项不崩溃，逐条写进转换报告 |
| **单类独立文档** | 仅 Ontology、仅 Semantic Model、或仅 Mapping（依赖当前草稿已有定义） | 仅 Ontology 只导入概念/属性/关系/规则；仅 Semantic Model 按决定 `GS-01` 处理；仅 Mapping 按草稿中已有概念和数据集匹配，缺失引用记入报告 |

### 5.4 导出形态与 Gravitino 2.0 兼容 Profile

为了解决“上游 Ossie `0.3.0.dev0` 已将 `custom_extensions` 更名为 `nonportable_extensions`，而 Gravitino `2.0.0` 的 Semantic Model 仍停在 `0.2.0.dev0`”的现实错位，导出支持显式选择目标 Profile：

| 导出 Profile | 产物结构 | 关键兼容细节 | 适用对象 |
|---|---|---|---|
| **`ossie-0.3`（新版默认）** | ZIP：`{stem}.ontology.{yaml\|json}`、`{models}/{name}.semantic-model.{yaml\|json}`、`{mappings}/{name}.mapping.{yaml\|json}`、`ontofoundry-extension.json` | 全部三文档严格通过内置 `0.3.0.dev0` 官方 Schema 校验；Semantic Model 与 Mapping 均用 `nonportable_extensions` | 对齐最新 Apache Ossie 生态的工具 |
| **`gravitino-2.0`（互通专用）** | 同上三文档结构（并支持直接通过 API 推送 Gravitino 2.0） | ① Ontology 与 Mapping 输出 `0.3.0.dev0`（与 Gravitino `3719487` 一致）；② Semantic Model 输出 Gravitino `2.0.0` 接受的 `0.2.0.dev0` 格式（`custom_extensions`、dataset `source` 为三段式 `catalog.schema.table`、省略 `iri` 文件路径）；③ 平台扩展仍保留在 `ontofoundry-extension.json`，并按需映射关键元信息到 `annotations` / `GRAVITINO_PROPERTIES` | 直接导入或同步到 Apache Gravitino `2.0.0` |
| **`ossie-0.2`（兼容保留）** | 旧版单文件内嵌 ZIP | 补齐内嵌 `semantic_model.version`，保持对已有旧版下游工具的向后兼容 | 尚未升级的旧版工具 |

> **说明**：当 Gravitino 后续版本（如 `2.1`）将 Semantic Model 升级到 `0.3.0` 后，只需调整 `gravitino-2.0` Profile 的 Semantic Model 序列化开关即可平滑收敛，核心模型零改动。

### 5.5 新增构造与方言处理

- **`OSSIE_SQL_2026` 与开放方言**：上游 `0.3.0.dev0` 中 `Dialect` 已不再硬编码闭集枚举，导入接受常见 SQL 方言及 `OSSIE_SQL_2026`；可解析的指标/列表达式正常转换，不可等价表达的方言表达式（如 MDX/MAQL）按既有规则保留原文或写进转换报告，不静默丢弃。
- **数据集级指标（`Dataset.metrics`）**：`0.3.0.dev0` 允许 `Dataset` 内直接挂 `metrics`；导入时与顶层 `SemanticModel.metrics` 统一转为 `core-1` 单数据集独立指标，并在转换报告中记录来源路径。
- **`prefixes` / `iri` 与 `annotations`**：按决定 `GS-03` 控制是否保存跨系统 IRI；未承载的 `annotations` / `nonportable_extensions` 显式记入转换报告。
- **动作定义（`actions`）**：由于 Apache Ossie 规范尚未合入动作（`apache/ossie#106` 仍为 open），导出时继续保存在 `ontofoundry-extension.json` 中并如实报告，不发明非标准 Ossie 顶层字段。

---

## 6. 第二期设计：Apache Gravitino 2.0 双向集成

### 6.1 空间级 Gravitino 绑定配置

在工作空间设置中增加可选的「Gravitino 集成」配置（未配置时完全按 Standalone 模式运行）：

- `gravitino_uri`：Gravitino 服务地址（如 `http://gravitino.internal:8090`）
- `metalake`：目标 Metalake 名称（如 `starport_lake`）
- `auth_mode`：`oauth`（OAuth2 client credentials / Bearer 透传）或 `simple` / `basic`（仅开发/内网环境）
- `catalog_scope`：允许同步表结构的 Catalog / Schema 白名单
- `publish_target`：目标 Ontology 名称（如 `StarportSales`）及默认 Semantic Model 所在 `catalog.schema`（如 `sales_lake.mart`）

### 6.2 输入侧：同步物理元数据与业务知识上下文

1. **物理表元数据同步（替代重复建库连接）**
   - 平台新增 `gravitino` 元数据同步器，通过 Gravitino REST API 读取授权范围内的 Catalog → Schema → Table/View → Columns（类型、注释、分区、分布/主键属性），落入 OntoFoundry 现有的表登记模型，并记录三段式 `catalog.schema.table` 与来源类型。
   - 同步时沿用现有表结构变更影响分析（`2026-10-22-schema-change-impact.md`）：当湖仓表删列或改类型时，在表详情页自动标出受影响的对象属性、映射和指标。
   - **重要边界**：Gravitino 同步只提供**元数据**；若用户需要在 OntoFoundry 内做在线指标 SQL 预览或实例只读查询，仍通过已配置的只读查询引擎连接（如 Doris/Trino/PostgreSQL）执行，保持 `sqlglot` 只读白名单防线。
2. **Domain / Glossary / KB Articles 同步为建模材料**
   - 支持按 Domain 筛选，将 Gravitino 中已审核发布的 **Business Glossary Terms**（术语名、定义、同义词、层级关系、绑定表列）和 **Knowledge Base Articles**（Markdown 正文与绑定资产）导出为结构化参考材料进入工作空间材料库（标记只读外部同步来源与 `source_ref`）。
   - 建模 Agent 在会话中通过现有 `read_material` 即可直接读取企业已有权威术语和口径说明，避免 AI 从零猜测业务含义。

### 6.3 输出侧：审批发布后推送至 Gravitino 2.0

OntoFoundry 依然是**建模、审阅与版本合并的唯一入口**；当管理员在 OntoFoundry 完成 B/L/D 三方合并并发布不可变版本 `Vn` 后，按以下确定性管线同步到 Gravitino 2.0：

```text
OntoFoundry 发布版本 Vn
  │
  ├─ 1. 编译：通过 gravitino-2.0 Profile 生成 Ontology + Semantic Model(s) + Mapping(s)
  │           （全部先通过内置官方 Schema 与语义校验）
  │
  ├─ 2. 预检：调用 Gravitino GET /ontologies/{o}/mappings
  │           检查本次删改的概念/关系是否被“本空间之外”的外部 Mapping 引用
  │           - 有外部破坏性影响 → 阻断直接替换，返回受影响 Mapping 清单与两步迁移指引
  │           - 无冲突 → 进入写入
  │
  ├─ 3. 写入顺序（匹配 Gravitino 依赖约束）：
  │     (a) Ontology：首次 POST /ontologies/ossie；后续 PUT /ontologies/{o} (replaceDefinition)
  │     (b) Semantic Model(s)：首次 POST .../semantic-models/ossie；
  │         后续带 expectedRevision 乐观锁更新（冲突时返回明确错误，禁止静默覆盖）
  │     (c) OntologyMapping(s)：首次 POST .../ontology-mappings/ossie；
  │         后续 PUT .../ontology-mappings/{om} (replaceDefinition)
  │
  └─ 4. 记账：记录 (workspace_id, version_id) ↔ (metalake, ontology, model_revisions, sync_status)
```

**虚构数据示例（说明 `409` 防护的价值）**：
- 在虚构空间「星港销售」中，Ontology `StarportSales` 定义了概念 `Customer`。除了本空间的 `sales_model`，另一个团队的「星港客服」在 Gravitino 中维护了 `support_model` 的映射 `support_mapping` 引用 `Customer`。
- 当销售团队在 OntoFoundry 将 `Customer` 改名为 `Client` 并发布 `v4` 尝试同步时，预检或 Gravitino `PUT /ontologies/StarportSales` 会返回 `409` 并点名 `support_mapping`。
- OntoFoundry 保留本地已发布版本 `v4` 不丢失，将同步状态标为 `blocked_by_external_mappings`，并向管理员展示受影响的 `support_mapping`，提示先保留 `Customer` 同时新增 `Client` 完成过渡，待客服团队迁移映射后再移除 `Customer`。

---

## 7. 第三期设计：面向 DataAgent 与外部智能体的统一语义消费层

### 7.1 为什么不建议 DataAgent 直接只连 Gravitino 原生 MCP？

Gravitino `v2.0.0` 原生 MCP 面向元数据管理，存在四个面向问数 Agent 的实际缺口：
1. **工具噪点大且含高危写操作**：全量暴露 60+ 个工具，含 `drop_ontology`、`drop_semantic_model`、`alter_ontology`（按 Tag 过滤目前无法仅按读写分离，Gravitino 文档明确注明 `--include-tool-tags` 不能产出纯只读工具集）。
2. **缺少按业务问题召回的语义检索与子图裁剪**：`load_ontology` 一次返回整份大文档，大本体容易撑爆上下文；缺少像 OntoFoundry `search_ontology`（同义词+关键词+一跳召回）和分页线缆字节预算控制。
3. **缺少文档事实、动作定义与实体解析**：业务制度里的静态事实（`material_objects`）、允许执行的动作约束（`actions`）和 `resolve_entity` 无法从 Gravitino MCP 获得。
4. **缺少安全的“纠偏回流”闭环**：问数用户发现“净销售额未扣除退款”时，不应让问数 Agent 直接改写生产本体，而应走 `submit_feedback` 进入 OntoFoundry 审阅队列。

### 7.2 面向 DataAgent 的两阶段消费演进

| 阶段 | DataAgent 配置方式 | 职责分工 | 适用时机 |
|---|---|---|---|
| **阶段 1（P1–P2 完成后即刻可用）** | DataAgent 问数继续走 OntoFoundry MCP（`/api/v1/mcp`），需要查全湖物理表/Glossary/KB 时可并挂 Gravitino 只读代理/MCP | OntoFoundry 负责本体/指标/映射检索与纠偏回流；Gravitino 作为企业发布仓库同步服务 Spark/Trino/BI 及其他团队 | 第二期完成同步后即可验证 |
| **阶段 2（P3 统一消费网关，推荐终态）** | DataAgent 与外部智能体（Claude Code / ZCode 等）**只配置 1 个统一语义网关入口**（`/api/v1/mcp`） | 网关统一聚合：① 已发布本体、指标、动作、文档事实与实体解析（OntoFoundry）；② 权威 Glossary 术语、KB Articles 与 Domain 归属（Gravitino）；③ 三段式物理表定位与调用者身份/权限过滤；④ `submit_feedback` 口径纠偏回流至 OntoFoundry 建模平面 | 第三期交付终态 |

**虚构问数端到端示例（阶段 2 终态）**：
1. 业务分析师在 DataAgent 提问：“上月华东大区净销售额是多少，退款扣没扣？”
2. DataAgent 调用统一语义网关 `search_ontology(query="净销售额")`，一次拿到：
   - OntoFoundry 已发布指标 `net_sales_amount`（公式、固定过滤、三段式数据集 `sales_lake.mart.orders_df` 与快照列 `ds`、版本 `v4`）；
   - 关联的 Gravitino Business Glossary 术语 `Net Revenue` 与 KB Article《销售退货对账口径说明》摘要。
3. DataAgent 将确认后的口径和三段式表名交给有权限的查询引擎（如 Doris/Trino）执行 SQL，并在回答中附带版本号与口径依据。
4. 若用户指出“本月起要额外排除内部调拨单”，DataAgent 调用 `submit_feedback` 记入 OntoFoundry 待处理反馈；建模人员在 OntoFoundry 对话中修改草稿、审批发布 `v5` 并推送更新 Gravitino，完成闭环。

---

## 8. 待评审决定表（开工前需确认）

以下决定涵盖原 Ossie 跟进待办遗留的 4 项业务取舍，以及本次新增的 5 项 Gravitino 架构取舍。请评审确认后再分期开工：

| 编号 | 决定项 | 具体例子（虚构：书海借阅 / 星港销售） | 备选方案与推荐 | 状态 |
|---|---|---|---|---|
| **GS-01** | 只有 Semantic Model、没有 Ontology 的文件是否允许导入 | 外部团队给了一份 `book_loans.semantic-model.yaml`，只有“借阅流水”数据集和“借阅次数”指标，没有定义业务对象 | **推荐**：允许作为“仅数据集与指标”导入（与 `core-1` 支持独立指标一致），不自动捏造业务对象；导出时若无对象仍按 Ossie 约束提示或走纯 Semantic Model 导出 | 待评审 |
| **GS-02** | 同一业务对象在多份独立 Mapping/Model 中同时被映射 | “借阅”对象同时被 `current_loans`（当前借阅表）和 `archive_loans`（历史借阅表）两个独立 Semantic Model 映射 | **推荐**：默认标为冲突并写进转换报告，由用户在草稿中确认是拆为两个子对象还是合为单一主源；不静默覆盖前者 | 待评审 |
| **GS-03** | 是否保留跨系统 IRI 身份（`prefixes` / `iri`） | 两个团队把同一 IRI `https://example.org/onto#Member` 分别命名为“借阅人”和“会员” | **推荐**：第一期不在 `core-1` 新增 IRI 字段，导入时把未承载的 `prefixes`/`iri` 记入转换报告（与 Gravitino 2.0 导出同样省略 `iri` 保持一致）；确有跨组织 IRI 对齐需求时再单独立项 | 待评审 |
| **GS-04** | 跨多个 Semantic Model 文件出现同名数据集是否合并 | 两份模型都有名为 `book_catalog` 的数据集，一份指向快照表 `lib.book_catalog_df`，一份指向当前状态表 `lib.book_catalog_cur` | **推荐**：默认按 `(model_name, dataset_name)` 分开；只有同一模型文件被重复引用且 `source` 完全一致时才去重 | 待评审 |
| **GS-05** | OntoFoundry 工作空间与 Gravitino Ontology 的对应粒度 | 企业有「星港销售」和「星港采购」两个空间，两者的模型都要挂到 Gravitino 的 `starport_lake` Metalake 下 | **推荐（首版）**：**1 个工作空间对应 Gravitino 中 1 个独立 Ontology**（1:1 映射），每个工作空间自行维护并推送该 Ontology 及其下的 Semantic Model 与 Mapping；避免首版就陷入多个工作空间并发写同一份 Metalake Ontology 的冲突治理。后续确需“多空间共享一个公司级 Ontology”时再做只读引用与联合发布 | 待评审 |
| **GS-06** | 发布版本同步到 Gravitino 的触发策略 | 管理员在「星港销售」点击发布 `v5`，此时 Gravitino 网络抖动或返回 `409` 外部映射冲突 | **推荐**：OntoFoundry 发布与 Gravitino 推送**解耦为两步**（默认发布后在版本页提供「同步到 Gravitino」操作，并支持开启“发布后自动触发异步同步”）；Gravitino 失败**绝不回滚** OntoFoundry 已发布版本，明确展示同步状态与错误详情供重试 | 待评审 |
| **GS-07** | Gravitino `409` 破坏性变更拦截策略 | 销售团队删除了被客服团队 `support_mapping` 引用的 `Customer` 概念 | **推荐**：同步预检和服务端推送遇到外部 Mapping 依赖时**严格阻断**，清晰列出受影响的外部 Mapping 标识与两步迁移指引，**绝不提供自动强删外部团队 Mapping 的开关** | 待评审 |
| **GS-08** | Ossie `0.3.0.dev0` 与 Gravitino `2.0.0` Semantic Model (`0.2.0.dev0`) 版本错位处理 | 同一份「星港销售」发布版本，既要给标准 Ossie `0.3` 工具用，又要一键导入 Gravitino `2.0.0` | **推荐**：适配器默认提供标准 `ossie-0.3` 三文档导出，同时内置 `gravitino-2.0` 兼容 Profile（Ontology/Mapping 用 `0.3.0.dev0`，Semantic Model 用 `0.2.0.dev0` `custom_extensions` + 三段式 `source`）；向 Gravitino 2.0 推送时自动使用该 Profile | 待评审 |
| **GS-09** | DataAgent 问数消费入口形态 | DataAgent 既要查 OntoFoundry 的本体/指标/动作/文档事实，又要看 Gravitino 里的 Glossary 术语和 KB Articles | **推荐**：分两步走——P2 阶段允许双 MCP 并存做试点联调；P3 阶段收敛为 **OntoFoundry 统一语义 MCP 网关（`/api/v1/mcp`）作为 DataAgent 唯一语义入口**，由网关聚合 Gravitino 只读术语/KB 并透传权限，严禁问数 Agent 持有 Gravitino 写权限 | 待评审 |
| **GS-10** | 部署底座与数据源连接/表同步瘦身 | 空间「星港销售」需接入 3 张业务表：方案 A 随 `compose.yaml` 标配 Gravitino 2.0（实测 ~482 MB 内存），表/列统一从 Gravitino Catalog 读取，逐步砍掉 OntoFoundry 自建的多库连接与表同步；方案 B 长期双轨维护 Standalone 直连库 + Gravitino 同步两套表来源 | **推荐（若目标均带 Gravitino）**：选择方案 A，把 Gravitino 2.0 作为默认标配底座并收敛掉 OntoFoundry 重复的连接池与表扫描器；若仍有无湖仓单包离线交付诉求，则先走方案 B 过渡 | 待评审 |
| **GS-11** | 砍掉直连业务库后，“指标在线预览 / 数据库实例直查”的归属 | 业务人员在「星港销售」建好“净销售额”指标后想试跑一条 SQL 看结果，或通过 `resolve_entity` 查业务库里的客户行 | **推荐**：OntoFoundry 专注纯语义建模与供给，**在线试跑 SQL 与实例取数统一交由 DataAgent 下游查询平台执行**（不让 OntoFoundry 托管业务库密码与直连查询）；如确需保留平台内试跑，再评估通过 Gravitino Credential Vending 按需取只读凭据 | 待评审 |
| **GS-12** | 业务术语、知识库与建模文档上传瘦身 | 业务方拿到《2026 渠道返利政策.md》想在建模对话中喂给 AI 抽取本体；同时企业已有大量口径说明与业务术语 | **推荐**：**业务术语（Glossary）与知识库（KB Articles）存储完全交给 Gravitino 2.0**；OntoFoundry 砍掉自建的本地 `material_store` 文档库与独立文档管理表，但因 Gravitino 2.0 暂无 KB Web UI，**在建模对话保留极薄上传入口，将上传的 Markdown 直接写入 Gravitino `kb-articles`**，证据改为引用 `(kb_article_name, revision, line_range)`；外部 Ossie 导入保持一次性弹窗，不进 KB | 待评审 |

---

## 9. 明确不做（Non-Goals）与风险控制

### 9.1 明确不做

- **不以 Gravitino 替换 OntoFoundry 的 `core-1` 内部存储与建模管线**：保留元素级稳定 UUID、独立会话草稿、未发布修改清单与级联撤销、三方合并和本地完整性检查。
- **不在 OntoFoundry 内实现湖仓表治理功能**：不做 Iceberg 压缩/快照清理、不做 Catalog DDL 变更、不做行列级 SQL 改写执行引擎。
- **不做通用双向自动合并同步（Gravitino 改了 Ontology 自动合回 OntoFoundry）**：在启用 Gravitino 推送的空间内，明确 **OntoFoundry 为本 Ontology 的唯一写入源（Authoring Source of Truth）**；若有人在 Gravitino 侧手工绕过修改，同步时通过比对上次同步摘要/Revision 检测漂移并提示管理员显式“重新导入或覆盖”，不自动静默覆盖。
- **不 Fork 或修改 Gravitino Java 服务端源码**：坚持应用级整合，通过标准 REST API 与官方容器镜像对接；仅在未来确有强拦截外部直写诉求时再单独评估官方 `PublicationPolicy` Java 插件扩展点。

### 9.2 主要风险与缓解

| 风险 | 影响 | 缓解措施 |
|---|---|---|
| Gravitino 2.0 的 Ontology & Mapping 仍为 `experimental`，后续 2.1/2.2 API 或 Schema 可能调整 | 推送或同步接口不兼容 | 所有 Gravitino REST 交互隔离在独立模块 `integrations/gravitino/`，通过版本探测与 Profile 机制隔离变动，不渗透 `domain/` 与 `core-1` |
| 上游 Apache Ossie 仍处于 `0.3.0.dev0`（尚未发布首个正式版） | Schema 字段可能微调 | 延续“固定提交 + 内置离线 Schema + 转换报告”机制，导入校验放宽 `version` 精确字符串匹配，减少小版本演进阻断 |
| 权限模型不一致（OntoFoundry 工作空间 RBAC vs Gravitino Metalake/TBAC） | 聚合查询时可能出现元数据越权 | P2 元数据输入同步与发布推送严格由空间管理员显式授权配置；P3 统一网关查询 Gravitino 时要求携带调用者自身 OAuth/OIDC 凭据透传鉴权，不拿管理员服务账号代查非授权术语或文章 |

---

## 10. 参考资料

- Apache Gravitino `v2.0.0` Release Notes（2026-12-07）：`https://github.com/apache/gravitino/releases/tag/v2.0.0`
- Apache Gravitino Ontology & Mapping Design（`#15255`）：`design-docs/gravitino-ontology-mapping-design.md`
- Apache Gravitino Semantic Model & Revision Design：`design-docs/gravitino-semantic-model-design.md`、`design-docs/gravitino-semantic-model-revision-design.md`
- Apache Ossie 规范仓库：`https://github.com/apache/ossie`（Gravitino `v2.0.0` pin `3719487`，`0.3.0.dev0`）
- 本仓关联设计：
  - [核心模型与格式适配器设计](2026-10-14-core-model-and-format-adapters.md)
  - [面向外部智能体的运行时无关本体语义层设计](2026-11-11-runtime-agnostic-semantic-layer-for-agents.md)
  - [架构简化：草稿直写与会话级建模 MCP](2026-12-01-modeling-mcp.md)
  - [业务动作定义](2026-11-27-action-types.md)
  - [Ossie 上游结构跟进待办](../plans/2026-10-20-ossie-upstream-alignment-todo.md)
