# DataAgent 两个语义技能发布

平台仅引用已有 DataAgent Agent；仓库编辑不会自动同步管理后台。本目录源码与发布产物如下：

```text
shared/                       共享许可与来源文件（LICENSE、NOTICE、PROVENANCE.md）
skills/ontology-modeling/     纯 Markdown 建模方法技能（SKILL.md 与 references/*.md，零脚本、零 output-schema.json）
skills/semantic-grounding/    问数语义锚定技能（SKILL.md、references/steps/、output-schema.json）
agents/                       两个已有 Agent 的后台配置说明与系统提示词正文
scripts/offline_budget.py     离线字节预算检查，不进入安装包
tests/                        打包、清单、提示词与问数 Schema 回归测试，不进入安装包
build_packages.py             组装两个独立技能包与管理员插件包
plugin.json、install.sh、迁移说明.md
```

`ontology-modeling` 合并替代原 `ontology-discovery` 与 `entity-extraction`，只保留建模方法、确认节奏、提问时机、核对与证据纪律；MCP 工具用法由建模 MCP 工具说明承担，平台校验在写入会话草稿时实时完成，不再携带沙箱脚本、`output-schema.json`、`extract-kit/` 或 `steps/`。`semantic-grounding` 保持独立，继续服务只读问数 Agent。构建时 `shared/` 下的许可与来源文件会复制到每个技能包，每个安装目录独立自包含；不要直接安装未组装的 `skills/` 源码。

## 离线校验与打包

从仓库根目录运行：

```bash
PYTHONDONTWRITEBYTECODE=1 apps/api/.venv/bin/python -m pytest -q integrations/dataagent/tests
PYTHONDONTWRITEBYTECODE=1 apps/api/.venv/bin/python integrations/dataagent/scripts/offline_budget.py
make -C integrations/dataagent zip
```

产物（`dist/` 已忽略，不提交）：

- `dist/ontology-modeling.zip`
- `dist/semantic-grounding.zip`
- `dist/ontofoundry-dataagent-plugin.zip`：顶层 `ontofoundry-dataagent/`，包含两个已组装技能、`plugin.json`、`install.sh`、`agents/` 与 `迁移说明.md`。

## 发布步骤

1. 按 [迁移说明](迁移说明.md) 清空进行中建模与待审批次，提醒用户升级前先发布；停止两边服务并备份数据库、文件卷、旧技能目录与 Agent 后台配置。
2. 升级平台（配置 `ONTOFOUNDRY_MODELING_MCP_TOKEN`，至少 24 字符且与 `ONTOFOUNDRY_MCP_TOKEN` 不同）并执行数据库迁移；DataAgent 侧移走旧技能目录（`ontology-discovery`、`entity-extraction`）后运行 `SKILLS_ROOT_DIR=<技能根目录> sh install.sh` 安装 `ontology-modeling` 与 `semantic-grounding`。
3. 启动两边服务，用 `ONTOFOUNDRY_MODELING_MCP_TOKEN` 验证 `/api/v1/mcp/modeling` 的 `tools/list` 返回 8 个工具。
4. 管理员在 DataAgent 后台完成配置并发布：
   - 登记 **建模 MCP**（`OntoFoundry Modeling`）：`<ONTOFOUNDRY_BASE_URL>/api/v1/mcp/modeling`，鉴权用 `ONTOFOUNDRY_MODELING_MCP_TOKEN`，核对 8 个工具。
   - 更新 [建模 Agent](agents/agent_ontofoundry.md)：改为仅挂载 `ontology-modeling` 与建模 MCP，`sandbox_tools=["read","ls","grep"]`，`max_turns=80`，高级设置“计划等待超时后”保持“继续等待用户确认”（关闭超时自动批准）；同步“系统提示词：”后的正文并发布。
   - 更新 [问数 Agent](agents/agent_ontofoundry_qa.md)：同步“系统提示词：”后的正文并发布，保留挂载 `semantic-grounding`、问数只读 MCP（`/api/v1/workspaces/<workspace_id>/mcp`）以及 **OpenDataWorks 只读 MCP（`odw_query_readonly`）**，升级时不要去掉。
5. 按 [迁移说明](迁移说明.md) 对建模 Agent 已有普通话题（`is_agent_preview = 0`）执行一次快照刷新 SQL，然后用一个升级前的旧会话和新建会话分别冒烟验证。更新 `shared/`、`skills/` 或 `agents/` 后须重新打包安装并同步发布。
