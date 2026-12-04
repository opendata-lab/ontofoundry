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

    skill_dir = BASE / "skills/ontology-modeling"
    skill = (skill_dir / "SKILL.md").read_text(encoding="utf-8")
    method = skill.split("导入或接手已有草稿后：", 1)[1].split("专题方法：", 1)[0]
    assert method.index("list_changes") < method.index("分页读表结构")
    assert "待核对总览" in method and "按类读完" in method
    assert "原样提交" in method and "apply_op" in method and "写后重读总览" in method
    assert "连接候选" in method
    assert "不为连表新增外键属性" in method and "不发提问卡" in method
    assert "关系重化" in method and "新观测映射" in method
    assert "只放这部分" in method
    assert "recommended:true" in skill and "先不执行" in skill
    assert "新外键属性" not in skill

    principles = (skill_dir / "references/principles.md").read_text(encoding="utf-8")
    assert "本体建模不需要外键属性" in principles
    assert "不发提问卡" in principles
    assert "新外键属性" not in principles
    assert "新建观测映射" in principles
    option_match = re.search(r'`(\{"label":"先不执行"[^`]+\})`', principles)
    assert option_match, "Expected AskUserQuestion recommended option JSON example in principles.md"
    option_example = json.loads(option_match.group(1))
    assert option_example["label"] == "先不执行"
    assert option_example["recommended"] is True

    # Tool usage guidance stays once in SKILL.md, not repeated in reference docs.
    for ref in sorted((skill_dir / "references").glob("*.md")):
        ref_text = ref.read_text(encoding="utf-8")
        assert "apply_op" not in ref_text, ref.name
        assert "list_changes" not in ref_text, ref.name

    # Judgment rules preserved; tool-validated rules removed.
    types_and_links = (skill_dir / "references/types-and-links.md").read_text(encoding="utf-8")
    tables = (skill_dir / "references/tables-and-mappings.md").read_text(encoding="utf-8")
    metrics = (skill_dir / "references/metrics-and-rules.md").read_text(encoding="utf-8")
    instances = (skill_dir / "references/instances.md").read_text(encoding="utf-8")

    assert "改名用修改" in types_and_links
    assert "尚未同步的表" in tables and "无列清单" in tables
    assert "引文在原文中存在" in instances and "蕴含" in instances
    assert "绑库需要独立关系表" not in tables
    assert "同一数据集" not in metrics


_WRITE_PARAM_PROSE_ALLOWLIST = frozenset({"description", "source", "sum"})


def _generated_write_param_tokens() -> set[str]:
    """Derive write parameter field names & enum/const literals directly from apply_changes schemas."""
    import sys

    api_src = str(REPO / "apps/api/src")
    if api_src not in sys.path:
        sys.path.insert(0, api_src)
    from ontofoundry_api.domain.models import ELEMENT_MODELS
    from ontofoundry_api.services.mcp_modeling import ApplyChangesInput
    from pydantic import TypeAdapter

    tokens: set[str] = set()

    def collect(node) -> None:
        if isinstance(node, dict):
            props = node.get("properties")
            if isinstance(props, dict):
                for key, val in props.items():
                    tokens.add(key)
                    collect(val)
            for enum_val in node.get("enum") or ():
                if isinstance(enum_val, str):
                    tokens.add(enum_val)
            if isinstance(node.get("const"), str):
                tokens.add(node["const"])
            for key, val in node.items():
                if key != "properties":
                    collect(val)
        elif isinstance(node, list):
            for entry in node:
                collect(entry)

    collect(ApplyChangesInput.model_json_schema())
    for model in ELEMENT_MODELS.values():
        collect(TypeAdapter(model).json_schema())
    return {
        t
        for t in tokens
        if len(t) >= 3 and re.fullmatch(r"[a-z][a-z0-9_]*", t) and t not in _WRITE_PARAM_PROSE_ALLOWLIST
    }


def _strip_frontmatter(text: str) -> str:
    if text.startswith("---\n"):
        parts = text.split("---\n", 2)
        if len(parts) == 3:
            return parts[2]
    return text


def _find_write_param_violations(text: str, forbidden: set[str]) -> list[str]:
    body = _strip_frontmatter(text)
    # Strip markdown link destinations and the AskUserQuestion UI card JSON snippet.
    cleaned = re.sub(r"\]\([^)]+\)", "]()", body)
    cleaned = re.sub(r'`\{"label":"先不执行"[^`]+\}`', "", cleaned)
    return [
        token
        for token in sorted(forbidden)
        if re.search(rf"(?<![A-Za-z0-9_]){re.escape(token)}(?![A-Za-z0-9_])", cleaned, re.IGNORECASE)
    ]


def test_modeling_skill_forbids_write_param_spellings():
    forbidden = _generated_write_param_tokens()
    assert {
        "dataset_id",
        "connection_id",
        "source_key",
        "target_key",
        "mapping_table",
        "snapshot_date_column",
    } <= forbidden
    assert {"dataset_id", "connection_id"} <= set(
        _find_write_param_violations("数据集写入时填写 dataset_id、connection_id", forbidden)
    )

    skill_dir = BASE / "skills/ontology-modeling"
    docs = [skill_dir / "SKILL.md", *sorted((skill_dir / "references").glob("*.md"))]
    for doc in docs:
        hits = _find_write_param_violations(doc.read_text(encoding="utf-8"), forbidden)
        assert not hits, f"{doc.name} contains write param spellings: {hits}"


def _rule_clauses(text: str) -> set[str]:
    body = _strip_frontmatter(text)
    body = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", body)
    clauses: set[str] = set()
    for line in body.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or set(stripped) <= {"|", "-", " ", ":"}:
            continue
        for part in re.split(r"[。；;！？\n]+", stripped):
            norm = re.sub(r"[`*_~>|:\-—，,、（）()“”\"'‘’\s\[\]{}]+", "", part).casefold()
            if len(norm) >= 12:
                clauses.add(norm)
    return clauses


def test_modeling_skill_has_no_cross_file_duplicate_rules():
    skill_dir = BASE / "skills/ontology-modeling"
    docs = [skill_dir / "SKILL.md", *sorted((skill_dir / "references").glob("*.md"))]
    clauses_by_file = {
        doc.relative_to(skill_dir).as_posix(): _rule_clauses(doc.read_text(encoding="utf-8"))
        for doc in docs
    }
    names = list(clauses_by_file)
    for i, left in enumerate(names):
        for right in names[i + 1 :]:
            exact_dups = clauses_by_file[left] & clauses_by_file[right]
            assert not exact_dups, f"Duplicate rule clauses across {left} and {right}: {exact_dups}"
            sub_dups = [
                (a, b)
                for a in clauses_by_file[left]
                for b in clauses_by_file[right]
                if (len(a) >= 14 and a in b) or (len(b) >= 14 and b in a)
            ]
            assert not sub_dups, f"Overlapping rule clauses across {left} and {right}: {sub_dups}"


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
