"""Historical table_scope migration and registered table observed_at precedence."""

import importlib.util
from copy import deepcopy
from datetime import UTC, datetime
from pathlib import Path

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from test_linked_tables import register
from test_modeling import ROOT

from ontofoundry_api.db_models import MetadataSnapshotRecord


def test_table_scope_migration_maps_existing_links_and_downgrades():
    path = (
        Path(__file__).parents[1] / "src/ontofoundry_api/alembic/versions"
        / "20261106_000001_session_table_scope.py"
    )
    spec = importlib.util.spec_from_file_location("session_table_scope", path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    assert migration.down_revision == "20261026_000001"
    engine = sa.create_engine("sqlite://")
    metadata = sa.MetaData()
    sessions = sa.Table(
        "modeling_sessions", metadata,
        sa.Column("id", sa.String, primary_key=True),
        sa.Column("linked_tables", sa.JSON),
    )
    metadata.create_all(engine)
    with engine.begin() as db:
        selected = [{"connection_id": "fiction-connection", "schema_name": "retail", "table_name": "fiction_orders"}]
        db.execute(sessions.insert(), [
            {"id": "empty", "linked_tables": []},
            {"id": "selected", "linked_tables": selected},
            {"id": "null", "linked_tables": None},
        ])
        migration.op = Operations(MigrationContext.configure(db))
        migration.upgrade()
        rows = dict(db.execute(sa.text("SELECT id, table_scope FROM modeling_sessions")).all())
        assert rows == {"empty": "all", "selected": "selected", "null": "all"}
        assert db.scalar(sa.select(sessions.c.linked_tables).where(sessions.c.id == "selected")) == selected
        db.execute(sessions.insert().values(id="new", linked_tables=[]))
        assert db.scalar(sa.text("SELECT table_scope FROM modeling_sessions WHERE id = 'new'")) == "all"
        column = next(c for c in sa.inspect(db).get_columns("modeling_sessions") if c["name"] == "table_scope")
        assert column["type"].length == 16 and column["nullable"] is False
        migration.downgrade()
        assert {c["name"] for c in sa.inspect(db).get_columns("modeling_sessions")} == {"id", "linked_tables"}
    engine.dispose()


def test_registered_tables_observed_at_prefers_table_then_snapshot_then_null(client):
    connection = register(client, ["fiction_orders", "fiction_stores"])
    with client.app.state.session_factory() as db:
        snapshot = db.get(MetadataSnapshotRecord, (connection, "retail"))
        snapshot.observed_at = datetime(2026, 11, 5, 12, tzinfo=UTC)
        tables = deepcopy(snapshot.snapshot_json["tables"])
        tables[0]["observed_at"] = "2026-11-06T12:00:00+00:00"
        snapshot.snapshot_json = {"tables": tables}
        db.commit()
        db.refresh(snapshot)
        fallback = snapshot.observed_at.isoformat()
    response = client.get(ROOT + "/registered-tables")
    assert response.status_code == 200, response.text
    items = {i["table_name"]: i for i in response.json()["items"]}
    assert items["fiction_orders"]["observed_at"] == "2026-11-06T12:00:00+00:00"
    assert items["fiction_stores"]["observed_at"] == fallback
    with client.app.state.session_factory() as db:
        db.get(MetadataSnapshotRecord, (connection, "retail")).observed_at = None
        db.commit()
    items = {i["table_name"]: i for i in client.get(ROOT + "/registered-tables").json()["items"]}
    assert items["fiction_stores"]["observed_at"] is None
