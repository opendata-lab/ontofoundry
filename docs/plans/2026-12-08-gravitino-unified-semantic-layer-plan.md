# 基于 Apache Gravitino 2.0 的企业统一语义层与新版 Ossie 适配实施计划

日期：2026-12-08。状态：待评审确认决定表（`GS-01`–`GS-12`）后分期启动。设计见[基于 Apache Gravitino 2.0 的企业统一语义层与新版 Ossie 适配架构设计](../design/2026-12-08-gravitino-unified-semantic-layer.md)。适用基线：`v0.7.0`（`94cff45`）。

---

## 1. 分期总览与依赖关系

采用**应用级整合 + 薄 REST 客户端**（零修改 Gravitino Java 源码，官方 `apache/gravitino:2.0.0` 容器随 Compose/K8s 编排，后端以 `httpx` 异步客户端对接 Gravitino 全套 OpenAPI），按“先协议互通、再底座整合与职责瘦身、最后消费收敛”三期推进：

| 阶段 | 目标 | 外部依赖 | 预计工作量 | 交付产出 |
|---|---|---|---|---|
| **第一期（P1）** | 对齐新版 Apache Ossie `0.3.0.dev0` 三文档规范 + YAML/JSON 支持 + `gravitino-2.0` 兼容导出 Profile | 无（纯本地单测 + 可选本地 Gravitino 2.0 容器实测导入） | 1.5–2 周 | 新版 Ossie 适配器、三文档导入导出、转换报告与概念文档更新 |
| **第二期（P2）** | Gravitino 2.0 双向集成：Catalog 表结构与 Glossary/KB 同步输入 + 发布版本推送与 `409` 影响检查 | 可访问的 Apache Gravitino `2.0.0` 实例 | 2 周 | 空间集成配置、元数据/材料同步器、发布推送管线与同步回执 UI |
| **第三期（P3）** | 面向 DataAgent 与外部智能体的统一语义消费网关聚合与权限透传 | P2 完成 + 统一认证（OAuth/OIDC）环境 | 1.5–2 周 | `/api/v1/mcp` 聚合 Gravitino 术语/KB、三段式来源路由与端到端问数闭环 |

---

## 2. 第一期（P1）：新版 Apache Ossie 三文档适配与 Gravitino 兼容包

**前提**：评审确认决定表中的 `GS-01`、`GS-02`、`GS-03`、`GS-04`、`GS-08`。

### 2.1 实施步骤

1. **升级内置官方 Schema 与校验器**
   - 拉取并固定上游 Apache Ossie `0.3.0.dev0`（与 Gravitino `v2.0.0` 一致的 `3719487` 或开工日验证后的 `main` 提交）三份 Schema：`core-spec/ossie-schema.json`、`ontology/ontology.json`、`ontology/mapping.json`，更新 `apps/api/src/ontofoundry_api/adapters/ossie/PROVENANCE.md` 及上游 `LICENSE`/`NOTICE`。
   - 改造 `adapters/ossie/validator.py`：支持分别校验 Ontology、Semantic Model、Mapping 三类文档以及跨文档引用语义 lint（`ontology_ref`、`semantic_model_ref`、角色数与概念存在性）；保留旧 `0.2.0.dev0` 校验路径供兼容读取。
2. **补齐 YAML/JSON 解析与多文档压缩包读取**
   - 扩展 `adapters/documents.py` 与 `adapters/archive.py`：引入安全 YAML 解析（`yaml.safe_load`）并保留行号定位信息；允许导入单份 `.yaml/.yml/.json`（自动识别为 Ontology / Semantic Model / Mapping 或旧版内嵌文档）以及包含多份文档与 `ontofoundry-extension.json` 的 `.zip` 交换包。
   - 放宽 `importer.py` 对 `version` 的硬编码限制（改为非空校验并记录原版本号），支持 `nonportable_extensions` 与 `custom_extensions` 双路径读取。
3. **实现三文档导入与依赖解析**
   - 重构 `adapters/ossie/importer.py`、`mappings.py`、`metrics.py`：
     - 支持按依赖顺序解析三文档组合包（Ontology → Semantic Model → Mapping）；
     - 支持独立 Semantic Model 导入（按 `GS-01` 仅落数据集与指标）和数据集级指标 `Dataset.metrics`；
     - 支持 `OSSIE_SQL_2026` 及开放方言识别，不可等价表达的表达式明确写入转换报告；
     - 保留 `0.2.0.dev0` 内嵌文档及旧导出包的完整回归兼容（含 `2026-11-24-ossie-relational-identifiers.md` 的关系标识处理）。
4. **实现三文档导出与 `gravitino-2.0` 兼容 Profile**
   - 扩展 `adapters/ossie/exporter.py`、`export_mappings.py`、`export_metrics.py` 与导出 API/前端导出弹窗，支持选择导出格式（`ossie-0.3` / `gravitino-2.0` / `ossie-0.2`）与序列化格式（`yaml` / `json`）：
     - `ossie-0.3`：产出三文档 ZIP + `ontofoundry-extension.json`，全部通过 `0.3.0.dev0` 官方 Schema 校验；
     - `gravitino-2.0`：Ontology/Mapping 按 `0.3.0.dev0` 输出（严格符合二元关系两层 `link_mappings` 深度校验），Semantic Model 按 Gravitino `2.0.0` 接受的 `0.2.0.dev0` 结构输出（`custom_extensions` + 三段式 `source`），附带导入顺序说明；
     - `ossie-0.2`：为内嵌 `semantic_model` 补齐 `version` 字段。
5. **契约、文档与验收测试**
   - 同步更新 `contracts/` JSON Schema、Pydantic 模型、前端导出选项类型及界面（遵循 `styles/tokens.css` 与视觉检查规范，1440×900 截图对比与 `npm run test:visual`）。
   - 更新 `docs/concepts/ossie-compatibility.md`、`docs/design/2026-10-14-core-model-and-format-adapters.md` §5–§7 与 Ossie 覆盖矩阵脚本。
   - 补齐四组往返测试：旧 `0.2` 内嵌 → 核心、新 `0.3` 三文档（JSON/YAML）→ 核心、核心 → `ossie-0.3`、核心 → `gravitino-2.0`，并用真实 Gravitino `v2.0.0` 容器实测 `POST /ontologies/ossie`、`POST /semantic-models/ossie`、`POST /ontology-mappings/ossie` 一次导入成功。

### 2.2 第一期验收标准

| 场景 | 预期结果 |
|---|---|
| 导入历史 `0.2.0.dev0` 内嵌 ZIP（虚构「星港销售」） | 全量兼容，原有测试无回归 |
| 导入新版 `0.3.0.dev0` 三文档 YAML ZIP（含对象、属性、关系、数据集级指标与独立映射） | 正确解析跨文档引用并写入草稿，转换报告准确列出转换项、行号定位与未承载项 |
| 导入纯 Semantic Model YAML（虚构「书海借阅」流水表与指标） | 按 `GS-01` 仅导入数据集与指标，不自动捏造业务对象 |
| 导出 `gravitino-2.0` Profile 并推送至本地 Apache Gravitino `2.0.0` 容器 | Ontology、Semantic Model、OntologyMapping 全部返回 `200`，在 Gravitino 中可反查映射并无损导出 |

---

## 3. 第二期（P2）：Apache Gravitino 2.0 应用级整合与职责瘦身

**前提**：P1 合入主干；评审确认决定表中的 `GS-05`–`GS-07` 与瘦身决定 `GS-10`–`GS-12`。

### 3.1 实施步骤

1. **新增薄异步 REST 集成客户端（应用级整合）**
   - 在后端新增 `apps/api/src/ontofoundry_api/integrations/gravitino/`，基于 `httpx` 直接对接 Gravitino 2.0 全部标准 OpenAPI REST（Metalake/Catalog/Schema/Table、Domains、Glossary `terms`、KB Articles `kb-articles`、Ontology、Semantic Model、OntologyMapping），支持逐请求透传 OAuth2/Bearer 凭据、超时重试与 `ServiceError` 映射；不 Fork Gravitino 源码，也不受限于 `client-python` 缺少 Glossary/KB 的缺口。
   - 在 `compose.yaml` 中新增可选/标配（按 `GS-10` 拍板）的 `apache/gravitino:2.0.0` 服务编排（实测单容器约 482 MB 内存，JVM 堆可按 `-Xms512m -Xmx768m` 配置）。
2. **新增集成配置与同步回执表（Alembic 迁移）**
   - 新增 `gravitino_workspace_bindings` 与 `gravitino_sync_records` 表及对应 Alembic 迁移脚本，不修改 `CoreDraft` 业务语义结构。
   - 在空间设置页新增「Gravitino 集成」配置表单与连通性测试按钮。
3. **输入侧与职责瘦身（按 `GS-10`–`GS-12` 执行）**
   - **物理表元数据**：通过 Gravitino REST API 直接读取/同步授权范围内的 Catalog → Schema → Table/View → Columns 与注释，保留三段式 `catalog.schema.table` 与表结构变更影响分析；若 `GS-10` / `GS-11` 拍板走标配瘦身路线，逐步下线 OntoFoundry 重复的多库直连连接池、密码托管与平台内直连查数路径。
   - **Domains / Glossary / KB Articles**：存储全部交给 Gravitino 2.0，OntoFoundry 不自建术语/知识库表；在 OntoFoundry 前端（React + Ant Design 5）提供薄透传浏览与维护视图补齐 Gravitino 2.0 无 UI 的缺口。
   - **建模材料上传瘦身（按 `GS-12`）**：砍掉独立 `material_store` 本地文档库；建模对话保留薄上传入口，将上传的 Markdown 直接写入 Gravitino `kb-articles`，建模 Agent 通过工具读取 Gravitino KB 正文并在证据中记录 `(kb_article_name, revision, line_range)`。
4. **输出侧：发布版本推送与破坏性影响预检**
   - 基于 P1 的 `gravitino-2.0` Profile 编译器，实现版本页「同步到 Gravitino」操作（及按 `GS-06` 决定的发布后可选异步触发）：
     - 推送前调用 `GET /ontologies/{o}/mappings` 做外部映射影响预检；
     - 严格按 `Ontology → Semantic Model(expectedRevision) → OntologyMapping` 顺序写入；
     - 遇到 `409`（破坏外部映射或 Revision 冲突）时阻断覆盖，将受影响的外部 Mapping 标识与两步迁移建议展示在版本同步面板中；
     - 记录每次同步的回执状态、目标 Revision 与时间，支持安全重试。
5. **验收与局域网验证**
   - 编写基于受控 Mock 的全量单元测试 + 基于真实 Podman/Docker `apache/gravitino:2.0.0` 容器的端到端集成测试，并按仓库约定执行前端视觉回归（1440×900 截图与 `npm run test:visual`）与局域网 IP 访问验证。

### 3.2 第二期验收标准

| 场景 | 预期结果 |
|---|---|
| 随 Compose 启停 Gravitino 2.0 + OntoFoundry（或按 `GS-10` 兼容未绑定模式） | Gravitino 2.0 容器稳定运行（内存 < 1 GB），OntoFoundry 正常识别 Metalake 与 Catalog |
| 在 OntoFoundry 中浏览 Gravitino 表、Domains、Glossary 与 KB Articles | 直接读取虚构 `sales_lake.mart` 三段式表与术语/知识库；建模对话上传的 Markdown 直接落入 Gravitino `kb-articles`，证据准确记录文章版本与行号 |
| 发布 `v1` 后推送至 Gravitino 2.0 | 自动创建 `StarportSales` Ontology、Semantic Model 与 Mapping，版本页展示同步成功与对应 Revision |
| 外部团队「星港客服」引用了 `Customer` 后，销售侧改名为 `Client` 并尝试推送 | 预检/推送返回清晰 `409` 阻断提示并列出 `support_mapping`，OntoFoundry 本地已发布版本不受影响 |

---

## 4. 第三期（P3）：面向 DataAgent 的统一语义消费层

**前提**：P2 完成联调；评审确认决定表中的 `GS-09` 及统一认证透传方案（参考 `docs/TODO.md` 中 MCP OAuth 待办与 `2026-11-12-platform-login.md`）。

### 4.1 实施步骤

1. **统一网关聚合 Gravitino 业务知识上下文**
   - 扩展 `/api/v1/mcp` 的 `search_ontology` 与 `get_ontology`：在已绑定 Gravitino 的空间中，按需聚合召回关联的 Gravitino Glossary 术语定义与 KB Articles 摘要（严格受现有 MCP 线缆字节预算与分页约束，防止上下文膨胀）。
   - 在物理表投影中透出标准三段式 `catalog.schema.table`、所属 Domain 及关联的 Gravitino 元数据引用，便于 DataAgent 下游对接多引擎查询平台（Doris / Trino / Spark）。
2. **调用者身份与权限对齐**
   - 对接企业统一 OAuth/OIDC 凭据透传机制：网关访问 Gravitino 读取 Glossary/KB/资产可见性时使用调用者自身身份（而非服务管理员账号），保证 TBAC 与空间成员权限同时生效。
3. **DataAgent 问数技能与闭环验证**
   - 更新 `integrations/dataagent/` 问数 Agent 技能说明：明确优先走统一语义网关检索口径、使用三段式来源构造查询、发现口径争议走 `submit_feedback` 回流 OntoFoundry，不向问数 Agent 暴露 Gravitino 写删工具。
   - 在隔离环境完成 DataAgent 端到端问数 + 纠偏回流 + 建模发布 + 同步 Gravitino 全链路实测。

### 4.2 第三期验收标准

| 场景 | 预期结果 |
|---|---|
| DataAgent 仅配置 OntoFoundry `/api/v1/mcp` 问数 | 一次检索同时获得已发布指标口径、三段式表映射、关联的 Gravitino 术语与知识库说明，响应体积在 MCP 线缆预算内 |
| 不同权限用户通过 DataAgent 查询同一指标 | 无权查看某 Domain/Glossary 资产的用户不泄露对应 Gravitino 术语或物理投影 |
| 问数发现口径争议并调用 `submit_feedback` | 反馈落入 OntoFoundry 审阅队列，管理员修改发布并同步 Gravitino 后，下次问数自动返回新版本口径 |

---

## 5. 推进节奏与 PR 拆分建议

本 PR 仅包含**架构设计与分期计划文档**，用于评审定调。评审通过后建议按以下 PR 顺序实施，每个 PR 保持边界清晰、可独立测试与合并：

1. **PR-1（P1 上半段）**：升级内置 Apache Ossie `0.3.0.dev0` 三份 Schema、YAML/JSON 解析与双层校验器。
2. **PR-2（P1 下半段）**：三文档导入/导出、`gravitino-2.0` 兼容 Profile、前端导出选项、文档更新与 Gravitino 2.0 容器往返验收。
3. **PR-3（P2 上半段）**：`integrations/gravitino/` 客户端、空间绑定配置、表结构与 Glossary/KB 输入同步。
4. **PR-4（P2 下半段）**：发布版本推送 Gravitino、`409` 外部映射预检与同步回执 UI。
5. **PR-5（P3）**：统一语义 MCP 网关聚合 Gravitino 术语/KB、权限透传与 DataAgent 端到端联调。
