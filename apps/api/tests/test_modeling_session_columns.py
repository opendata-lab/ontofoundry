from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from uuid import uuid4

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import JSON, DateTime, create_engine, inspect, text, update

from ontofoundry_api.database import Base, build_session_factory
from ontofoundry_api.db_models import ModelingSessionRecord, WorkspaceRecord
from ontofoundry_api.domain.models import OntologyDraft
from ontofoundry_api.services.demo import DEMO_WORKSPACE_ID
from ontofoundry_api.services.errors import ServiceError
from ontofoundry_api.services.sessions import revise, session_data

MIGRATION = (
    Path(__file__).parents[1]
    / "src"
    / "ontofoundry_api"
    / "alembic"
    / "versions"
    / "20260921_000001_modeling_session_dataagent_columns.py"
)


@pytest.fixture
def session_factory(tmp_path):
    engine = create_engine(f"sqlite+pysqlite:///{tmp_path / 'model.db'}")
    Base.metadata.create_all(engine)
    factory = build_session_factory(engine)
    with factory() as db:
        # revise() locks the workspace row before touching the session.
        db.add(WorkspaceRecord(id=str(DEMO_WORKSPACE_ID), slug="fiction_columns", name="虚构字段空间", created_by="test-user"))
        db.commit()
    yield factory
    engine.dispose()


def _new_record() -> ModelingSessionRecord:
    workspace_id = str(DEMO_WORKSPACE_ID)
    return ModelingSessionRecord(
        id=str(uuid4()),
        workspace_id=workspace_id,
        created_by="test-user",
        title="显式字段测试",
        draft_json=OntologyDraft(
            workspace_id=workspace_id, schema_version="core-1"
        ).model_dump(mode="json"),
        base_version_sha256="0" * 64,
        draft_sha256="0" * 64,
    )


def _load_migration():
    spec = importlib.util.spec_from_file_location("modeling_session_columns", MIGRATION)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_new_session_has_dataagent_topic_id_and_omits_dropped_run_columns(session_factory):
    with session_factory() as db:
        item = _new_record()
        db.add(item)
        db.commit()
        db.refresh(item)
        assert item.dataagent_topic_id is None
        projected = session_data(item)
        assert projected["dataagent_topic_id"] is None
        for dropped in (
            "task_status",
            "task_detail",
            "dataagent_task_id",
            "dataagent_task_mode",
            "dataagent_run_token",
            "uploaded_material_ids",
            "last_result_task_id",
            "result_state",
            "result_warnings",
            "result_claimed_at",
            "mode",
            "material_ids",
            "table_scope",
            "linked_tables",
        ):
            assert dropped not in projected


def test_revise_cas_rejects_revision_changed_by_another_transaction(session_factory):
    with session_factory() as setup_db:
        item = _new_record()
        setup_db.add(item)
        setup_db.commit()
        item_id = item.id

    with session_factory() as stale_db:
        stale_item = stale_db.get(ModelingSessionRecord, item_id)
        assert stale_item is not None

        with session_factory() as concurrent_db:
            concurrent_db.execute(
                update(ModelingSessionRecord)
                .where(ModelingSessionRecord.id == item_id)
                .values(title="并发标题", revision=stale_item.revision + 1)
            )
            concurrent_db.commit()

        with pytest.raises(ServiceError) as exc_info:
            revise(
                stale_db,
                stale_item,
                stale_item.revision,
                draft_json=stale_item.draft_json,
            )

    assert exc_info.value.status_code == 409


def test_migration_backfills_existing_rows_and_can_downgrade(tmp_path):
    migration = _load_migration()
    assert migration.revision == "20260921_000001"
    assert migration.down_revision == "20260916_000001"

    engine = create_engine(f"sqlite+pysqlite:///{tmp_path / 'migration.db'}")
    with engine.begin() as connection:
        connection.execute(
            text("CREATE TABLE modeling_sessions (id VARCHAR(36) PRIMARY KEY)")
        )
        connection.execute(
            text("INSERT INTO modeling_sessions (id) VALUES (:id)"),
            {"id": "existing-session"},
        )

        context = MigrationContext.configure(connection)
        migration.op = Operations(context)
        migration.upgrade()

        row = (
            connection.execute(
                text(
                    """
                SELECT dataagent_topic_id, dataagent_task_id, dataagent_task_mode,
                       dataagent_run_token, uploaded_material_ids,
                       last_result_task_id, result_state, result_warnings,
                       result_claimed_at
                FROM modeling_sessions
                WHERE id = :id
                """
                ),
                {"id": "existing-session"},
            )
            .mappings()
            .one()
        )
        assert row["dataagent_topic_id"] is None
        assert row["dataagent_task_id"] is None
        assert row["dataagent_task_mode"] == ""
        assert row["dataagent_run_token"] is None
        assert json.loads(row["uploaded_material_ids"]) == []
        assert row["last_result_task_id"] is None
        assert row["result_state"] == ""
        assert json.loads(row["result_warnings"]) == []
        assert row["result_claimed_at"] is None
        assert all(
            row[name] is not None
            for name in (
                "dataagent_task_mode",
                "uploaded_material_ids",
                "result_state",
                "result_warnings",
            )
        )

        columns = {
            column["name"]: column
            for column in inspect(connection).get_columns("modeling_sessions")
        }
        assert columns["dataagent_topic_id"]["type"].length == 64
        assert columns["dataagent_task_id"]["type"].length == 64
        assert columns["dataagent_task_mode"]["type"].length == 8
        assert columns["dataagent_run_token"]["type"].length == 32
        assert isinstance(columns["uploaded_material_ids"]["type"], JSON)
        assert columns["last_result_task_id"]["type"].length == 64
        assert columns["result_state"]["type"].length == 20
        assert isinstance(columns["result_warnings"]["type"], JSON)
        assert isinstance(columns["result_claimed_at"]["type"], DateTime)
        assert {name: columns[name]["nullable"] for name in columns if name != "id"} == {
            "dataagent_topic_id": True,
            "dataagent_task_id": True,
            "dataagent_task_mode": False,
            "dataagent_run_token": True,
            "uploaded_material_ids": False,
            "last_result_task_id": True,
            "result_state": False,
            "result_warnings": False,
            "result_claimed_at": True,
        }

        migration.downgrade()
        assert {
            column["name"]
            for column in inspect(connection).get_columns("modeling_sessions")
        } == {"id"}
