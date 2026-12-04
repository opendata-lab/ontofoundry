"""Registered table catalog and dataset source recheck on publish."""

from uuid import uuid4

from dataset_binding import bind_datasets
from test_modeling import ROOT, create_session, save

from ontofoundry_api.db_models import ConnectionRecord, MetadataSnapshotRecord
from ontofoundry_api.services.demo import DEMO_WORKSPACE_ID


def register(client, tables, *, workspace_id=DEMO_WORKSPACE_ID, missing=()):
    connection_id = str(uuid4())
    with client.app.state.session_factory() as db:
        db.add(
            ConnectionRecord(
                id=connection_id,
                workspace_id=str(workspace_id),
                name="虚构零售库" + connection_id[:4],
                kind="mysql",
                config_json={"database": "retail"},
                secret_encrypted="",
            )
        )
        db.flush()
        db.add(
            MetadataSnapshotRecord(
                connection_id=connection_id,
                schema_name="retail",
                snapshot_json={
                    "tables": [
                        {
                            "name": name,
                            "kind": "table",
                            "comment": "虚构" + name,
                            "primary_key": ["id"],
                            "foreign_keys": [],
                            "missing": name in missing,
                            "columns": [
                                {"name": "id", "type": "VARCHAR(16)", "nullable": False, "comment": "编号"},
                                {"name": "amount", "type": "DECIMAL(12,2)", "nullable": True, "comment": "金额"},
                            ],
                        }
                        for name in tables
                    ]
                },
                changes_json=[],
            )
        )
        db.commit()
    return connection_id


def test_registered_tables_list_only_present_tables_with_dataset_usage(client):
    connection_id = register(client, ["orders", "stores", "gone"], missing={"gone"})
    session = create_session(client)
    draft = session["draft"]
    draft["datasets"].append(
        {"id": str(uuid4()), "name": "orders", "display_name": "订单", "connection_id": connection_id,
         "schema_name": "retail", "table_name": "orders", "columns": None}
    )
    bind_datasets(client, draft)
    saved = save(client, session, draft)
    assert saved.status_code == 200, saved.text
    response = client.get(ROOT + f"/registered-tables?session_id={session['id']}")
    assert response.status_code == 200, response.text
    items = {i["table_name"]: i for i in response.json()["items"] if i["connection_id"] == connection_id}
    assert set(items) == {"orders", "stores"}
    assert items["orders"]["datasets"][0]["display_name"] == "订单"
    assert items["stores"]["datasets"] == [] and items["stores"]["column_count"] == 2


def test_publish_rechecks_datasets_saved_directly_into_the_session(client):
    connection_id = register(client, ["orders"])
    session = create_session(client)
    draft = session["draft"]
    draft["datasets"].append(
        {
            "id": str(uuid4()),
            "name": "sneaky",
            "display_name": "未登记来源",
            "source_kind": "query",
            "connection_id": connection_id,
            "query_sql": "SELECT id FROM retail.payments",
        }
    )
    saved = save(client, session, draft)
    assert saved.status_code == 200, saved.text
    session = saved.json()
    preview = client.post(ROOT + f"/sessions/{session['id']}/publish-preview", json={"expected_session_revision": session["revision"]})
    assert preview.status_code == 200, preview.text
    checks = preview.json()["dataset_checks"]
    assert [c["valid"] for c in checks] == [False]
    assert checks[0]["diagnostics"][0]["code"] == "SOURCE_NOT_REGISTERED"
    published = client.post(
        ROOT + f"/sessions/{session['id']}/publish",
        json={
            "expected_session_revision": session["revision"],
            "expected_current_version_id": preview.json()["current_version_id"],
            "expected_merged_snapshot_sha256": preview.json()["merged_snapshot_sha256"],
            "expected_instance_change_sequence": preview.json()["instance_change_sequence"],
        },
    )
    assert published.status_code == 422, published.text
    assert published.json()["error"]["code"] == "DATASET_SOURCE_INVALID"
