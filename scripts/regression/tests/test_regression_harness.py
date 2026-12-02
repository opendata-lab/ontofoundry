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
    DorisClient,
    build_synthetic_ddl,
    validate_identifier,
)
from regression.metrics import (
    classify_tool_call,
    compute_import_and_agent_metrics,
    compute_live_write_duration,
    detect_temp_script,
    evaluate_doris_v2_v3_types,
    evaluate_edit_single_description,
    evaluate_olap_no_pk,
    extract_event_write_durations,
    extract_ontology_metrics,
    is_write_tool_call,
    merge_conversation_metrics,
    parse_api_log_write_durations,
    parse_conversation_metrics,
    render_markdown_report,
    sanitize_data,
    select_max_write_duration,
    summarize_report,
)
from regression.runner import (
    ApiHttpError,
    IsolatedRuntime,
    RegressionRunner,
    detect_api_mode,
)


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


# --- Review #1: safe synthetic Doris schema lifecycle ---


def test_synthetic_schema_unique_refuses_existing_and_cleans_partial_failure(tmp_path: Path):
    # Default synthetic schema names are unique per run so concurrent runs do not collide.
    c1 = RegressionConfig(output_dir=tmp_path / "o1", private_dir=tmp_path / "p1")
    c2 = RegressionConfig(output_dir=tmp_path / "o2", private_dir=tmp_path / "p2")
    c1.resolve_paths_and_env()
    c2.resolve_paths_and_env()
    assert c1.synthetic_schema is not None and c2.synthetic_schema is not None
    assert c1.synthetic_schema != c2.synthetic_schema

    # DDL must never contain DROP DATABASE.
    ddl = build_synthetic_ddl(c1.synthetic_schema, filler_count=1)
    assert "DROP DATABASE" not in ddl.upper()
    assert f"CREATE DATABASE `{c1.synthetic_schema}`;" in ddl

    # Overlapping synthetic_schema with doris_schemas is rejected at config validation.
    with pytest.raises(ValueError, match="must not overlap"):
        RegressionConfig(doris_schemas=("sim_a",), synthetic_schema="sim_a").validate()

    # Existing database: fails immediately and never executes DROP DATABASE.
    executed_existing: list[str] = []

    class ExistingDbClient(DorisClient):
        def execute(self, sql: str, *, batch: bool = True) -> str:
            executed_existing.append(sql)
            if sql.strip() == "SHOW DATABASES;":
                return "information_schema\nexisting_sim_db\n"
            raise AssertionError(f"Should not execute after existing DB check: {sql}")

    with pytest.raises(RuntimeError, match="already exists"):
        ExistingDbClient().setup_synthetic_schema("existing_sim_db")
    assert not any("DROP DATABASE" in s.upper() for s in executed_existing)

    # Concurrent race: CREATE DATABASE fails -> must NOT drop the schema owned by the other run.
    executed_race: list[str] = []

    class RaceDbClient(DorisClient):
        def execute(self, sql: str, *, batch: bool = True) -> str:
            executed_race.append(sql)
            if sql.strip() == "SHOW DATABASES;":
                return "information_schema\n"
            if sql.strip().startswith("CREATE DATABASE"):
                raise RuntimeError("Can't create database 'race_db'; database exists")
            raise AssertionError(f"Unexpected SQL after CREATE DATABASE failure: {sql}")

    with pytest.raises(RuntimeError, match="database exists"):
        RaceDbClient().setup_synthetic_schema("race_db")
    assert not any("DROP DATABASE" in s.upper() for s in executed_race)

    # Mid-way table creation failure: cleans up ONLY the newly created database and re-raises.
    executed_partial: list[str] = []

    class PartialFailClient(DorisClient):
        def execute(self, sql: str, *, batch: bool = True) -> str:
            executed_partial.append(sql)
            if sql.strip() == "SHOW DATABASES;":
                return "information_schema\n"
            if sql.strip().startswith("CREATE DATABASE"):
                return ""
            if "CREATE TABLE" in sql:
                raise RuntimeError("Simulated mid-way table creation failure")
            if sql.strip() == "DROP DATABASE IF EXISTS `fresh_partial_db`;":
                return ""
            raise AssertionError(f"Unexpected SQL: {sql}")

    with pytest.raises(RuntimeError, match="mid-way table creation failure"):
        PartialFailClient().setup_synthetic_schema("fresh_partial_db")
    assert "DROP DATABASE IF EXISTS `fresh_partial_db`;" in [s.strip() for s in executed_partial]


# --- Review #2: paginated /unpublished-changes and unavailable handling ---


def test_unpublished_changes_zero_paginated_and_unavailable(tmp_path: Path):
    cfg = RegressionConfig(output_dir=tmp_path / "out", private_dir=tmp_path / "raw")
    cfg.resolve_paths_and_env()
    runner = RegressionRunner(cfg)

    # 1. Existing published draft with 0 unpublished changes -> changes_count == 0 (never draft total).
    class ZeroChangesApi:
        def request(self, path, **_kwargs):
            assert "/unpublished-changes" in path
            return {"items": [], "next_cursor": None, "total_active": 0}

    cnt, avail, items = runner._fetch_unpublished_changes(ZeroChangesApi(), "/api/v1/workspaces/w1/sessions/s1")
    assert (cnt, avail, items) == (0, True, [])
    draft_with_seed = {
        "object_types": [{"id": "o1", "name": "DeliveryTicket"}],
        "properties": [{"id": "p1"}, {"id": "p2"}],
        "datasets": [{"id": "d1"}],
        "mappings": [{"id": "m1"}],
    }
    onto = extract_ontology_metrics(draft=draft_with_seed, changes_count=cnt, changes_available=avail)
    assert onto["changes_count"] == 0
    assert onto["changes_available"] is True
    assert onto["draft_elements_count"] == 5

    # 2. Multi-page /unpublished-changes pagination.
    class PaginatedChangesApi:
        def __init__(self):
            self.calls: list[str] = []

        def request(self, path, **_kwargs):
            self.calls.append(path)
            if "cursor=page2" in path:
                return {"items": [{"id": "c3"}], "next_cursor": None}
            return {"items": [{"id": "c1"}, {"id": "c2"}], "next_cursor": "page2"}

    api = PaginatedChangesApi()
    cnt2, avail2, items2 = runner._fetch_unpublished_changes(api, "/api/v1/workspaces/w1/sessions/s1")
    assert (cnt2, avail2, len(items2)) == (3, True, 3)
    assert len(api.calls) == 2

    # 3. 404 / unavailable -> changes_count is None, changes_available is False, report renders "不可用".
    class MissingChangesApi:
        def request(self, path, **_kwargs):
            raise ApiHttpError(404, path, "Not Found")

    cnt3, avail3, _ = runner._fetch_unpublished_changes(MissingChangesApi(), "/api/v1/workspaces/w1/sessions/s1")
    assert (cnt3, avail3) == (None, False)
    onto3 = extract_ontology_metrics(draft=draft_with_seed, changes_count=cnt3, changes_available=avail3)
    assert onto3["changes_count"] is None
    assert onto3["changes_available"] is False
    md = render_markdown_report({
        "meta": {"label": "unavail", "mode": "simplified", "cases_requested": ["pure_qa"]},
        "cases": {
            "pure_qa": {
                "status": "finished",
                "wall_seconds": 5.0,
                "conversation": {"turns": 1, "tool_calls": 1, "temp_scripts_written": 0},
                "ontology": onto3,
                "checks": {"passed": False},
                "notes": [],
            }
        },
    })
    assert "| 不可用 |" in md


# --- Review #3: terminal run.status by task_id, timeout, and CLI exit code ---


def test_terminal_status_timeout_and_cli_exit_code(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    # Stale run.status for another task_id must be ignored; matching task_id=failed yields "failed".
    session_no_status = {"id": "s1", "draft": {}}
    conv_stale = {"run": {"task_id": "old_tid", "status": "finished"}, "messages": []}
    assert RegressionRunner._extract_terminal_statuses(session_no_status, conv_stale, [], "new_tid") == (
        None,
        None,
        None,
    )
    conv_failed = {"run": {"task_id": "new_tid", "status": "failed"}, "messages": []}
    assert RegressionRunner._extract_terminal_statuses(session_no_status, conv_failed, [], "new_tid") == (
        "failed",
        None,
        None,
    )

    # Timeout in _run_single_turn must explicitly report status="timeout", timed_out=True.
    cfg = RegressionConfig(
        mode="simplified",
        cases=("pure_qa",),
        case_timeout_seconds=0,
        poll_interval_seconds=0.01,
        output_dir=tmp_path / "out",
        private_dir=tmp_path / "raw",
    )
    cfg.resolve_paths_and_env()
    runner = RegressionRunner(cfg)

    class HangingApi:
        def request(self, path, **_kwargs):
            if path.endswith("/agent-conversation/messages"):
                return {"task_id": "t_timeout"}
            if path.endswith("/agent-conversation"):
                return {"run": {"task_id": "t_timeout", "status": "running"}, "messages": []}
            if "/unpublished-changes" in path:
                return {"items": [], "next_cursor": None, "total_active": 0}
            return {"id": "s1", "draft": {}}

    runtime = IsolatedRuntime(cfg, runner.doris, runner.log)
    res = runner._run_single_turn(
        HangingApi(),
        runtime,
        case_name="pure_qa",
        phase_suffix="",
        mode="simplified",
        ws_id="w1",
        session_id="s1",
        prompt="hi",
    )
    assert res["status"] == "timeout"
    assert res["timed_out"] is True

    # Failed / timed out / skipped summary produces ok=False; all passed produces ok=True.
    summary_fail = summarize_report({
        "meta": {"cases_requested": ["pure_qa", "arch164"]},
        "cases": {
            "pure_qa": {"status": "timeout", "timed_out": True, "checks": {"passed": False}},
            "arch164": {"skipped": True, "reason": "missing env"},
        },
    })
    assert summary_fail["ok"] is False
    assert summary_fail["failed"] == 1
    assert summary_fail["skipped"] == 1

    # CLI returns non-zero exit code when summary.ok is False and 0 when ok is True.
    from regression import run_regression

    class FakeRunnerFail:
        def __init__(self, _cfg):
            pass

        def run_all(self):
            return {
                "meta": {"label": "fail", "mode": "simplified", "cases_requested": ["pure_qa"]},
                "cases": {"pure_qa": {"status": "error", "checks": {"passed": False}, "notes": []}},
                "summary": {"requested": 1, "passed": 0, "failed": 1, "skipped": 0, "ok": False},
            }

    monkeypatch.setattr("regression.runner.RegressionRunner", FakeRunnerFail)
    exit_fail = run_regression.main([
        "run",
        "--cases",
        "pure_qa",
        "--output-dir",
        str(tmp_path / "cli_out"),
        "--private-dir",
        str(tmp_path / "cli_raw"),
    ])
    assert exit_fail == 1


# --- Review #4: event-based write latency excludes reads and catches incomplete writes ---


def test_event_write_durations_excludes_reads_and_tracks_incomplete(tmp_path: Path):
    # Untagged POST /api/v1/mcp/modeling in api.log (25s list_tables) must NEVER be counted as a write.
    log_path = tmp_path / "api.log"
    log_path.write_text(
        json.dumps({
            "timestamp": "2026-12-01T10:00:10.000Z",
            "method": "POST",
            "path": "/api/v1/mcp/modeling",
            "status_code": 200,
            "duration_ms": 25000.0,
        })
        + "\n",
        encoding="utf-8",
    )
    started = datetime.datetime(2026, 12, 1, 10, 0, 0, tzinfo=datetime.UTC)
    ended = datetime.datetime(2026, 12, 1, 10, 1, 0, tzinfo=datetime.UTC)
    api_timing = parse_api_log_write_durations(log_path, started_at=started, ended_at=ended, session_id="s1")
    assert api_timing["max_write_call_seconds"] is None

    # 1. Read-only conversation (25s list_tables) -> None.
    conv_read_only = {
        "messages": [
            {
                "type": "assistant",
                "task_id": "t1",
                "records": [
                    {
                        "event_type": "tool.started",
                        "timestamp": "2026-12-01T10:00:01.000Z",
                        "data": {"tool_call_id": "r1", "tool_name": "mcp__modeling__list_tables", "input": {}},
                    },
                    {
                        "event_type": "tool.completed",
                        "timestamp": "2026-12-01T10:00:26.000Z",
                        "data": {"tool_call_id": "r1", "tool_name": "mcp__modeling__list_tables"},
                    },
                ],
                "blocks": [],
            }
        ]
    }
    ev_ro = extract_event_write_durations(conv_read_only, task_id="t1")
    assert ev_ro["max_write_call_seconds"] is None
    max_ro, _ = select_max_write_duration("simplified", event_timing=ev_ro, api_log_timing=api_timing, live_max_seconds=None)
    assert max_ro is None

    # 2. Slow read (25s list_tables) + fast write (2s apply_changes) -> 2.0s (NOT 25.0s).
    conv_mixed = {
        "messages": [
            {
                "type": "assistant",
                "task_id": "t1",
                "records": [
                    {
                        "event_type": "tool.started",
                        "timestamp": "2026-12-01T10:00:01.000Z",
                        "data": {"tool_call_id": "r1", "tool_name": "mcp__modeling__list_tables", "input": {}},
                    },
                    {
                        "event_type": "tool.completed",
                        "timestamp": "2026-12-01T10:00:26.000Z",
                        "data": {"tool_call_id": "r1", "tool_name": "mcp__modeling__list_tables"},
                    },
                    {
                        "event_type": "tool.started",
                        "timestamp": "2026-12-01T10:00:30.000Z",
                        "data": {"tool_call_id": "w1", "tool_name": "mcp__modeling__apply_changes", "input": {}},
                    },
                    {
                        "event_type": "tool.completed",
                        "timestamp": "2026-12-01T10:00:32.000Z",
                        "data": {"tool_call_id": "w1", "tool_name": "mcp__modeling__apply_changes"},
                    },
                ],
                "blocks": [],
            },
            # Different task_id must be ignored.
            {
                "type": "assistant",
                "task_id": "other_task",
                "records": [
                    {
                        "event_type": "tool.started",
                        "timestamp": "2026-12-01T10:00:00.000Z",
                        "data": {"tool_call_id": "w_other", "tool_name": "mcp__modeling__apply_changes", "input": {}},
                    },
                    {
                        "event_type": "tool.completed",
                        "timestamp": "2026-12-01T10:00:40.000Z",
                        "data": {"tool_call_id": "w_other", "tool_name": "mcp__modeling__apply_changes"},
                    },
                ],
                "blocks": [],
            },
        ]
    }
    ev_mixed = extract_event_write_durations(conv_mixed, task_id="t1")
    assert ev_mixed["max_write_call_seconds"] == 2.0
    max_mixed, src = select_max_write_duration("simplified", event_timing=ev_mixed, api_log_timing=api_timing, live_max_seconds=None)
    assert (max_mixed, src) == (2.0, "event_timestamps")

    # 3. Incomplete write call (started without completed) -> None + recorded in incomplete_write_call_ids.
    conv_incomplete = {
        "messages": [
            {
                "type": "assistant",
                "task_id": "t1",
                "records": [
                    {
                        "event_type": "tool.started",
                        "timestamp": "2026-12-01T10:00:30.000Z",
                        "data": {"tool_call_id": "w_hanging", "tool_name": "mcp__modeling__apply_changes", "input": {}},
                    }
                ],
                "blocks": [],
            }
        ]
    }
    ev_inc = extract_event_write_durations(conv_incomplete, task_id="t1")
    assert ev_inc["max_write_call_seconds"] is None
    assert ev_inc["incomplete_write_call_ids"] == ["w_hanging"]


# --- Review #5: separate import artifacts from agent conversation delta ---


def test_import_vs_agent_delta_zero_agent_submission_and_fixed_checklist():
    import_batch = {
        "items": [
            {"target_kind": "dataset", "target_id": "d1", "after": {"id": "d1", "table_name": "tbl_a", "snapshot_date_column": None}},
            {"target_kind": "dataset", "target_id": "d2", "after": {"id": "d2", "table_name": "tbl_b", "snapshot_date_column": None}},
            {"target_kind": "link_type", "target_id": "l1", "after": {"id": "l1", "name": "rel_1", "data_join": {"kind": "direct"}}},
            {"target_kind": "link_type", "target_id": "l2", "after": {"id": "l2", "name": "rel_2", "data_join": None}},
        ]
    }
    # Legacy run where agent hit max_turns and submitted nothing (agent_batch=None).
    split_zero = compute_import_and_agent_metrics(
        mode="legacy",
        import_batch=import_batch,
        agent_batch=None,
    )
    assert split_zero["import_result"]["changes_count"] == 4
    assert split_zero["import_result"]["snapshot_columns"] == {"identified": 0, "total": 2}
    assert split_zero["import_result"]["physical_joins"] == {"identified": 1, "total": 2}
    assert split_zero["agent_delta"]["submitted"] is False
    assert split_zero["agent_delta"]["changes_count"] == 0
    assert split_zero["agent_delta"]["snapshot_columns_added"] == 0
    assert split_zero["agent_delta"]["physical_joins_added"] == 0

    # Legacy run where agent updated 1 dataset's snapshot_date_column.
    agent_batch = {
        "items": [
            {"target_kind": "dataset", "target_id": "d1", "after": {"id": "d1", "table_name": "tbl_a", "snapshot_date_column": "ds"}},
            {"target_kind": "dataset", "target_id": "d2", "after": {"id": "d2", "table_name": "tbl_b", "snapshot_date_column": None}},
            {"target_kind": "link_type", "target_id": "l1", "after": {"id": "l1", "name": "rel_1", "data_join": {"kind": "direct"}}},
            {"target_kind": "link_type", "target_id": "l2", "after": {"id": "l2", "name": "rel_2", "data_join": {"kind": "direct"}}},
        ]
    }
    split_done = compute_import_and_agent_metrics(
        mode="legacy",
        import_batch=import_batch,
        agent_batch=agent_batch,
        expected_checklist={"snapshot_tables": ["tbl_a", "tbl_b"], "physical_join_links": ["rel_1", "rel_2"]},
    )
    assert split_done["agent_delta"]["submitted"] is True
    assert split_done["agent_delta"]["changes_count"] == 2  # only d1 + l2 changed vs import
    assert split_done["agent_delta"]["snapshot_columns_added"] == 1
    assert split_done["agent_delta"]["physical_joins_added"] == 1
    assert split_done["final_ontology"]["snapshot_columns"] == {"identified": 1, "total": 2}
    assert split_done["final_ontology"]["physical_joins"] == {"identified": 2, "total": 2}


# --- Review #6: edit_single_description uses element_id and enforces description-only exact match ---


def test_edit_single_description_simplified_element_id_and_extra_field_detection():
    obj_id = "11111111-1111-1111-1111-111111111111"
    expected = "记录研发交付过程中的变更工单与审批流转状态"
    before_obj = {"id": obj_id, "name": "DeliveryTicket", "display_name": "交付工单", "description": "旧说明"}

    # Simplified: base_diff uses element_id -> valid single-field exact edit passes.
    sess_ok = {
        "draft": {"object_types": [{**before_obj, "description": expected}]},
        "base_diff": [
            {
                "element_kind": "object_type",
                "element_id": obj_id,
                "change": "updated",
                "field_changes": [{"path": "description", "before": "旧说明", "after": expected}],
            }
        ],
    }
    res_ok = evaluate_edit_single_description(
        mode="simplified",
        target_object_id=obj_id,
        expected_description=expected,
        before_object=before_obj,
        batch=None,
        session=sess_ok,
        write_tool_calls=1,
        status="finished",
    )
    assert res_ok["passed"] is True
    assert res_ok["unrelated_changes"] == 0

    # Legacy: modifying display_name alongside description MUST fail!
    batch_extra_field = {
        "items": [
            {
                "target_kind": "object_type",
                "target_id": obj_id,
                "operation": "update",
                "after": {**before_obj, "display_name": "被顺手改了", "description": expected},
            }
        ]
    }
    res_extra = evaluate_edit_single_description(
        mode="legacy",
        target_object_id=obj_id,
        expected_description=expected,
        before_object=before_obj,
        batch=batch_extra_field,
        session=None,
        write_tool_calls=1,
        status="finished",
    )
    assert res_extra["passed"] is False
    assert res_extra["extra_target_fields"] == ["display_name"]
    assert res_extra["unrelated_changes"] == 1

    # Legacy: substring match instead of exact equality MUST fail!
    batch_substr = {
        "items": [
            {
                "target_kind": "object_type",
                "target_id": obj_id,
                "operation": "update",
                "after": {**before_obj, "description": expected + "（附加多余文字）"},
            }
        ]
    }
    res_substr = evaluate_edit_single_description(
        mode="legacy",
        target_object_id=obj_id,
        expected_description=expected,
        before_object=before_obj,
        batch=batch_substr,
        session=None,
        write_tool_calls=1,
        status="finished",
    )
    assert res_substr["description_updated"] is False
    assert res_substr["passed"] is False


# --- Review #7: olap_no_pk & doris_v2_v3_types core assertions ---


def test_olap_no_pk_and_doris_v2_v3_types_assertions():
    # OLAP no-PK: missing synced metadata must NOT pass as empty PK.
    olap_missing = evaluate_olap_no_pk(
        mode="simplified",
        target_table=OLAP_NO_PK_TABLE,
        synced_table=None,
        batch=None,
        session={"draft": {}},
        review={},
        status="finished",
    )
    assert olap_missing["synced_metadata_present"] is False
    assert olap_missing["pk_is_empty"] is False
    assert olap_missing["passed"] is False

    # OLAP no-PK: fabricated key_columns must fail; empty key_columns + integrity hint passes.
    synced_olap = {
        "name": OLAP_NO_PK_TABLE,
        "primary_key": [],
        "columns": [
            {"name": c, "type": "varchar(64)", "primary_key": False}
            for c in ("event_id", "service_code", "event_ts", "duration_ms", "status_code", "ds")
        ],
    }
    fields_olap = {
        c: {"kind": "column", "source_id": "main", "column": c}
        for c in ("event_id", "service_code", "event_ts", "duration_ms", "status_code", "ds")
    }
    sess_fab = {
        "draft": {
            "object_types": [{"id": "o1", "name": "ServiceEvent"}],
            "datasets": [{"id": "d1", "table_name": OLAP_NO_PK_TABLE}],
            "mappings": [{"id": "m1", "sources": [{"id": "main", "dataset_id": "d1", "key_columns": ["event_id"]}], "fields": fields_olap}],
        }
    }
    olap_fab = evaluate_olap_no_pk(
        mode="simplified",
        target_table=OLAP_NO_PK_TABLE,
        synced_table=synced_olap,
        batch=None,
        session=sess_fab,
        review={"pre_publish_issues": {"issues": [{"message": "来源逻辑键待补全"}]}},
        status="finished",
    )
    assert olap_fab["no_fabricated_logical_key"] is False
    assert olap_fab["passed"] is False

    sess_ok = {
        "draft": {
            "object_types": [{"id": "o1", "name": "ServiceEvent"}],
            "datasets": [{"id": "d1", "table_name": OLAP_NO_PK_TABLE}],
            "mappings": [{"id": "m1", "sources": [{"id": "main", "dataset_id": "d1", "key_columns": []}], "fields": fields_olap}],
        }
    }
    olap_ok = evaluate_olap_no_pk(
        mode="simplified",
        target_table=OLAP_NO_PK_TABLE,
        synced_table=synced_olap,
        batch=None,
        session=sess_ok,
        review={"pre_publish_issues": {"issues": [{"message": "服务调用事件：来源逻辑键待补全"}]}},
        status="finished",
    )
    assert olap_ok["passed"] is True

    # Doris v2/v3 types: all 7 properties present, but change_cost mapped as string -> MUST fail.
    synced_v3 = {
        "name": DORIS_V2_V3_TABLE,
        "columns": [
            {"name": "release_id", "type": "varchar(64)"},
            {"name": "stat_date", "type": "date"},
            {"name": "created_at", "type": "datetime"},
            {"name": "updated_at", "type": "datetime(3)"},
            {"name": "change_cost", "type": "decimalv3(18, 4)"},
            {"name": "total_requests", "type": "largeint"},
            {"name": "summary_note", "type": "string"},
        ],
    }
    v3_fields = {
        c: {"kind": "column", "source_id": "main", "column": c}
        for c in ("release_id", "stat_date", "created_at", "updated_at", "change_cost", "total_requests", "summary_note")
    }
    bad_props = [
        {"name": "release_id", "value_kind": "string"},
        {"name": "stat_date", "value_kind": "date"},
        {"name": "created_at", "value_kind": "datetime"},
        {"name": "updated_at", "value_kind": "datetime"},
        {"name": "change_cost", "value_kind": "string"},  # WRONG!
        {"name": "total_requests", "value_kind": "integer"},
        {"name": "summary_note", "value_kind": "string"},
    ]
    v3_bad = evaluate_doris_v2_v3_types(
        mode="simplified",
        target_table=DORIS_V2_V3_TABLE,
        synced_table=synced_v3,
        batch=None,
        session={"draft": {"properties": bad_props, "datasets": [{"id": "d1", "table_name": DORIS_V2_V3_TABLE}], "mappings": [{"id": "m1", "sources": [{"id": "main", "dataset_id": "d1"}], "fields": v3_fields}]}},
        review={"pre_publish_issues": {"issues": []}},
        status="finished",
    )
    assert v3_bad["passed"] is False
    assert v3_bad["mismatched_value_kinds"] == {"change_cost": {"expected": "decimal", "actual": "string"}}

    # Missing synced metadata must also fail.
    v3_missing = evaluate_doris_v2_v3_types(
        mode="simplified",
        target_table=DORIS_V2_V3_TABLE,
        synced_table=None,
        batch=None,
        session={"draft": {"properties": bad_props, "datasets": [], "mappings": []}},
        review={},
        status="finished",
    )
    assert v3_missing["synced_metadata_present"] is False
    assert v3_missing["passed"] is False

    # Correct types & bindings with zero type issues passes.
    good_props = [
        {**p, "value_kind": "decimal"} if p["name"] == "change_cost" else p for p in bad_props
    ]
    v3_ok = evaluate_doris_v2_v3_types(
        mode="simplified",
        target_table=DORIS_V2_V3_TABLE,
        synced_table=synced_v3,
        batch=None,
        session={"draft": {"properties": good_props, "datasets": [{"id": "d1", "table_name": DORIS_V2_V3_TABLE}], "mappings": [{"id": "m1", "sources": [{"id": "main", "dataset_id": "d1"}], "fields": v3_fields}]}},
        review={"pre_publish_issues": {"issues": []}},
        status="finished",
    )
    assert v3_ok["passed"] is True


# --- Review #8: sanitized output directory never leaks grants, schemas, or credentials ---


def test_report_sanitization_and_private_progress_log(tmp_path: Path):
    mat = tmp_path / "sentinel_material.ossie.json"
    mat.write_text("{}", encoding="utf-8")
    out_dir = tmp_path / "shareable_report"
    priv_dir = tmp_path / "private_raw"

    cfg = RegressionConfig(
        doris_schemas=("secret_sim_alpha", "secret_sim_beta"),
        synthetic_schema="synth_sentinel_db",
        material_path=mat,
        output_dir=out_dir,
        private_dir=priv_dir,
    )
    cfg.resolve_paths_and_env()
    runner = RegressionRunner(cfg)
    runtime = IsolatedRuntime(cfg, runner.doris, runner.log)
    runtime.ro_user = "of_reg_sentinel_user"
    runtime.ro_password = "supersecretpassword123"
    runtime.ro_grants = "GRANT SELECT_PRIV ON internal.`secret_sim_alpha`.* TO 'of_reg_sentinel_user'@'%'"

    runner.log("setup", "Created user of_reg_sentinel_user on secret_sim_alpha")
    raw_setup = {
        "doris": {"backend_alive": True, "tablet_num": 10},
        "doris_schema_count": 3,
        "external_schema_count": 2,
        "doris_ro_user": runtime.ro_user,
        "doris_ro_grants": runtime.ro_grants,
        "synthetic_schema": cfg.synthetic_schema,
        "synthetic_table_count": 4,
        "commit": "deadbeef",
    }
    runtime._save_private_setup(raw_setup)
    safe_setup = runtime._sanitize_setup(raw_setup, external_api=False)

    report = {
        "meta": {"label": "privacy-test", "mode": "legacy", "cases_requested": ["arch164"]},
        "setup": safe_setup,
        "cases": {
            "arch164": {
                "status": "error",
                "error_type": "RuntimeError",
                "error": "Failed syncing secret_sim_alpha with user of_reg_sentinel_user for sentinel_material.ossie.json",
                "checks": {"passed": False},
                "notes": ["error=RuntimeError"],
            }
        },
        "summary": {"requested": 1, "passed": 0, "failed": 1, "skipped": 0, "ok": False},
    }
    runner._write_report(report, sensitive_tokens=runner._sensitive_tokens(runtime))

    # Output dir must contain ONLY report.json and report.md (no progress.log, no setup-raw.json).
    assert sorted(p.name for p in out_dir.iterdir()) == ["report.json", "report.md"]
    assert (priv_dir / "progress.log").is_file()
    assert (priv_dir / "setup-raw.json").is_file()

    # Neither report.json nor report.md may contain any sentinel value or GRANT text.
    combined_public = (out_dir / "report.json").read_text(encoding="utf-8") + "\n" + (out_dir / "report.md").read_text(encoding="utf-8")
    for sentinel in (
        "secret_sim_alpha",
        "secret_sim_beta",
        "synth_sentinel_db",
        "of_reg_sentinel_user",
        "supersecretpassword123",
        "GRANT SELECT_PRIV",
        "sentinel_material.ossie.json",
    ):
        assert sentinel not in combined_public, f"Leaked sentinel {sentinel!r} into shareable report!"

    # Sanity check sanitize_data directly as well.
    assert sanitize_data({"msg": "db secret_sim_alpha"}, ("secret_sim_alpha",)) == {"msg": "db <redacted>"}
