# 固定建模回归集

本目录提供一套**一条命令可重放**的建模回归套件，用于对比旧架构（`v0.6.0`：工作包 + 沙箱脚本 + 待审批次）与简化后架构（会话级建模 MCP + 草稿直写）在同等数据集与场景下的表现。

## 隐私与隔离约定

- 仓库内**不包含**任何真实内网表名、真实材料内容或访问凭据。
- 164 表 Doris 模拟的库名清单、外部材料文件与私有核对清单通过环境变量或命令行参数（`--arch164-checklist` / `REGRESSION_ARCH164_CHECKLIST_PATH`）从仓库外传入；仓库内仅保留覆盖合成夹具的虚构清单 `scripts/regression/expected_synthetic_checklist.json`。未提供私有核对清单时，`arch164` 会将快照列与物理关联记为「不可用」；提供私有清单后，按有依据的真值计分。5 个专项用例默认生成每次运行唯一的虚构临时库 `of_reg_synth_<hex>`（遇同名库立即报错拒绝覆盖，运行结束后仅清理本次新建的库）。
- 原始对话、提案批次、授权明细、诊断原文、进度日志、异常堆栈与服务端日志写入本机仓库外目录（默认 `~/.local/share/ontofoundry-regression/<run_id>/raw`，权限 `0700`）；输出目录仅包含白名单脱敏后的 `report.json` 与 `report.md`，不含真实库名、表名、材料文件名、临时账号或凭据。提问卡的公开报告列出预设问题主题、所选项和原因，问题原文见本地 `*-cards.json`。
- 禁止使用 `:8900`（脚本会直接拒绝以 `:8900` 作为平台或 DataAgent 端口）。默认在独立端口 `:18060` 启动临时平台 API，并用独立临时 PostgreSQL 容器（`:15432`）和临时只读 Doris 账号，运行后自动清理。

## 回归用例清单

| 用例 | 说明 | 核心记录指标 |
| --- | --- | --- |
| `arch164` | 164 表 Doris 模拟 + 外部 Ossie 材料全量建模 | 回合数、耗时、工具调用数、修改数、快照列识别、物理关联、单次写调用最长耗时、临时脚本数 |
| `pure_qa` | 对已有「交付工单」本体纯提问诊断，要求零写入 | 回合数、写入/提案数（应为 0）、回复非空、单次写调用耗时 |
| `edit_single_description` | 仅修改「交付工单」一条对象说明 | 回合数、写调用次数（目标 1 次）、说明是否更新、无关修改数（应为 0） |
| `olap_no_pk` | 无 DDL 主键的 Doris `DUPLICATE KEY` OLAP 表（`fact_service_event_dup`） | 同步主键为空、建模产出与逻辑键提示、是否无报错完成 |
| `doris_v2_v3_types` | 含 Doris v2/v3 类型（`DATEV2`/`DATETIMEV2`/`DECIMALV3`/`LARGEINT`/`STRING`）的宽表（`dim_release_metric_v3`） | 同步列类型、属性映射数、类型核验/接受问题数 |
| `beyond_truncation` | 超过旧版 6 KB 表清单截断位置的目标表（`zz_capacity_audit_daily`） | 同步表总数（≥121 或 165）、目标表是否成功找到并建模、快照列 `ds` 识别 |

每个用例在 `config.py` 的 `CASE_QUESTION_REPLIES` 中预设问题主题、可提交的选项和原因。优先按问题标题确认主题。没有唯一匹配的选项时，只能使用该用例支持的预设文字答复。整张卡有任一问题无法作答，或由上游超时自动处理时，用例记为 `blocked`，脚本尝试停止任务。

## 私有真值清单与离线检查

`snapshot_tables` 和 `physical_join_links` 的每条记录包含 `item` 和 `evidence`。快照项的 `item` 使用表名或 `库.表`，`accepted` 列出可接受的物理日期列名。关系项的 `item` 使用关系英文标识或 `源对象.关系->目标对象`，`accepted` 列出等价连接写法。每种写法是一条（直接连接）或两条（桥接）物理比较。桥接的比较按源端、目标端排序，左数据集都是桥接表。以下为虚构的直接连接写法。

```json
{
  "left_dataset": "demo.receipts",
  "right_dataset": "demo.stores",
  "column_pairs": [["tenant_id", "tenant_id"], ["store_ref", "store_id"]]
}
```

物理表按 `库.表` 比较，适用于同一个 Doris 连接的验收素材。列对保留顺序，接受其他确有依据的排列时应逐一列在 `accepted`。没有可验证真值的记录省略 `accepted`，说明依据缺口。旧清单中的纯名称条目视为证据不足。证据不足项不进入分母。可选 `baseline.snapshot_hits` 和 `baseline.physical_join_hits` 必须按同一份真值核对后设置，默认要求全部可评分项正确。报告的错误项只列清单序号与错误类型。

已有会话草稿可以调用 `metrics.compute_import_and_agent_metrics`，传入 `mode="simplified"`、导入和最终草稿、私有真值清单，即可离线评分。使用以下命令可另行核对草稿已写入的日期列、外键匹配、外键空值和端点键唯一性，以及每个匹配行的平均和最大匹配数。每个端点分别取限量样本，匹配率是两侧样本间的观测值，空样本或分母为零时指标为空。

```bash
apps/api/.venv/bin/python -m scripts.regression.sample_draft /path/to/session.json \
  --schemas demo --user regression_reader --rows 1000 --seconds 60
```

采样只查询允许的物理表，支持从 `REGRESSION_DORIS_SAMPLE_PASSWORD` 读取密码。采样结果只含草稿顺序号和汇总数值。

## 前置准备

1. **启动本地 Doris 模拟**（如使用 164 表模拟，先在本地 Doris 目录设置 Docker VM 内核参数并原地启动现有 FE/BE 容器，勿重建 BE 卷以免清空 tablet）：
   ```bash
   docker run --rm --privileged --pid=host alpine:3 nsenter -t 1 -m -u -n -i sh -c 'sysctl -qw vm.max_map_count=2000000; swapoff -a'
   docker start <doris-fe-container> <doris-be-container>
   ```
2. **确认隔离评估用 DataAgent**（如 `:8902`）已启动并安装了对应版本的技能/MCP 配置。
3. **检查环境就绪**：
   ```bash
   python3 scripts/regression/run_regression.py check-env \
     --dataagent-url http://127.0.0.1:8902 \
     --env-file /path/to/ontofoundry-api.env \
     --doris-schemas "$REGRESSION_DORIS_SCHEMAS" \
     --material "$REGRESSION_MATERIAL_PATH"
   ```

## 一条命令运行

### 1. 在 `v0.6.0` 上跑基线（旧架构）

```bash
python3 scripts/regression/run_regression.py run \
  --git-ref v0.6.0 \
  --label v0.6.0-baseline \
  --api-port 18060 \
  --dataagent-url http://127.0.0.1:8902 \
  --env-file /path/to/ontofoundry-api.env \
  --doris-schemas "$REGRESSION_DORIS_SCHEMAS" \
  --material "$REGRESSION_MATERIAL_PATH"
```

### 2. 在简化架构分支上复跑（新版 MCP）

```bash
python3 scripts/regression/run_regression.py run \
  --git-ref HEAD \
  --label simplify-candidate \
  --api-port 18061 \
  --dataagent-url http://127.0.0.1:8902 \
  --env-file /path/to/ontofoundry-api.env \
  --modeling-mcp-token "$ONTOFOUNDRY_MODELING_MCP_TOKEN" \
  --permission-mode acceptEdits \
  --doris-schemas "$REGRESSION_DORIS_SCHEMAS" \
  --material "$REGRESSION_MATERIAL_PATH"
```

### 3. 只跑 5 个合成用例（不依赖 164 表外部模拟）

```bash
python3 scripts/regression/run_regression.py run \
  --git-ref HEAD \
  --cases pure_qa,edit_single_description,olap_no_pk,doris_v2_v3_types,beyond_truncation \
  --env-file /path/to/ontofoundry-api.env
```

> 当未提供 `--doris-schemas` 时，`beyond_truncation` 会自动在 `of_reg_synth` 中生成 120 张合成占位表，确保同步表清单总字节数超过旧版 6 KB 截断阈值。

## 常用环境变量

| 变量 | 说明 |
| --- | --- |
| `REGRESSION_ENV_FILE` | 读取 `ONTOFOUNDRY_DATAAGENT_*` 配置的 `.env` 文件路径 |
| `REGRESSION_DORIS_SCHEMAS` | 164 表 Doris 模拟的库名列表（逗号分隔） |
| `REGRESSION_MATERIAL_PATH` | 164 表模拟对应的本地 Ossie 材料文件路径 |
| `REGRESSION_DATAAGENT_URL` | 隔离评估用 DataAgent 地址（默认 `http://127.0.0.1:8902`） |
| `REGRESSION_MODELING_MCP_TOKEN` | 新版建模 MCP 专用令牌 |
| `REGRESSION_STATE_DIR` | 原始产物与报告输出根目录（默认 `~/.local/share/ontofoundry-regression`） |

## 单元测试

```bash
apps/api/.venv/bin/python -m pytest scripts/regression/tests
```
