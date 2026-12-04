# 全流程端到端测试（前端 + 后端 + DataAgent）

本目录包含一套**手动运行、可重复执行**的端到端验收测试，使用 Playwright（1440×900）操作真实前端界面，后端连接隔离的临时 PostgreSQL、本地 Doris 虚构库以及真实 DataAgent 评估实例（`deepseek-flash`），完整覆盖架构简化设计第 2 节 6 项核心功能。

本测试使用独立的 `playwright.config.ts`，**不会**被 `npm run test:visual`、`vitest` 或 CI 收集。

## 前置条件

1. 本地 Docker 运行中，可拉起临时 `postgres:17-alpine` 容器。
2. 本地 Doris 容器（`odw-doris-fe-1` `:9030` + `odw-doris-be-1`）处于运行且 BE `Alive: true` 状态。
3. 隔离评估用 DataAgent 实例运行在 `http://127.0.0.1:8902`（容器 `dataagent-backend-eval`，技能卷 `opendataagent_dataagent-skills`，已配置 `deepseek-flash` 模型）。脚本会自动拒绝连接 `:8900` 或触碰 `dataagent-backend`、`librechat` 等其他容器。
4. 已准备好后端虚拟环境 `apps/api/.venv` 与前端依赖 `node_modules`（含 Playwright Chromium）。

## 一条命令运行

从仓库根目录运行：

```bash
apps/api/.venv/bin/python scripts/e2e/run_fullflow.py
```

或使用前端 npm 脚本（在仓库根目录或 `apps/web` 下）：

```bash
npm run test:fullflow -w ontofoundry-web
```

常用可选参数：

- `--skip-build`：复用已有 `apps/web/dist`，跳过前端构建。
- `--api-port 18060` / `--postgres-port 15432` / `--doris-mcp-port 18061`：自定义隔离端口（禁止 `:8900`）。
- `--doris-sql-container odw-doris-fe-1 --doris-sql-host 127.0.0.1`：使用本地 Doris FE 容器内的 MySQL 客户端创建和清理本轮虚构库。
- `--dataagent-model qwen3-32k:latest`：先将评估实例的默认供应商及其首个启用模型切到指定模型。浏览器建模使用该默认模型，问数显式选择同一供应商和模型。运行后恢复评估实例原来的默认选择。
- `--lan-ip <IP>`：指定步骤 8 使用的局域网 IPv4 地址（默认自动探测本机非回环局域网地址）。
- `--keep-env`：运行结束后保留临时容器与进程以便排查。

## 覆盖流程

1. **登录与数据准备**：管理员登录（`auth_mode=login`），创建虚构工作空间「星帆零食铺全流程验收」，添加只读 Doris 连接并同步 4 张虚构零售表（`dim_store`、`dim_product`、`fact_order`、`fact_order_item`，含列注释、枚举列与样本数据）。
2. **计划模式建模**：建模页新建会话（默认计划模式），通过输入框 `+` 上传虚构业务说明 `.md`，发送建模指令，验证计划批准前零写入。批准后核对 `read_material` 返回了该附件的内容，并检查附件专有的「高价值订单数」定义引用了附件及对应行号。
3. **审阅与撤销**：校验右侧未发布修改清单含对象、属性、映射；打开一条明细；撤销一条修改并确认从清单消失；检查发布前问题并在存在阻断问题时让智能体修复一轮。
4. **自动写入模式**：切到「自动写入」，断言目标对象说明精确匹配、其余字段与其他元素保持原值且无计划卡。
5. **发布与已发布目录**：在发布页预览并发布 `v1`，确认已发布本体对象目录列出建模对象。
6. **映射实例查询**：进入已发布对象的数据库实例页面，确认显示来自 Doris 的虚构业务行。
7. **只读问数**：浏览器步骤结束后，通过已登记的只读问数 MCP 和隔离 Doris 查询工具提问「星帆西湖店有效订单总额」。验证任务完成、读取刚发布的版本、`resolve_entity` 匹配门店、Doris 查询成功，并将答案解析为精确的 `306.00` 元。该门店另有一笔 150 元的已取消订单。
8. **会话隔离与局域网 HTTP**：以 `v1` 为基础新建会话 A 和 B，各自在发布前修改不同对象的说明。先发布 A，验证 `v2` 仅包含 A 的修改，再发布 B，验证 `v3` 包含两条修改。会话 B 在本机局域网 HTTP 地址下完成登录、发送消息和发布，并验证 `isSecureContext === false` 且无未捕获异常。

## 产物与清理

- 原始对话、截图（1440×900）、运行日志及 `report.md` / `report.json` 全部写入仓库外私有目录：`~/.local/share/ontofoundry-fullflow/<run_id>/`（权限 `0700`）。
- 平台随机令牌、临时管理员密码与模型密钥不会打印到控制台或写入仓库与报告。
- 运行结束自动清理临时 API、只读 Doris MCP、临时 PostgreSQL 容器、临时只读 Doris 账号与本次新建的唯一虚构 Doris 库（`of_ff_retail_<hex>`）。
