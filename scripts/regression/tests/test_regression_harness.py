"""Unit tests for scripts/regression harness (stdlib only, no live Doris/DataAgent needed)."""

from __future__ import annotations

import datetime
import json
from pathlib import Path

import pytest
from regression.config import ALL_CASES, RegressionConfig, parse_env_file
from regression.doris_fixtures import (
    BEYOND_TRUNCATION_TABLE,
    DELIVERY_TICKET_TABLE,
    DORIS_V2_V3_TABLE,
    OLAP_NO_PK_TABLE,
    build_synthetic_ddl,
    validate_identifier,
)
from regression.metrics import (
    classify_tool_call,
    compute_live_write_duration,
    detect_temp_script,
    extract_ontology_metrics,
    is_write_tool_call,
    merge_conversation_metrics,
    parse_api_log_write_durations,
    parse_conversation_metrics,
    render_markdown_report,
)
from regression.runner import detect_api_mode


def test_config_rejects_port_8900():
    with pytest.raises(ValueError, match="8900"):
        RegressionConfig(api_port=8900).validate()
    with pytest.raises(ValueError, match="8900"):
        RegressionConfig(api_url="http://127.0.0.1:8900").validate()
    with pytest.raises(ValueError, match="8900"):
        RegressionConfig(dataagent_url="http://127.0.0.1:8900").validate()


def test_config_rejects_unknown_case_and_mode():
    with pytest.raises(ValueError, match="Unknown regression case"):
        RegressionConfig(cases=("nonexistent_case",)).validate()
    with pytest.raises(ValueError, match="Unsupported mode"):
        RegressionConfig(mode="invalid").validate()
    # Default config with all 6 cases validates cleanly
    RegressionConfig(cases=ALL_CASES).validate()


def test_parse_env_file_ignores_oauth_and_comments(tmp_path: Path):
    env_file = tmp_path / "api.env"
    env_file.write_text(
        "# comment\n"
        'ONTOFOUNDRY_DATAAGENT_AGENT_ID="agent_123"\n'
        "ONTOFOUNDRY_OAUTH_SECRET=secret_ignored\n"
        "ONTOFOUNDRY_DATAAGENT_WEBSITE_ID=ontofoundry\n",
        encoding="utf-8",
    )
    parsed = parse_env_file(env_file)
    assert parsed["ONTOFOUNDRY_DATAAGENT_AGENT_ID"] == "agent_123"
    assert parsed["ONTOFOUNDRY_DATAAGENT_WEBSITE_ID"] == "ontofoundry"
    assert "ONTOFOUNDRY_OAUTH_SECRET" not in parsed


def test_synthetic_ddl_covers_all_fictional_scenarios():
    ddl = build_synthetic_ddl("of_reg_synth", filler_count=3)
    assert f"`of_reg_synth`.`{DELIVERY_TICKET_TABLE}`" in ddl
    assert f"`of_reg_synth`.`{OLAP_NO_PK_TABLE}`" in ddl
    assert "DUPLICATE KEY(`event_id`, `service_code`)" in ddl
    assert f"`of_reg_synth`.`{DORIS_V2_V3_TABLE}`" in ddl
    assert "DATEV2" in ddl
    assert "DATETIMEV2(0)" in ddl
    assert "DECIMALV3(18, 4)" in ddl
    assert "LARGEINT" in ddl
    assert f"`of_reg_synth`.`{BEYOND_TRUNCATION_TABLE}`" in ddl
    assert "`aa_catalog_filler_001`" in ddl
    assert "`aa_catalog_filler_003`" in ddl

    with pytest.raises(ValueError):
        validate_identifier("bad;drop table")


def test_tool_classification_and_temp_script_detection():
    assert classify_tool_call("mcp__modeling__apply_changes", {}) == "mcp:apply_changes"
    assert classify_tool_call("add_objects_from_tables", {}) == "mcp:add_objects_from_tables"
    assert classify_tool_call("mcp__modeling__list_tables", {}) == "mcp:list_tables"
    assert classify_tool_call("bash", {"command": "python3 /opt/skills/ontology-discovery/scripts/prepare_result.py"}) == "bash:prepare_result.py"

    assert is_write_tool_call("mcp__modeling__apply_changes", {}) is True
    assert is_write_tool_call("mcp__modeling__list_tables", {}) is False
    assert is_write_tool_call("bash", {"command": "python3 /opt/skills/ontology-discovery/scripts/prepare_result.py"}) is True

    # Skill scripts are NOT temp scripts
    assert detect_temp_script("bash", {"command": "python3 /opt/skills/ontology-discovery/scripts/read_input.py"}) is None
    # Writing .md or .json is NOT a temp script
    assert detect_temp_script("write", {"path": "modeling/plan.md"}) is None
    assert detect_temp_script("write", {"path": "modeling/patch.json"}) is None
    # Writing a .py helper or running inline python IS a temp script
    assert detect_temp_script("write", {"path": "/tmp/gen_model.py"}) == "write:gen_model.py"
    assert detect_temp_script("bash", {"command": "python3 -c 'print(1)'"}) == "bash:inline-python"
    assert detect_temp_script("bash", {"command": "python3 /tmp/helper.py"}) == "bash:run-helper.py"


def test_parse_conversation_metrics_legacy_and_mcp():
    conv = {
        "messages": [
            {
                "type": "assistant",
                "task_id": "t1",
                "usage": {"input_tokens": 1000, "output_tokens": 200, "cache_read_input_tokens": 5000},
                "records": [
                    {"event_type": "turn.started"},
                    {"event_type": "tool.started"},
                    {"event_type": "tool.completed"},
                    {"event_type": "turn.started"},
                    {"event_type": "run.completed"},
                ],
                "blocks": [
                    {"type": "tool_use", "tool_id": "c1", "tool_name": "mcp__modeling__list_tables", "input": {}, "output": "ok"},
                    {"type": "tool_use", "tool_id": "c2", "tool_name": "mcp__modeling__apply_changes", "input": {}, "output": "ok"},
                    {"type": "text", "text": "已完成建模更新。"},
                ],
            }
        ]
    }
    m = parse_conversation_metrics(conv, task_id="t1")
    assert m["turns"] == 2
    assert m["tool_calls"] == 2
    assert m["write_tool_calls"] == 1
    assert m["write_tool_call_ids"] == ["c2"]
    assert m["temp_scripts_written"] == 0
    assert m["has_non_empty_reply"] is True
    assert m["usage"]["input_tokens"] == 1000
    assert compute_live_write_duration({"c2": {"started": 10.0, "completed": 13.45}}, ["c2"]) == 3.45


def test_parse_conversation_metrics_main_text_and_merge():
    conv1 = {
        "messages": [
            {
                "type": "assistant",
                "task_id": "t1",
                "usage": {"input_tokens": 500, "output_tokens": 100},
                "records": [{"event_type": "turn.started"}],
                "blocks": [{"type": "main_text", "text": "计划已写入，请确认。"}],
            }
        ]
    }
    conv2 = {
        "messages": [
            {
                "type": "assistant",
                "task_id": "t2",
                "usage": {"input_tokens": 700, "output_tokens": 250},
                "records": [{"event_type": "turn.started"}, {"event_type": "turn.started"}],
                "blocks": [
                    {"type": "tool_use", "tool_id": "c1", "tool_name": "mcp__modeling__apply_changes", "input": {}, "output": "ok"},
                    {"type": "main_text", "text": "已按计划完成。"},
                ],
            }
        ]
    }
    m1 = parse_conversation_metrics(conv1, task_id="t1")
    m2 = parse_conversation_metrics(conv2, task_id="t2")
    assert m1["has_non_empty_reply"] is True
    assert "计划已写入" in m1["_reply_text"]
    merged = merge_conversation_metrics([m1, m2])
    assert merged["turns"] == 3
    assert merged["tool_calls"] == 1
    assert merged["write_tool_calls"] == 1
    assert merged["usage"] == {"input_tokens": 1200, "output_tokens": 350}


def test_parse_api_log_write_durations(tmp_path: Path):
    log_path = tmp_path / "api.log"
    rows = [
        {
            "timestamp": "2026-12-01T10:00:05.000Z",
            "method": "GET",
            "path": "/api/v1/workspaces/w1/sessions/s1",
            "status_code": 200,
            "duration_ms": 50.0,
        },
        {
            "timestamp": "2026-12-01T10:01:00.000Z",
            "method": "POST",
            "path": "/api/v1/workspaces/w1/sessions/s1/proposals",
            "status_code": 200,
            "duration_ms": 9904.3,
        },
        {
            "timestamp": "2026-12-01T10:01:20.000Z",
            "method": "POST",
            "path": "/api/v1/mcp/modeling",
            "tool_name": "apply_changes",
            "status_code": 200,
            "duration_ms": 2450.0,
        },
        {
            "timestamp": "2026-12-01T10:01:25.000Z",
            "method": "POST",
            "path": "/api/v1/mcp/modeling",
            "tool_name": "list_tables",
            "status_code": 200,
            "duration_ms": 120.0,
        },
    ]
    log_path.write_text("\n".join(json.dumps(r) for r in rows), encoding="utf-8")

    started = datetime.datetime(2026, 12, 1, 10, 0, 0, tzinfo=datetime.UTC)
    ended = datetime.datetime(2026, 12, 1, 10, 2, 0, tzinfo=datetime.UTC)
    parsed = parse_api_log_write_durations(log_path, started_at=started, ended_at=ended, session_id="s1")
    assert len(parsed["write_requests"]) == 2
    assert parsed["max_write_call_seconds"] == 9.904


def test_extract_ontology_metrics_batch_and_draft():
    batch = {
        "items": [
            {"target_kind": "dataset", "operation": "create", "after": {"display_name": "表A", "connection_id": "c1", "snapshot_date_column": "ds"}},
            {"target_kind": "dataset", "operation": "create", "after": {"display_name": "表B", "connection_id": "c1", "snapshot_date_column": None}},
            {"target_kind": "link_type", "operation": "create", "after": {"display_name": "关联1", "data_join": {"kind": "direct"}}},
            {"target_kind": "link_type", "operation": "create", "after": {"display_name": "关联2", "data_join": None}},
        ]
    }
    bm = extract_ontology_metrics(batch=batch)
    assert bm["changes_count"] == 4
    assert bm["snapshot_columns"] == {"identified": 1, "total": 2}
    assert bm["physical_joins"] == {"identified": 1, "total": 2}

    draft = {
        "object_types": [{"id": "o1", "display_name": "工单"}],
        "datasets": [{"id": "d1", "connection_id": "c1", "snapshot_date_column": "ds"}],
        "link_types": [{"id": "l1", "data_join": {"kind": "direct"}}],
    }
    dm = extract_ontology_metrics(draft=draft, changes=[{"id": "ch1"}, {"id": "ch2"}])
    assert dm["changes_count"] == 2
    assert dm["snapshot_columns"] == {"identified": 1, "total": 1}
    assert dm["physical_joins"] == {"identified": 1, "total": 1}


def test_detect_api_mode_and_markdown_render():
    class FakeClient:
        def __init__(self, paths):
            self._paths = paths

        def request(self, path, **_kwargs):
            assert path == "/openapi.json"
            return {"paths": self._paths}

    assert detect_api_mode(FakeClient({"/api/v1/mcp/modeling": {}})) == "simplified"
    assert detect_api_mode(FakeClient({"/api/v1/workspaces/{w}/sessions/{s}/proposal-batches": {}})) == "legacy"

    md = render_markdown_report({
        "meta": {"label": "test-run", "commit": "abc123", "git_ref": "v0.6.0", "mode": "legacy", "started_at": "2026-12-01T00:00:00Z"},
        "cases": {
            "pure_qa": {
                "status": "finished",
                "wall_seconds": 12.3,
                "max_write_call_seconds": None,
                "conversation": {"turns": 1, "tool_calls": 2, "temp_scripts_written": 0},
                "ontology": {"changes_count": 0, "snapshot_columns": {"identified": 0, "total": 0}, "physical_joins": {"identified": 0, "total": 0}},
                "notes": ["zero_writes=True"],
            }
        },
    })
    assert "# 固定回归集报告（test-run）" in md
    assert "`pure_qa`" in md
    assert "zero_writes=True" in md


def test_fetch_synced_table_details_reads_items_shape():
    from regression.runner import RegressionRunner

    class FakeApi:
        def request(self, path, **_kwargs):
            assert path.endswith("/assets/synced")
            return {
                "items": [
                    {
                        "schema": "of_reg_synth",
                        "assets": {
                            "items": [
                                {
                                    "name": DELIVERY_TICKET_TABLE,
                                    "primary_key": ["ticket_id"],
                                    "columns": [{"name": "ticket_id", "type": "varchar(64)", "primary_key": True}],
                                }
                            ]
                        },
                    }
                ]
            }

    runner = RegressionRunner(RegressionConfig())
    details = runner._fetch_synced_table_details(FakeApi(), "w1", "c1")
    assert ("of_reg_synth", DELIVERY_TICKET_TABLE) in details
    assert details[("of_reg_synth", DELIVERY_TICKET_TABLE)]["primary_key"] == ["ticket_id"]
