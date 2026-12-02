"""Agent prompt, migration guide, and offline byte budget checks."""

from pathlib import Path

import offline_budget

BASE = Path(__file__).resolve().parents[1]


def test_modeling_agent_config_and_prompt():
    content = (BASE / "agents/agent_ontofoundry.md").read_text(encoding="utf-8")
    config_notes, system_body = content.split("系统提示词：", 1)

    assert "ontology-modeling" in config_notes
    assert "/api/v1/mcp/modeling" in config_notes
    assert "继续等待用户确认" in config_notes and "park" in config_notes
    assert "关闭计划超时自动批准" in config_notes

    assert "ontology-modeling" in system_body
    assert "list_changes" in system_body
    assert "批准" in system_body and "不发布" in system_body
    for removed in ("ontology-discovery", "entity-extraction", "提案"):
        assert removed not in system_body, removed


def test_migration_guide_covers_mcp_plan_timeout_and_topic_snapshot_sql():
    guide = (BASE / "迁移说明.md").read_text(encoding="utf-8")
    v070 = guide.split("## v0.6.0", 1)[0]

    for required in (
        "/api/v1/mcp/modeling",
        "建模专用令牌",
        "关闭计划超时自动批准",
        "plan_timeout_action",
        "da_agent_topic",
        "da_agent_profile",
        "agent_snapshot_json",
        "升级前先发布",
        "待审批次",
    ):
        assert required in v070, required


def test_offline_budget_passes_for_both_skills_and_agent_prompt():
    report = offline_budget.byte_report()
    assert report["all_limits_pass"], report["limits"]
    assert report["limits"]["建模Agent系统正文"]["limit"] == 450
    assert report["limits"]["ontology-modeling入口"]["limit"] == 1100
    assert report["limits"]["semantic-grounding入口"]["limit"] == 1100
    assert report["limits"]["semantic-grounding/references/steps/ground.md"]["pass"]
    assert report["limits"]["semantic-grounding/references/steps/answer.md"]["pass"]
    assert report["limits"]["semantic-grounding/output-schema.json"]["pass"]
