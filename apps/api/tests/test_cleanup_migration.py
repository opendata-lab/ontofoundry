"""Exercise the 20261202_000001 cleanup migration on SQLite and disposable PostgreSQL."""

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from test_core1_cutover import postgres_cutover_database as _postgres_cutover_database

from ontofoundry_api.db_models import ImportRecord, ModelingSessionRecord

postgres_cutover_database = _postgres_cutover_database

EXPECTED_SQLITE_DRAFT = {
    "schema_version": "core-1",
    "object_types": [
        {
            "id": "obj-1",
            "name": "fictional_order",
            "display_name": "虚构订单",
            "description": "升级前已接受的未发布对象",
        }
    ],
    "properties": [
        {
            "id": "prop-1",
            "owner_type_id": "obj-1",
            "name": "order_no",
            "display_name": "订单号",
            "value_kind": "string",
        }
    ],
}
EXPECTED_SQLITE_REPORT = {
    "adapter": "ontofoundry-core-1",
    "summary": {"converted": 2, "dropped": 1, "errors": 0},
    "items": [
        {
            "id": "rep-1",
            "outcome": "dropped",
            "construct": "Evidence.material",
            "message": "虚构导入报告条目：材料哈希缺失",
        }
    ],
}
EXPECTED_SQLITE_CONVERTED = {
    "schema_version": "core-1",
    "object_types": [{"id": "obj-1", "name": "fictional_order"}],
}
EXPECTED_SQLITE_PREVIEW = {
    "written_count": 2,
    "dropped_count": 1,
}

EXPECTED_PG_DRAFT = {
    "schema_version": "core-1",
    "object_types": [
        {
            "id": "pg-obj",
            "name": "fictional_pg_order",
            "display_name": "虚构升级订单",
            "description": "PostgreSQL 升级前已接受修改",
        }
    ],
    "properties": [
        {
            "id": "pg-prop",
            "owner_type_id": "pg-obj",
            "name": "order_no",
            "display_name": "订单号",
            "value_kind": "string",
        }
    ],
}
EXPECTED_PG_REPORT = {
    "adapter": "ontofoundry-core-1",
    "summary": {"converted": 1, "dropped": 1, "errors": 0},
    "items": [
        {
            "id": "pg-rep-1",
            "outcome": "dropped",
            "construct": "Rule",
            "message": "虚构 PostgreSQL 导入报告正文",
        }
    ],
}
EXPECTED_PG_CONVERTED = {
    "schema_version": "core-1",
    "object_types": [{"id": "pg-obj", "name": "fictional_pg_order"}],
}
EXPECTED_PG_PREVIEW = {
    "written_count": 1,
    "dropped_count": 1,
}

MIGRATION_PATH = (
    Path(__file__).parents[1]
    / "src/ontofoundry_api/alembic/versions/"
    "20261202_000001_drop_legacy_proposals_and_session_columns.py"
)


def _load_migration():
    spec = importlib.util.spec_from_file_location("cleanup_migration", MIGRATION_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _exec_statements(conn, sql: str) -> None:
    for statement in sql.split(";"):
        stmt = statement.strip()
        if stmt:
            conn.exec_driver_sql(stmt)


def _create_legacy_sqlite_schema(conn) -> None:
    _exec_statements(
        conn,
        """
        CREATE TABLE users (
            id VARCHAR(36) PRIMARY KEY,
            username VARCHAR(255) NOT NULL
        );
        CREATE TABLE workspaces (
            id VARCHAR(36) PRIMARY KEY,
            slug VARCHAR(120) NOT NULL,
            name VARCHAR(120) NOT NULL
        );
        CREATE TABLE materials (
            id VARCHAR(36) PRIMARY KEY,
            workspace_id VARCHAR(36) NOT NULL REFERENCES workspaces(id)
        );
        CREATE TABLE modeling_sessions (
            id VARCHAR(36) PRIMARY KEY,
            workspace_id VARCHAR(36) NOT NULL REFERENCES workspaces(id),
            created_by VARCHAR(36) NOT NULL REFERENCES users(id),
            personal_owner_id VARCHAR(36) REFERENCES users(id),
            human_batch_id VARCHAR(36),
            published_revision INTEGER,
            abandoned_at DATETIME,
            abandoned_by VARCHAR(36),
            title VARCHAR(240) NOT NULL,
            base_version_id VARCHAR(36),
            revision INTEGER NOT NULL DEFAULT 0,
            draft_json JSON NOT NULL,
            base_version_sha256 VARCHAR(64) NOT NULL,
            draft_sha256 VARCHAR(64) NOT NULL,
            run_manifest_json JSON,
            candidates_json JSON NOT NULL DEFAULT '[]',
            material_ids JSON NOT NULL DEFAULT '[]',
            table_scope VARCHAR(16) NOT NULL DEFAULT 'all',
            linked_tables JSON NOT NULL DEFAULT '[]',
            mode VARCHAR(8) NOT NULL DEFAULT 'model',
            task_status VARCHAR(24) NOT NULL DEFAULT 'idle',
            task_detail TEXT NOT NULL DEFAULT '',
            dataagent_topic_id VARCHAR(64),
            dataagent_task_id VARCHAR(64),
            dataagent_task_mode VARCHAR(8) NOT NULL DEFAULT '',
            dataagent_run_token VARCHAR(32),
            uploaded_material_ids JSON NOT NULL DEFAULT '[]',
            last_result_task_id VARCHAR(64),
            result_state VARCHAR(20) NOT NULL DEFAULT '',
            result_warnings JSON NOT NULL DEFAULT '[]',
            result_claimed_at DATETIME,
            updated_at DATETIME NOT NULL,
            CONSTRAINT uq_modeling_sessions_ws_id UNIQUE (workspace_id, id),
            CONSTRAINT uq_personal_session UNIQUE (workspace_id, personal_owner_id)
        );
        CREATE TABLE proposal_batches (
            id VARCHAR(36) PRIMARY KEY,
            workspace_id VARCHAR(36) NOT NULL REFERENCES workspaces(id),
            session_id VARCHAR(36) NOT NULL,
            dataagent_task_id VARCHAR(64),
            run_token VARCHAR(128) NOT NULL,
            schema_version VARCHAR(64) NOT NULL,
            base_version_id VARCHAR(36),
            base_version_sha256 VARCHAR(64) NOT NULL,
            source_session_revision INTEGER NOT NULL,
            source_draft_sha256 VARCHAR(64) NOT NULL,
            material_manifest_json JSON,
            producer_json JSON,
            result_sha256 VARCHAR(64) NOT NULL,
            status VARCHAR(16) NOT NULL,
            error_json JSON,
            created_at DATETIME,
            CONSTRAINT uq_batch_run UNIQUE (workspace_id, session_id, run_token),
            CONSTRAINT uq_batch_result UNIQUE (workspace_id, session_id, result_sha256),
            CONSTRAINT uq_batch_scope UNIQUE (workspace_id, session_id, id),
            CONSTRAINT fk_batch_session FOREIGN KEY (workspace_id, session_id)
                REFERENCES modeling_sessions(workspace_id, id)
        );
        CREATE TABLE proposal_items (
            id VARCHAR(36) PRIMARY KEY,
            batch_id VARCHAR(36) NOT NULL,
            workspace_id VARCHAR(36) NOT NULL,
            session_id VARCHAR(36) NOT NULL,
            ordinal INTEGER NOT NULL,
            client_ref VARCHAR(80),
            atomic_group_id VARCHAR(36),
            fingerprint VARCHAR(64) NOT NULL,
            operation VARCHAR(8) NOT NULL,
            target_kind VARCHAR(24) NOT NULL,
            target_id VARCHAR(36) NOT NULL,
            expected_instance_revision INTEGER,
            accepted_instance_revision INTEGER,
            expected_target_hash VARCHAR(64),
            before_json JSON,
            after_json JSON,
            field_changes_json JSON,
            evidence_json JSON,
            reason TEXT,
            status_reason TEXT,
            status VARCHAR(16) NOT NULL DEFAULT 'pending',
            decided_by VARCHAR(36) REFERENCES users(id),
            decided_at DATETIME,
            accepted_revision INTEGER,
            created_at DATETIME,
            CONSTRAINT uq_item_ordinal UNIQUE (batch_id, ordinal),
            CONSTRAINT uq_item_fingerprint UNIQUE (batch_id, fingerprint),
            CONSTRAINT uq_item_scope UNIQUE (workspace_id, session_id, batch_id, id),
            CONSTRAINT fk_item_batch FOREIGN KEY (workspace_id, session_id, batch_id)
                REFERENCES proposal_batches(workspace_id, session_id, id)
        );
        CREATE TABLE proposal_item_dependencies (
            workspace_id VARCHAR(36) NOT NULL,
            session_id VARCHAR(36) NOT NULL,
            batch_id VARCHAR(36) NOT NULL,
            item_id VARCHAR(36) NOT NULL,
            depends_on_item_id VARCHAR(36) NOT NULL,
            PRIMARY KEY (item_id, depends_on_item_id)
        );
        CREATE TABLE proposal_decision_requests (
            id VARCHAR(36) PRIMARY KEY,
            workspace_id VARCHAR(36) NOT NULL,
            session_id VARCHAR(36) NOT NULL,
            idempotency_key VARCHAR(64) NOT NULL,
            request_sha256 VARCHAR(64) NOT NULL,
            expected_session_revision INTEGER NOT NULL,
            result_session_revision INTEGER NOT NULL,
            response_json JSON NOT NULL,
            actor_id VARCHAR(36) NOT NULL REFERENCES users(id),
            created_at DATETIME
        );
        CREATE TABLE proposal_decision_items (
            workspace_id VARCHAR(36) NOT NULL,
            session_id VARCHAR(36) NOT NULL,
            request_id VARCHAR(36) NOT NULL,
            batch_id VARCHAR(36) NOT NULL,
            item_id VARCHAR(36) NOT NULL,
            decision VARCHAR(8) NOT NULL,
            PRIMARY KEY (request_id, item_id)
        );
        CREATE TABLE session_material_imports (
            id VARCHAR(36) PRIMARY KEY,
            session_id VARCHAR(36) NOT NULL REFERENCES modeling_sessions(id) ON DELETE CASCADE,
            material_sha256 VARCHAR(64) NOT NULL,
            report_json JSON NOT NULL,
            batch_id VARCHAR(36) REFERENCES proposal_batches(id) ON DELETE SET NULL,
            CONSTRAINT uq_session_material_import UNIQUE (session_id, material_sha256)
        );
        CREATE TABLE element_save_requests (
            id VARCHAR(36) PRIMARY KEY,
            workspace_id VARCHAR(36) NOT NULL,
            session_id VARCHAR(36) NOT NULL,
            idempotency_key VARCHAR(64) NOT NULL,
            request_sha256 VARCHAR(64) NOT NULL,
            response_json JSON NOT NULL,
            actor_id VARCHAR(36) NOT NULL REFERENCES users(id),
            created_at DATETIME NOT NULL
        );
        CREATE TABLE ontology_imports (
            id VARCHAR(36) PRIMARY KEY,
            workspace_id VARCHAR(36) NOT NULL REFERENCES workspaces(id),
            created_by VARCHAR(36) NOT NULL REFERENCES users(id),
            adapter VARCHAR(64) NOT NULL,
            filename VARCHAR(240) NOT NULL,
            raw_sha256 VARCHAR(64) NOT NULL,
            raw_artifact TEXT NOT NULL,
            material_id VARCHAR(36) REFERENCES materials(id),
            formatted_sha256 VARCHAR(64),
            report_json JSON NOT NULL,
            converted_json JSON NOT NULL,
            preview_json JSON NOT NULL,
            content_sha256 VARCHAR(64) NOT NULL,
            base_version_id VARCHAR(36),
            base_version_sha256 VARCHAR(64) NOT NULL,
            session_id VARCHAR(36),
            batch_id VARCHAR(36) REFERENCES proposal_batches(id),
            confirmation_sha256 VARCHAR(64),
            completions_json JSON NOT NULL,
            created_at DATETIME NOT NULL,
            FOREIGN KEY (workspace_id, session_id)
                REFERENCES modeling_sessions(workspace_id, id),
            CONSTRAINT uq_import_session UNIQUE (session_id)
        );
        CREATE INDEX ix_ontology_imports_workspace_id ON ontology_imports(workspace_id);
        CREATE TABLE change_events (
            id VARCHAR(36) PRIMARY KEY,
            workspace_id VARCHAR(36) NOT NULL REFERENCES workspaces(id),
            session_id VARCHAR(36) NOT NULL,
            FOREIGN KEY (workspace_id, session_id)
                REFERENCES modeling_sessions(workspace_id, id)
        );
        """
    )


def _decode_json(value):
    return json.loads(value) if isinstance(value, str) else value


def _seed_base_rows(conn) -> None:
    _exec_statements(
        conn,
        """
        INSERT INTO users (id, username) VALUES ('u-1', 'fictional_user');
        INSERT INTO workspaces (id, slug, name) VALUES ('ws-1', 'fictional-space', '虚构空间');
        INSERT INTO materials (id, workspace_id) VALUES ('mat-1', 'ws-1');
        """,
    )
    conn.execute(
        sa.text(
            """
            INSERT INTO modeling_sessions (
                id, workspace_id, created_by, personal_owner_id, title, revision,
                draft_json, base_version_sha256, draft_sha256, dataagent_topic_id,
                mode, table_scope, linked_tables, task_status, updated_at
            ) VALUES (
                'sess-active', 'ws-1', 'u-1', 'u-1', '虚构活跃会话', 3,
                :active_draft,
                'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa',
                'bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb',
                'topic-42', 'model', 'selected', '[{"table":"fictional_orders"}]',
                'idle', '2026-12-01T10:00:00Z'
            )
            """
        ),
        {"active_draft": json.dumps(EXPECTED_SQLITE_DRAFT, ensure_ascii=False)},
    )
    _exec_statements(
        conn,
        """
        INSERT INTO modeling_sessions (
            id, workspace_id, created_by, abandoned_at, abandoned_by, title, revision,
            draft_json, base_version_sha256, draft_sha256, updated_at
        ) VALUES (
            'sess-abandoned', 'ws-1', 'u-1', '2026-11-30T10:00:00Z', 'u-1', '虚构废弃会话', 1,
            '{"schema_version":"core-1"}',
            'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa',
            'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa',
            '2026-11-30T10:00:00Z'
        );
        INSERT INTO proposal_batches (
            id, workspace_id, session_id, run_token, schema_version,
            base_version_sha256, source_session_revision, source_draft_sha256,
            result_sha256, status
        ) VALUES (
            'batch-active', 'ws-1', 'sess-active', 'run-1', 'ontofoundry.proposals/v1',
            'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa',
            1, 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa',
            'cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc',
            'available'
        ), (
            'batch-abandoned', 'ws-1', 'sess-abandoned', 'run-2', 'ontofoundry.proposals/v1',
            'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa',
            1, 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa',
            'dddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddd',
            'available'
        );
        """,
    )
    conn.execute(
        sa.text(
            """
            INSERT INTO ontology_imports (
                id, workspace_id, created_by, adapter, filename, raw_sha256, raw_artifact,
                material_id, report_json, converted_json, preview_json, content_sha256,
                base_version_sha256, session_id, batch_id, completions_json, created_at
            ) VALUES (
                'imp-1', 'ws-1', 'u-1', 'ontofoundry-core-1', 'fictional.json',
                '1111111111111111111111111111111111111111111111111111111111111111',
                '{"schema_version":"core-1"}', 'mat-1',
                :report_json, :converted_json, :preview_json,
                '2222222222222222222222222222222222222222222222222222222222222222',
                'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa',
                'sess-active', 'batch-active', '[]', '2026-12-01T09:00:00Z'
            )
            """
        ),
        {
            "report_json": json.dumps(EXPECTED_SQLITE_REPORT, ensure_ascii=False),
            "converted_json": json.dumps(EXPECTED_SQLITE_CONVERTED, ensure_ascii=False),
            "preview_json": json.dumps(EXPECTED_SQLITE_PREVIEW, ensure_ascii=False),
        },
    )
    _exec_statements(
        conn,
        """
        INSERT INTO change_events (id, workspace_id, session_id)
        VALUES ('ev-1', 'ws-1', 'sess-active');
        INSERT INTO session_material_imports (id, session_id, material_sha256, report_json, batch_id)
        VALUES ('smi-1', 'sess-active', '3333333333333333333333333333333333333333333333333333333333333333', '{}', 'batch-active');
        INSERT INTO element_save_requests (
            id, workspace_id, session_id, idempotency_key, request_sha256,
            response_json, actor_id, created_at
        ) VALUES (
            'esr-1', 'ws-1', 'sess-active', 'key-1',
            '4444444444444444444444444444444444444444444444444444444444444444',
            '{}', 'u-1', '2026-12-01T09:30:00Z'
        );
        """,
    )


def test_cleanup_migration_refuses_pending_proposal_batches_and_preserves_state(monkeypatch):
    module = _load_migration()
    with sa.create_engine("sqlite://").begin() as conn:
        conn.exec_driver_sql("PRAGMA foreign_keys=ON")
        _create_legacy_sqlite_schema(conn)
        _seed_base_rows(conn)
        conn.exec_driver_sql(
            """
            INSERT INTO proposal_items (
                id, batch_id, workspace_id, session_id, ordinal, fingerprint,
                operation, target_kind, target_id, status
            ) VALUES (
                'item-pending', 'batch-active', 'ws-1', 'sess-active', 0,
                'eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee',
                'create', 'object_type', 'obj-1', 'pending'
            );
            """
        )
        monkeypatch.setattr(module, "op", Operations(MigrationContext.configure(conn)))
        with pytest.raises(RuntimeError) as exc_info:
            module.upgrade()

        message = str(exc_info.value)
        assert "待审提案批次" in message
        assert "拒绝升级" in message
        assert "sess-active" in message
        assert "空间「虚构空间」会话「虚构活跃会话」" in message
        assert "创建人 fictional_user" in message
        assert "1 条待审" in message
        assert "虚构废弃会话" not in message

        inspector = sa.inspect(conn)
        tables = set(inspector.get_table_names())
        assert set(module.LEGACY_TABLES_DROP_ORDER) <= tables
        session_cols = {c["name"] for c in inspector.get_columns("modeling_sessions")}
        assert set(module.LEGACY_SESSION_COLUMNS) <= session_cols
        import_fks = inspector.get_foreign_keys("ontology_imports")
        assert any(fk["referred_table"] == "proposal_batches" for fk in import_fks)
        assert conn.scalar(sa.text("SELECT COUNT(*) FROM proposal_items")) == 1


def test_cleanup_migration_drops_legacy_tables_columns_and_import_fk_and_downgrades(monkeypatch):
    module = _load_migration()
    with sa.create_engine("sqlite://").begin() as conn:
        conn.exec_driver_sql("PRAGMA foreign_keys=ON")
        _create_legacy_sqlite_schema(conn)
        _seed_base_rows(conn)
        # Accepted/rejected/superseded items on active sessions and pending items
        # on abandoned sessions must NOT block the upgrade.
        conn.exec_driver_sql(
            """
            INSERT INTO proposal_items (
                id, batch_id, workspace_id, session_id, ordinal, fingerprint,
                operation, target_kind, target_id, status
            ) VALUES
            (
                'item-accepted', 'batch-active', 'ws-1', 'sess-active', 0,
                'eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee',
                'create', 'object_type', 'obj-1', 'accepted'
            ),
            (
                'item-rejected', 'batch-active', 'ws-1', 'sess-active', 1,
                'ffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff',
                'create', 'object_type', 'obj-2', 'rejected'
            ),
            (
                'item-abandoned-pending', 'batch-abandoned', 'ws-1', 'sess-abandoned', 0,
                '9999999999999999999999999999999999999999999999999999999999999999',
                'create', 'object_type', 'obj-3', 'pending'
            );
            """
        )
        monkeypatch.setattr(module, "op", Operations(MigrationContext.configure(conn)))
        module.upgrade()

        inspector = sa.inspect(conn)
        tables = set(inspector.get_table_names())
        assert tables.isdisjoint(module.LEGACY_TABLES_DROP_ORDER)

        session_cols = {c["name"] for c in inspector.get_columns("modeling_sessions")}
        assert session_cols == set(ModelingSessionRecord.__table__.columns.keys())

        unique_names = {u["name"] for u in inspector.get_unique_constraints("modeling_sessions")}
        assert {"uq_modeling_sessions_ws_id", "uq_personal_session"} <= unique_names

        import_cols = {c["name"] for c in inspector.get_columns("ontology_imports")}
        assert import_cols == set(ImportRecord.__table__.columns.keys())
        import_fks = inspector.get_foreign_keys("ontology_imports")
        referred_tables = {fk["referred_table"] for fk in import_fks}
        assert "proposal_batches" not in referred_tables
        assert {"workspaces", "users", "materials", "modeling_sessions"} <= referred_tables

        # Historical import report and accepted draft payload survive intact.
        imp_row = conn.execute(
            sa.text(
                "SELECT id, session_id, batch_id, report_json, converted_json, preview_json "
                "FROM ontology_imports WHERE id = 'imp-1'"
            )
        ).mappings().one()
        assert imp_row["id"] == "imp-1"
        assert imp_row["session_id"] == "sess-active"
        assert imp_row["batch_id"] == "batch-active"
        assert _decode_json(imp_row["report_json"]) == EXPECTED_SQLITE_REPORT
        assert _decode_json(imp_row["converted_json"]) == EXPECTED_SQLITE_CONVERTED
        assert _decode_json(imp_row["preview_json"]) == EXPECTED_SQLITE_PREVIEW

        sess_row = conn.execute(
            sa.text(
                "SELECT title, revision, dataagent_topic_id, base_version_sha256, "
                "draft_sha256, draft_json FROM modeling_sessions WHERE id = 'sess-active'"
            )
        ).mappings().one()
        assert sess_row["title"] == "虚构活跃会话"
        assert sess_row["revision"] == 3
        assert sess_row["dataagent_topic_id"] == "topic-42"
        assert sess_row["base_version_sha256"] == "a" * 64
        assert sess_row["draft_sha256"] == "b" * 64
        assert _decode_json(sess_row["draft_json"]) == EXPECTED_SQLITE_DRAFT
        assert conn.scalar(sa.text("SELECT COUNT(*) FROM change_events")) == 1

        module.downgrade()
        inspector = sa.inspect(conn)
        assert set(module.LEGACY_TABLES_DROP_ORDER) <= set(inspector.get_table_names())
        downgraded_cols = {c["name"] for c in inspector.get_columns("modeling_sessions")}
        assert set(module.LEGACY_SESSION_COLUMNS) <= downgraded_cols
        downgraded_fks = inspector.get_foreign_keys("ontology_imports")
        assert any(fk["referred_table"] == "proposal_batches" for fk in downgraded_fks)


@pytest.mark.skipif(
    not os.environ.get("ONTOFOUNDRY_TEST_POSTGRES_URL"),
    reason="Disposable PostgreSQL not supplied",
)
def test_postgres_cleanup_migration_guard_and_upgrade(postgres_cutover_database):
    engine, upgrade = postgres_cutover_database
    upgrade("20261201_000001")

    with engine.begin() as conn:
        conn.exec_driver_sql(
            """
            INSERT INTO users (id, username, display_name, created_at)
            VALUES ('pg-user', 'fictional_pg_user', '虚构升级用户', '2026-12-01T08:00:00Z');
            INSERT INTO workspaces (id, slug, name, description, created_by, created_at, updated_at)
            VALUES ('pg-ws', 'fictional-pg-ws', '虚构升级空间', '', 'pg-user',
                    '2026-12-01T08:00:00Z', '2026-12-01T08:00:00Z');
            """
        )
        conn.execute(
            sa.text(
                """
                INSERT INTO modeling_sessions (
                    id, workspace_id, created_by, personal_owner_id, title, revision,
                    draft_json, candidates_json, material_ids, task_status, task_detail,
                    updated_at, base_version_sha256, draft_sha256, dataagent_topic_id
                ) VALUES (
                    'pg-sess', 'pg-ws', 'pg-user', 'pg-user', '虚构升级会话', 2,
                    CAST(:draft_json AS jsonb), '[]', '[]', 'idle', '',
                    '2026-12-01T09:00:00Z', repeat('a', 64), repeat('b', 64), 'topic-pg'
                )
                """
            ),
            {"draft_json": json.dumps(EXPECTED_PG_DRAFT, ensure_ascii=False)},
        )
        conn.exec_driver_sql(
            """
            INSERT INTO proposal_batches (
                id, workspace_id, session_id, run_token, schema_version,
                base_version_sha256, source_session_revision, source_draft_sha256,
                result_sha256, status, created_at
            ) VALUES (
                'pg-batch', 'pg-ws', 'pg-sess', 'run-pg', 'ontofoundry.proposals/v1',
                repeat('a', 64), 1, repeat('b', 64), repeat('c', 64), 'available',
                '2026-12-01T09:00:00Z'
            );
            INSERT INTO proposal_items (
                id, batch_id, workspace_id, session_id, ordinal, fingerprint,
                operation, target_kind, target_id, status
            ) VALUES (
                'pg-item', 'pg-batch', 'pg-ws', 'pg-sess', 0, repeat('d', 64),
                'create', 'object_type', 'pg-obj', 'pending'
            );
            """
        )
        conn.execute(
            sa.text(
                """
                INSERT INTO ontology_imports (
                    id, workspace_id, created_by, adapter, filename, raw_sha256, raw_artifact,
                    report_json, converted_json, preview_json, content_sha256,
                    base_version_sha256, session_id, batch_id, completions_json, created_at
                ) VALUES (
                    'pg-imp', 'pg-ws', 'pg-user', 'ontofoundry-core-1', 'fictional.json',
                    repeat('1', 64), '{"schema_version":"core-1"}',
                    CAST(:report_json AS json), CAST(:converted_json AS json),
                    CAST(:preview_json AS json), repeat('2', 64),
                    repeat('a', 64), 'pg-sess', 'pg-batch', '[]', '2026-12-01T09:00:00Z'
                )
                """
            ),
            {
                "report_json": json.dumps(EXPECTED_PG_REPORT, ensure_ascii=False),
                "converted_json": json.dumps(EXPECTED_PG_CONVERTED, ensure_ascii=False),
                "preview_json": json.dumps(EXPECTED_PG_PREVIEW, ensure_ascii=False),
            },
        )

    api = Path(__file__).parents[1]
    blocked = subprocess.run(
        [
            sys.executable,
            "-m",
            "alembic",
            "-c",
            "src/ontofoundry_api/alembic.ini",
            "upgrade",
            "head",
        ],
        cwd=api,
        env={
            **os.environ,
            "ONTOFOUNDRY_DATABASE_URL": engine.url.render_as_string(hide_password=False),
            "ONTOFOUNDRY_SEED_DEMO": "false",
        },
        capture_output=True,
        text=True,
    )
    assert blocked.returncode != 0
    combined = blocked.stdout + blocked.stderr
    assert "待审提案批次" in combined
    assert "pg-sess" in combined
    assert "空间「虚构升级空间」会话「虚构升级会话」" in combined

    with engine.begin() as conn:
        assert (
            conn.exec_driver_sql("SELECT version_num FROM alembic_version").scalar()
            == "20261201_000001"
        )
        conn.exec_driver_sql("UPDATE proposal_items SET status = 'accepted' WHERE id = 'pg-item'")

    upgrade("20261202_000001")

    module = _load_migration()
    with engine.connect() as conn:
        assert (
            conn.exec_driver_sql("SELECT version_num FROM alembic_version").scalar()
            == "20261202_000001"
        )
        inspector = sa.inspect(conn)
        tables = set(inspector.get_table_names())
        assert tables.isdisjoint(module.LEGACY_TABLES_DROP_ORDER)
        assert {c["name"] for c in inspector.get_columns("modeling_sessions")} == set(
            ModelingSessionRecord.__table__.columns.keys()
        )
        assert {c["name"] for c in inspector.get_columns("ontology_imports")} == set(
            ImportRecord.__table__.columns.keys()
        )
        assert not any(
            fk["referred_table"] == "proposal_batches"
            for fk in inspector.get_foreign_keys("ontology_imports")
        )
        imp_row = conn.execute(
            sa.text(
                "SELECT batch_id, report_json, converted_json, preview_json "
                "FROM ontology_imports WHERE id = 'pg-imp'"
            )
        ).mappings().one()
        assert imp_row["batch_id"] == "pg-batch"
        assert _decode_json(imp_row["report_json"]) == EXPECTED_PG_REPORT
        assert _decode_json(imp_row["converted_json"]) == EXPECTED_PG_CONVERTED
        assert _decode_json(imp_row["preview_json"]) == EXPECTED_PG_PREVIEW

        sess_row = conn.execute(
            sa.text(
                "SELECT title, revision, dataagent_topic_id, base_version_sha256, "
                "draft_sha256, draft_json FROM modeling_sessions WHERE id = 'pg-sess'"
            )
        ).mappings().one()
        assert sess_row["title"] == "虚构升级会话"
        assert sess_row["revision"] == 2
        assert sess_row["dataagent_topic_id"] == "topic-pg"
        assert sess_row["base_version_sha256"] == "a" * 64
        assert sess_row["draft_sha256"] == "b" * 64
        assert _decode_json(sess_row["draft_json"]) == EXPECTED_PG_DRAFT
        unique_names = {u["name"] for u in inspector.get_unique_constraints("modeling_sessions")}
        assert {"uq_modeling_sessions_ws_id", "uq_personal_session"} <= unique_names
