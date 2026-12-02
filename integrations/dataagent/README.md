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

1. 升级前按 [迁移说明](迁移说明.md) 确认没有进行中的建模和未处理的待审批次，并提醒用户将已接受但未发布的修改先发布；备份数据库、文件卷与当前 DataAgent 技能和 Agent 配置。
2. 平台与 DataAgent 侧同时升级；解压插件包执行 `SKILLS_ROOT_DIR=<技能根目录> sh install.sh`，或在后台分别上传两个独立技能 ZIP。安装脚本只复制并校验两个技能目录，不连接后台、不重启、不删除旧技能。
3. 管理员按 `plugin.json` 在 DataAgent 管理后台登记：
   - **建模 MCP**（`OntoFoundry Modeling`）：地址 `<ONTOFOUNDRY_BASE_URL>/api/v1/mcp/modeling`，使用平台部署配置的建模专用令牌，核对 6 读 2 写共 8 个工具，挂载到建模 Agent。
   - **问数只读 MCP**（`OntoFoundry`）：地址 `<ONTOFOUNDRY_BASE_URL>/api/v1/workspaces/<workspace_id>/mcp`，使用只读令牌（`ONTOFOUNDRY_MCP_TOKEN`），核对 5 个工具（含 `resolve_entity`），挂载到问数 Agent（不接受建模令牌）。问数统计另通过 OpenDataWorks 只读 MCP。
4. 更新已有 Agent 并发布：
   - [建模 Agent](agents/agent_ontofoundry.md)：改为仅挂载 `ontology-modeling` 与建模 MCP，`max_turns=80`，高级设置“计划等待超时后”保持“继续等待用户确认”（关闭超时自动批准）；同步“系统提示词：”后的正文并发布。
   - [问数 Agent](agents/agent_ontofoundry_qa.md)：保持挂载 `semantic-grounding` 与问数只读 MCP。
5. 停用并备份移走旧技能目录（`ontology-discovery`、`entity-extraction`），按 [迁移说明](迁移说明.md) 对建模 Agent 的已有话题执行一次快照刷新 SQL，然后重启 DataAgent 并检查两个技能能力目录。
6. 按 [迁移说明](迁移说明.md) 对升级前的旧会话与新会话分别冒烟验证。更新 `shared/`、`skills/` 或 `agents/` 后须重新打包安装并同步发布。
