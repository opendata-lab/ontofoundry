"""Agent prompt, migration guide, deployment wiring, and offline byte budget checks."""

import re
import sqlite3
from pathlib import Path

import offline_budget

BASE = Path(__file__).resolve().parents[1]
REPO = BASE.parents[1]


def test_modeling_agent_config_and_prompt():
    content = (BASE / "agents/agent_ontofoundry.md").read_text(encoding="utf-8")
    config_notes, system_body = content.split("系统提示词：", 1)

    assert "ontology-modeling" in config_notes
    assert "/api/v1/mcp/modeling" in config_notes
    assert "ONTOFOUNDRY_MODELING_MCP_TOKEN" in config_notes
    assert "继续等待用户确认" in config_notes and "park" in config_notes
    assert "关闭计划超时自动批准" in config_notes

    assert "ontology-modeling" in system_body
    assert "计划卡" in system_body and "提问卡" in system_body
    assert "先不执行" in system_body and "recommended:true" in system_body and "auto_timeout" in system_body
    assert "list_changes" in system_body
    assert "不发布" in system_body
    for removed in ("ontology-discovery", "entity-extraction", "提案"):
        assert removed not in system_body, removed


def test_modeling_skill_guides_review_after_import_or_handoff():
    import json

    skill = (BASE / "skills/ontology-modeling/SKILL.md").read_text(encoding="utf-8")
    method = skill.split("导入或接手已有草稿后：", 1)[1].split("专题方法：", 1)[0]
    assert method.index("list_changes") < method.index("分页读表结构")
    assert "连接候选" in method
    assert "不为连表新增外键属性" in method and "不发提问卡" in method
    assert "关系重化" in method and "新观测映射" in method
    assert "只放这部分" in method
    assert "recommended:true" in skill and "先不执行" in skill
    assert "新外键属性" not in skill
    assert "mapping_table" not in skill

    principles = (BASE / "skills/ontology-modeling/references/principles.md").read_text(encoding="utf-8")
    assert "本体建模不需要外键属性" in principles
    assert "不发提问卡" in principles
    assert "describe_tables" in principles
    assert "list_changes(view=\"review\")" in principles
    assert "新外键属性" not in principles
    assert "新建观测映射" in principles
    for param_spelling in ("source_key", "target_key", "mapping_table", "source_columns", "target_columns"):
        assert param_spelling not in principles, param_spelling
    option_match = re.search(r'`(\{"label":"先不执行"[^`]+\})`', principles)
    assert option_match, "Expected AskUserQuestion recommended option JSON example in principles.md"
    option_example = json.loads(option_match.group(1))
    assert option_example["label"] == "先不执行"
    assert option_example["recommended"] is True

    tables = (BASE / "skills/ontology-modeling/references/tables-and-mappings.md").read_text(encoding="utf-8")
    for duplicated in ("本体建模不需要外键属性", "source_columns", "target_columns", "source_key", "target_key"):
        assert duplicated not in tables, duplicated

    types_and_links = (BASE / "skills/ontology-modeling/references/types-and-links.md").read_text(encoding="utf-8")
    assert "本体建模不需要外键属性" not in types_and_links


def test_migration_guide_covers_upgrade_order_token_odw_and_non_preview_snapshot_sql():
    guide = (BASE / "迁移说明.md").read_text(encoding="utf-8")
    v070 = guide.split("## v0.6.0", 1)[0]

    for required in (
        "/api/v1/mcp/modeling",
        "ONTOFOUNDRY_MODELING_MCP_TOKEN",
        "tools/list",
        "MCP-Protocol-Version: 2025-11-25",
        "Accept: application/json, text/event-stream",
        "TOKEN=$(docker compose exec -T of-backend printenv ONTOFOUNDRY_MODELING_MCP_TOKEN)",
        "Authorization: Bearer ${TOKEN}",
        "offline-compose.yaml",
        "关闭计划超时自动批准",
        "plan_timeout_action",
        "odw_query_readonly",
        "不要移除 OpenDataWorks",
        "da_agent_topic",
        "da_agent_profile",
        "agent_snapshot_json",
        "升级前先发布",
        "待审批次",
    ):
        assert required in v070, required

    assert ". ./.env" not in v070
    assert "source .env" not in v070

    # Services must be started before admin MCP registration and SQL refresh.
    assert v070.index("启动两边服务") < v070.index("登记建模 MCP")
    assert v070.index("启动两边服务") < v070.index("UPDATE da_agent_topic")

    sql_match = re.search(r"```sql\n(.*?)```", v070, re.DOTALL)
    assert sql_match, "Expected SQL block in v0.7.0 migration guide"
    statements = [
        stmt.strip()
        for stmt in sql_match.group(1).split(";")
        if stmt.strip() and not all(line.strip().startswith("--") for line in stmt.strip().splitlines())
    ]
    assert len(statements) == 3, statements
    for statement in statements:
        assert "is_agent_preview = 0" in statement, statement

    # Execute the count query and verify the WHERE clause excludes preview topics.
    conn = sqlite3.connect(":memory:")
    try:
        conn.execute(
            "CREATE TABLE da_agent_topic ("
            "topic_id TEXT PRIMARY KEY, agent_id TEXT, is_agent_preview INTEGER, agent_snapshot_json TEXT)"
        )
        conn.executemany(
            "INSERT INTO da_agent_topic VALUES (?, ?, ?, ?)",
            [
                ("t_normal", "agent_ontofoundry", 0, '{"skill_folders":["ontology-discovery"]}'),
                ("t_preview", "agent_ontofoundry", 1, '{"skill_folders":["draft-skill"]}'),
                ("t_other", "agent_ontofoundry_qa", 0, '{"skill_folders":["semantic-grounding"]}'),
            ],
        )
        assert conn.execute(statements[0]).fetchone()[0] == 1
        where_clause = statements[1].split("WHERE", 1)[1].strip()
        conn.execute(
            f"UPDATE da_agent_topic AS t SET agent_snapshot_json = '{{\"skill_folders\":[\"ontology-modeling\"]}}' WHERE {where_clause}"
        )
        rows = dict(conn.execute("SELECT topic_id, agent_snapshot_json FROM da_agent_topic").fetchall())
        assert rows["t_normal"] == '{"skill_folders":["ontology-modeling"]}'
        assert rows["t_preview"] == '{"skill_folders":["draft-skill"]}'
        assert rows["t_other"] == '{"skill_folders":["semantic-grounding"]}'
    finally:
        conn.close()


def test_deployment_files_wire_modeling_mcp_token():
    for rel_path in (
        "compose.yaml",
        "scripts/offline-compose.yaml",
        "scripts/create-offline-package.sh",
    ):
        text = (REPO / rel_path).read_text(encoding="utf-8")
        assert "ONTOFOUNDRY_MODELING_MCP_TOKEN" in text, rel_path


def test_qa_agent_prompt_matches_version_number_field():
    content = (BASE / "agents/agent_ontofoundry_qa.md").read_text(encoding="utf-8")
    _, system_body = content.split("系统提示词：", 1)
    assert "version_number" in system_body
    assert "第 7 版" in system_body


def test_offline_budget_passes_for_both_skills_and_agent_prompt():
    report = offline_budget.byte_report()
    assert report["all_limits_pass"], report["limits"]
    assert report["limits"]["建模Agent系统正文"]["limit"] == 450
    assert report["limits"]["ontology-modeling入口"]["limit"] == 1100
    assert report["limits"]["semantic-grounding入口"]["limit"] == 1100
    assert report["limits"]["semantic-grounding/references/steps/ground.md"]["pass"]
    assert report["limits"]["semantic-grounding/references/steps/answer.md"]["pass"]
    assert report["limits"]["semantic-grounding/output-schema.json"]["pass"]
