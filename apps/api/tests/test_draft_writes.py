"""Comprehensive tests for Track A: direct draft writes, instance staging,
whole-element cascading undo, unpublished changes, manual save, and publish gates."""

from __future__ import annotations

import importlib.util
from copy import deepcopy
from pathlib import Path
from uuid import uuid4

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from pr23_fixtures import example_session
from test_modeling import ONTOLOGY, ROOT, create_session, publish

from ontofoundry_api.db_models import (
    ConnectionRecord,
    DocumentInstanceRecord,
    InstanceLinkRecord,
    ModelingSessionRecord,
    UserRecord,
)
from ontofoundry_api.services import draft_writes, instance_store
from ontofoundry_api.services.errors import ServiceError
from ontofoundry_api.services.workspaces import DEV_USER_ID


def _apply(client, session_id: str, ops: list[dict], *, actor: str = DEV_USER_ID, actor_kind: str = "agent"):
    with client.app.state.session_factory() as db:
        session = db.get(ModelingSessionRecord, session_id)
        return draft_writes.apply_changes(
            db,
            session,
            ops,
            actor,
            settings=client.app.state.settings,
            actor_kind=actor_kind,
        )


def _current(client, session_id: str) -> dict:
    response = client.get(ROOT + f"/sessions/{session_id}")
    assert response.status_code == 200, response.text
    return response.json()


def _unpublished(client, session_id: str, **params) -> dict:
    response = client.get(ROOT + f"/sessions/{session_id}/unpublished-changes", params=params)
    assert response.status_code == 200, response.text
    return response.json()


def _undo(client, session_id: str, event_id: str, expected_revision: int | None = None):
    body = {"expected_session_revision": expected_revision} if expected_revision is not None else None
    return client.post(
        ROOT + f"/sessions/{session_id}/unpublished-changes/{event_id}/undo",
        json=body,
    )


def _publish_issues(client, session_id: str) -> dict:
    response = client.get(ROOT + f"/sessions/{session_id}/publish-issues")
    assert response.status_code == 200, response.text
    return response.json()


# --- 1. Alembic migration -----------------------------------------------------


def test_migration_adds_and_drops_change_event_undo_columns():
    path = (
        Path(__file__).parents[1]
        / "src/ontofoundry_api/alembic/versions/20261201_000001_change_event_undo_columns.py"
    )
    spec = importlib.util.spec_from_file_location("change_event_undo_columns", path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    assert migration.down_revision == "20261125_000001"

    engine = sa.create_engine("sqlite://")
    metadata = sa.MetaData()
    sa.Table(
        "change_events",
        metadata,
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("session_id", sa.String(36), nullable=False),
    )
    metadata.create_all(engine)
    with engine.begin() as db:
        db.execute(sa.text("INSERT INTO change_events (id, session_id) VALUES ('e1', 's1')"))
        migration.op = Operations(MigrationContext.configure(db))
        migration.upgrade()
        cols = {c["name"] for c in sa.inspect(db).get_columns("change_events")}
        assert {"atomic_group_id", "undone_at"} <= cols
        indexes = {ix["name"] for ix in sa.inspect(db).get_indexes("change_events")}
        assert "ix_change_events_atomic_group_id" in indexes
        assert db.execute(
            sa.text("SELECT atomic_group_id, undone_at FROM change_events WHERE id = 'e1'")
        ).one() == (None, None)
        assert "change_log_cutoffs" in sa.inspect(db).get_table_names()
        cutoff_cols = {c["name"] for c in sa.inspect(db).get_columns("change_log_cutoffs")}
        assert {"name", "cutoff_at", "cutoff_seq"} <= cutoff_cols
        cutoff_rows = db.execute(
            sa.text("SELECT name, cutoff_at, cutoff_seq FROM change_log_cutoffs")
        ).all()
        assert (
            len(cutoff_rows) == 1
            and cutoff_rows[0][0] == "draft_undo"
            and cutoff_rows[0][1] is not None
            and cutoff_rows[0][2] is None
        )

        migration.downgrade()
        cols_after = {c["name"] for c in sa.inspect(db).get_columns("change_events")}
        assert "atomic_group_id" not in cols_after
        assert "undone_at" not in cols_after
        assert "change_log_cutoffs" not in sa.inspect(db).get_table_names()
    engine.dispose()


# --- 2. Write success, patch semantics, client_ref, manual evidence -----------


def test_apply_changes_create_patch_delete_and_client_ref(client):
    session = create_session(client)
    res = _apply(
        client,
        session["id"],
        [
            {
                "operation": "create",
                "target_kind": "object_type",
                "client_ref": "obj_ticket",
                "fields": {"name": "fiction_ticket", "display_name": "工单", "description": "初始描述"},
            },
            {
                "operation": "create",
                "target_kind": "property",
                "client_ref": "prop_no",
                "fields": {
                    "owner_type_id": {"client_ref": "obj_ticket"},
                    "name": "ticket_no",
                    "display_name": "工单号",
                    "value_kind": "string",
                    "identifier": True,
                    "unique": True,
                },
            },
        ],
    )
    assert res["issues"] == []
    assert len(res["written"]) == 2
    by_ref = {w["client_ref"]: w["target_id"] for w in res["written"]}
    obj_id, prop_id = by_ref["obj_ticket"], by_ref["prop_no"]

    # Patch only description; name and display_name stay untouched.
    patch_res = _apply(
        client,
        session["id"],
        [
            {
                "operation": "patch",
                "target_kind": "object_type",
                "target_id": obj_id,
                "fields": {"description": "仅改说明"},
            }
        ],
    )
    assert patch_res["issues"] == []
    draft = _current(client, session["id"])["draft"]
    obj = next(o for o in draft["object_types"] if o["id"] == obj_id)
    assert obj["name"] == "fiction_ticket"
    assert obj["display_name"] == "工单"
    assert obj["description"] == "仅改说明"

    # Delete property cleanly.
    del_res = _apply(
        client,
        session["id"],
        [{"operation": "delete", "target_kind": "property", "target_id": prop_id}],
    )
    assert del_res["written"][0]["action"] == "removed"
    draft_after = _current(client, session["id"])["draft"]
    assert all(p["id"] != prop_id for p in draft_after["properties"])


def test_agent_can_attach_manual_evidence_stamped_by_server(client):
    session = create_session(client)
    customer_id = next(o["id"] for o in session["draft"]["object_types"] if o["name"] == "customer")
    res = _apply(
        client,
        session["id"],
        [
            {
                "operation": "create",
                "target_kind": "material_object",
                "client_ref": "fact_1",
                "fields": {
                    "type_id": customer_id,
                    "values": {"label": "口述客户"},
                    "evidence": [{"kind": "manual", "note": "用户口述：该客户已签约"}],
                },
            }
        ],
        actor=session["created_by"],
        actor_kind="agent",
    )
    assert res["issues"] == []
    fact_id = res["written"][0]["target_id"]
    with client.app.state.session_factory() as db:
        base = instance_store.baseline(db, session["workspace_id"], session["id"])
    fact = next(i["element"] for i in base["items"] if i["target_id"] == fact_id)
    assert len(fact["evidence"]) == 1
    ev = fact["evidence"][0]
    assert ev["kind"] == "manual"
    assert ev["note"] == "用户口述：该客户已签约"
    assert ev["created_by"] == session["created_by"]
    assert ev["created_at"]

    # Another user cannot delete or tamper with the stamped manual evidence.
    other_user = str(uuid4())
    with client.app.state.session_factory() as db:
        db.add(UserRecord(id=other_user, username="fiction-other-ev", display_name="他人"))
        db.commit()
    with pytest.raises(ServiceError) as exc:
        _apply(
            client,
            session["id"],
            [
                {
                    "operation": "patch",
                    "target_kind": "material_object",
                    "target_id": fact_id,
                    "fields": {"evidence": []},
                }
            ],
            actor=other_user,
            actor_kind="human",
        )
    assert exc.value.code == "MANUAL_EVIDENCE_IMMUTABLE"


# --- 3. Structural rejection (all-or-nothing) ---------------------------------


def test_structural_errors_reject_atomically_without_partial_writes(client):
    session = example_session(client, "01-basic-sales", published=True)
    customer = next(o for o in session["draft"]["object_types"] if o["name"] == "customer")
    mapping = next(m for m in session["draft"]["mappings"] if m["type_id"] == customer["id"])
    before_rev = session["revision"]

    # 1. Duplicate name alongside a valid op -> whole call rejected.
    with pytest.raises(ServiceError) as exc:
        _apply(
            client,
            session["id"],
            [
                {
                    "operation": "create",
                    "target_kind": "object_type",
                    "client_ref": "ok_obj",
                    "fields": {"name": "fiction_ok", "display_name": "合法对象"},
                },
                {
                    "operation": "create",
                    "target_kind": "object_type",
                    "client_ref": "dup_obj",
                    "fields": {"name": "customer", "display_name": "重名对象"},
                },
            ],
        )
    assert exc.value.status_code == 422
    assert _current(client, session["id"])["revision"] == before_rev
    assert _unpublished(client, session["id"])["items"] == []

    # 2. Broken reference -> rejected.
    with pytest.raises(ServiceError) as exc:
        _apply(
            client,
            session["id"],
            [
                {
                    "operation": "create",
                    "target_kind": "property",
                    "client_ref": "bad_prop",
                    "fields": {
                        "owner_type_id": str(uuid4()),
                        "name": "ghost_prop",
                        "value_kind": "string",
                    },
                }
            ],
        )
    assert exc.value.code == "REFERENCE_UNKNOWN"

    # 3. Known missing column on a synced dataset -> rejected.
    bad_fields = {
        **mapping["fields"],
        "region": {"kind": "column", "source_id": "main", "column": "nonexistent_col"},
    }
    with pytest.raises(ServiceError) as exc:
        _apply(
            client,
            session["id"],
            [
                {
                    "operation": "patch",
                    "target_kind": "mapping",
                    "target_id": mapping["id"],
                    "fields": {"fields": bad_fields},
                }
            ],
        )
    assert exc.value.code == "JOIN_COLUMN_NOT_FOUND"

    # 4. Unsafe SQL on a connection-bound dataset -> rejected with SQL_NOT_READ_ONLY.
    conn_id = str(uuid4())
    with client.app.state.session_factory() as db:
        db.add(
            ConnectionRecord(
                id=conn_id,
                workspace_id=session["workspace_id"],
                name="虚构只读库",
                kind="mysql",
                config_json={"database": "fiction_db", "schemas": ["fiction_db"]},
                secret_encrypted="",
            )
        )
        db.commit()
    with pytest.raises(ServiceError) as exc:
        _apply(
            client,
            session["id"],
            [
                {
                    "operation": "create",
                    "target_kind": "dataset",
                    "client_ref": "bad_sql",
                    "fields": {
                        "name": "fiction_bad_sql",
                        "source_kind": "query",
                        "connection_id": conn_id,
                        "query_sql": "DELETE FROM fiction_db.orders",
                    },
                }
            ],
        )
    assert exc.value.status_code == 422
    assert exc.value.code == "SQL_NOT_READ_ONLY"

    # 5. Unauthorized schema (system schema) -> rejected.
    with pytest.raises(ServiceError) as exc:
        _apply(
            client,
            session["id"],
            [
                {
                    "operation": "create",
                    "target_kind": "dataset",
                    "client_ref": "sys_tbl",
                    "fields": {
                        "name": "fiction_sys",
                        "source_kind": "table",
                        "connection_id": conn_id,
                        "schema_name": "mysql",
                        "table_name": "user",
                    },
                }
            ],
        )
    assert exc.value.code == "SOURCE_NOT_REGISTERED"
    assert _current(client, session["id"])["revision"] == before_rev


# --- 4. Completeness hints (allowed on write, returned for touched only) ------


def test_completeness_issues_returned_without_rejecting_and_scoped_to_touched(client):
    session = example_session(client, "01-basic-sales", published=True)
    customer = next(o for o in session["draft"]["object_types"] if o["name"] == "customer")
    order = next(o for o in session["draft"]["object_types"] if o["name"] != "customer")
    mapping = next(m for m in session["draft"]["mappings"] if m["type_id"] == customer["id"])

    # 1. Missing logical key + unbound property -> succeeds with completeness issues.
    sources_no_key = deepcopy(mapping["sources"])
    sources_no_key[0]["key_columns"] = []
    res = _apply(
        client,
        session["id"],
        [
            {
                "operation": "create",
                "target_kind": "property",
                "client_ref": "unbound_p",
                "fields": {
                    "owner_type_id": customer["id"],
                    "name": "vip_tier",
                    "value_kind": "string",
                },
            },
            {
                "operation": "patch",
                "target_kind": "mapping",
                "target_id": mapping["id"],
                "fields": {"sources": sources_no_key},
            },
        ],
    )
    codes = {i["code"] for i in res["issues"]}
    assert "LOGICAL_KEY_MISSING" in codes
    assert "PROPERTY_UNBOUND" in codes

    # 2. Unrelated write on order does NOT re-report customer's completeness issues.
    unrelated = _apply(
        client,
        session["id"],
        [
            {
                "operation": "patch",
                "target_kind": "object_type",
                "target_id": order["id"],
                "fields": {"description": "订单描述更新"},
            }
        ],
    )
    assert unrelated["issues"] == []

    # 3. Unsynced table on an authorized connection -> succeeds with SOURCE_NOT_REGISTERED issue.
    conn_id = str(uuid4())
    with client.app.state.session_factory() as db:
        db.add(
            ConnectionRecord(
                id=conn_id,
                workspace_id=session["workspace_id"],
                name="虚构数仓",
                kind="mysql",
                config_json={"database": "fiction_dw", "schemas": ["fiction_dw"]},
                secret_encrypted="",
            )
        )
        db.commit()
    unsynced = _apply(
        client,
        session["id"],
        [
            {
                "operation": "create",
                "target_kind": "dataset",
                "client_ref": "ds_unsynced",
                "fields": {
                    "name": "fiction_unsynced_tbl",
                    "display_name": "未同步表",
                    "source_kind": "table",
                    "connection_id": conn_id,
                    "schema_name": "fiction_dw",
                    "table_name": "dwd_pending_sync",
                },
            }
        ],
    )
    assert any(i["code"] == "SOURCE_NOT_REGISTERED" and "未同步" in i["message"] for i in unsynced["issues"])


# --- 5. Instance staging (AI-11) & cascade delete/restore ---------------------


def test_instances_always_staged_until_publish_and_cascade_undo(client):
    session = create_session(client)
    draft = session["draft"]
    customer = next(o for o in draft["object_types"] if o["name"] == "customer")
    order = next(o for o in draft["object_types"] if o["name"] == "order")
    link_type = draft["link_types"][0]
    src_type, tgt_type = (
        (order, customer) if link_type["source_type_id"] == order["id"] else (customer, order)
    )
    src_vals = {"order_no": "O-STAGE-1"} if src_type["name"] == "order" else {"label": "暂存源"}
    tgt_vals = {"label": "暂存客户"} if tgt_type["name"] == "customer" else {"order_no": "O-STAGE-2"}

    res = _apply(
        client,
        session["id"],
        [
            {
                "operation": "create",
                "target_kind": "material_object",
                "client_ref": "s_obj",
                "fields": {"type_id": src_type["id"], "values": src_vals},
            },
            {
                "operation": "create",
                "target_kind": "material_object",
                "client_ref": "t_obj",
                "fields": {"type_id": tgt_type["id"], "values": tgt_vals},
            },
            {
                "operation": "create",
                "target_kind": "material_link",
                "client_ref": "s_link",
                "fields": {
                    "type_id": link_type["id"],
                    "source_id": {"client_ref": "s_obj"},
                    "target_id": {"client_ref": "t_obj"},
                },
            },
        ],
    )
    assert res["issues"] == []
    ids = {w["client_ref"]: w["target_id"] for w in res["written"]}

    # Staged instances exist in DB as staged, NOT visible in published ontology!
    with client.app.state.session_factory() as db:
        row_s = db.get(DocumentInstanceRecord, ids["s_obj"])
        row_l = db.get(InstanceLinkRecord, ids["s_link"])
        assert row_s.state == "staged" and row_s.session_id == session["id"]
        assert row_l.state == "staged" and row_l.session_id == session["id"]
        pub_visible = instance_store.visible(
            db, session["workspace_id"], instance_store.published_model(db, session["workspace_id"])
        )
        assert ids["s_obj"] not in {i["target_id"] for i in pub_visible["objects"]}
        assert ids["s_link"] not in {i["target_id"] for i in pub_visible["links"]}

    # Deleting the target object cascades to delete the link and records a linked event.
    del_res = _apply(
        client,
        session["id"],
        [{"operation": "delete", "target_kind": "material_object", "target_id": ids["t_obj"]}],
    )
    del_event_id = del_res["written"][0]["event_id"]
    with client.app.state.session_factory() as db:
        base_after_del = instance_store.baseline(db, session["workspace_id"], session["id"])
        live_ids = {i["target_id"] for i in base_after_del["items"]}
        assert ids["t_obj"] not in live_ids
        assert ids["s_link"] not in live_ids

    # Undoing the delete restores BOTH the object and its cascade-deleted link!
    undone = _undo(client, session["id"], del_event_id)
    assert undone.status_code == 200, undone.text
    assert len(undone.json()["undone_event_ids"]) == 2
    with client.app.state.session_factory() as db:
        base_restored = instance_store.baseline(db, session["workspace_id"], session["id"])
        live_ids = {i["target_id"] for i in base_restored["items"]}
        assert ids["t_obj"] in live_ids
        assert ids["s_link"] in live_ids

    # Publishing activates the staged instances!
    pub = publish(client, _current(client, session["id"]))
    assert pub.status_code == 200, pub.text
    with client.app.state.session_factory() as db:
        assert db.get(DocumentInstanceRecord, ids["s_obj"]).state == "active"
        assert db.get(InstanceLinkRecord, ids["s_link"]).state == "active"


# --- 6. Undo: atomic group name swap, live cascade, cross-actor undo ----------


def test_undo_atomic_group_swapping_english_names(client):
    session = create_session(client)
    obj_a, obj_b = session["draft"]["object_types"][:2]
    orig_a, orig_b = obj_a["name"], obj_b["name"]

    res = _apply(
        client,
        session["id"],
        [
            {
                "operation": "patch",
                "target_kind": "object_type",
                "target_id": obj_a["id"],
                "fields": {"name": orig_b},
            },
            {
                "operation": "patch",
                "target_kind": "object_type",
                "target_id": obj_b["id"],
                "fields": {"name": orig_a},
            },
        ],
    )
    assert len(res["written"]) == 2
    group_id = res["written"][0]["atomic_group_id"]
    assert group_id is not None
    assert res["written"][1]["atomic_group_id"] == group_id

    # Undoing just the first event must undo BOTH in the atomic group simultaneously.
    undone = _undo(client, session["id"], res["written"][0]["event_id"])
    assert undone.status_code == 200, undone.text
    assert set(undone.json()["undone_event_ids"]) == {w["event_id"] for w in res["written"]}
    draft = undone.json()["session"]["draft"]
    by_id = {o["id"]: o["name"] for o in draft["object_types"]}
    assert by_id[obj_a["id"]] == orig_a
    assert by_id[obj_b["id"]] == orig_b

    # Undoing the same event again returns 409 CHANGE_ALREADY_UNDONE.
    again = _undo(client, session["id"], res["written"][0]["event_id"])
    assert again.status_code == 409
    assert again.json()["error"]["code"] == "CHANGE_ALREADY_UNDONE"


def test_undo_cascades_live_dependents_and_cross_actor_edits(client):
    session = create_session(client)
    other_user = str(uuid4())
    with client.app.state.session_factory() as db:
        db.add(UserRecord(id=other_user, username="fiction-collab", display_name="协作者"))
        db.commit()

    # Step 1 (agent): create object_type
    r1 = _apply(
        client,
        session["id"],
        [
            {
                "operation": "create",
                "target_kind": "object_type",
                "client_ref": "root_obj",
                "fields": {"name": "fiction_asset", "display_name": "资产"},
            }
        ],
        actor=DEV_USER_ID,
        actor_kind="agent",
    )
    obj_id = r1["written"][0]["target_id"]
    obj_event_id = r1["written"][0]["event_id"]

    # Step 2 (other human): patch object_type description
    r2 = _apply(
        client,
        session["id"],
        [
            {
                "operation": "patch",
                "target_kind": "object_type",
                "target_id": obj_id,
                "fields": {"description": "他人补充说明"},
            }
        ],
        actor=other_user,
        actor_kind="human",
    )
    patch_event_id = r2["written"][0]["event_id"]

    # Step 3 (agent): create property on object_type
    r3 = _apply(
        client,
        session["id"],
        [
            {
                "operation": "create",
                "target_kind": "property",
                "client_ref": "p_code",
                "fields": {
                    "owner_type_id": obj_id,
                    "name": "asset_code",
                    "value_kind": "string",
                },
            }
        ],
        actor=DEV_USER_ID,
        actor_kind="agent",
    )
    prop_id = r3["written"][0]["target_id"]
    prop_event_id = r3["written"][0]["event_id"]

    # Step 4 (agent): create staged instance of object_type
    r4 = _apply(
        client,
        session["id"],
        [
            {
                "operation": "create",
                "target_kind": "material_object",
                "client_ref": "inst_1",
                "fields": {"type_id": obj_id, "values": {"asset_code": "A-001"}},
            }
        ],
        actor=DEV_USER_ID,
        actor_kind="agent",
    )
    inst_id = r4["written"][0]["target_id"]
    inst_event_id = r4["written"][0]["event_id"]

    # Check unpublished-changes query filters & dependent_event_ids preview!
    listing = _unpublished(client, session["id"])
    assert listing["total"] == 3
    root_entry = next(item for item in listing["items"] if item["target_id"] == obj_id)
    assert root_entry["undo_event_id"] == obj_event_id
    assert root_entry["undoable_event_ids"] == [obj_event_id, patch_event_id]
    assert root_entry["actor_id"] == other_user
    assert root_entry["actor_kind"] == "human"
    assert set(root_entry["dependent_event_ids"]) == {patch_event_id, prop_event_id, inst_event_id}

    only_human = _unpublished(client, session["id"], actor_id=other_user)
    assert [i["target_id"] for i in only_human["items"]] == [obj_id]

    # Undoing the root creation cascades to other user's patch, the property, and the instance!
    undone = _undo(client, session["id"], obj_event_id)
    assert undone.status_code == 200, undone.text
    assert set(undone.json()["undone_event_ids"]) == {
        obj_event_id,
        patch_event_id,
        prop_event_id,
        inst_event_id,
    }
    draft = undone.json()["session"]["draft"]
    assert all(o["id"] != obj_id for o in draft["object_types"])
    assert all(p["id"] != prop_id for p in draft["properties"])
    with client.app.state.session_factory() as db:
        base = instance_store.baseline(db, session["workspace_id"], session["id"])
        assert all(i["target_id"] != inst_id for i in base["items"])

    # Unpublished diff list is now empty; audit change-events keeps all 4 marked undone.
    assert _unpublished(client, session["id"])["items"] == []
    audit_events = client.get(ROOT + f"/sessions/{session['id']}/change-events").json()["items"]
    assert len(audit_events) == 4
    assert all(e["undone_at"] is not None for e in audit_events)


def test_undo_non_structural_patch_does_not_cascade_later_property(client):
    session = create_session(client)
    customer = next(o for o in session["draft"]["object_types"] if o["name"] == "customer")
    orig_desc = customer.get("description", "")

    r1 = _apply(
        client,
        session["id"],
        [
            {
                "operation": "patch",
                "target_kind": "object_type",
                "target_id": customer["id"],
                "fields": {"description": "临时描述"},
            }
        ],
    )
    r2 = _apply(
        client,
        session["id"],
        [
            {
                "operation": "create",
                "target_kind": "property",
                "client_ref": "extra_p",
                "fields": {
                    "owner_type_id": customer["id"],
                    "name": "extra_note",
                    "value_kind": "string",
                },
            }
        ],
    )
    prop_id = r2["written"][0]["target_id"]

    undone = _undo(client, session["id"], r1["written"][0]["event_id"])
    assert undone.status_code == 200, undone.text
    assert undone.json()["undone_event_ids"] == [r1["written"][0]["event_id"]]
    draft = undone.json()["session"]["draft"]
    assert next(o for o in draft["object_types"] if o["id"] == customer["id"]).get("description", "") == orig_desc
    assert any(p["id"] == prop_id for p in draft["properties"])


def test_cannot_undo_already_published_change(client):
    session = create_session(client)
    customer = session["draft"]["object_types"][0]
    res = _apply(
        client,
        session["id"],
        [
            {
                "operation": "patch",
                "target_kind": "object_type",
                "target_id": customer["id"],
                "fields": {"description": "即将发布"},
            }
        ],
    )
    event_id = res["written"][0]["event_id"]
    pub = publish(client, _current(client, session["id"]))
    assert pub.status_code == 200, pub.text

    rejected = _undo(client, session["id"], event_id)
    assert rejected.status_code == 409
    assert rejected.json()["error"]["code"] == "CHANGE_ALREADY_PUBLISHED"


# --- 7. Publish blocking on former accept-time instance checks (MM-02) --------


def test_publish_blocks_on_strict_instance_values_multiplicity_and_rules(client):
    session = create_session(client)
    draft = session["draft"]
    customer = next(o for o in draft["object_types"] if o["name"] == "customer")
    order = next(o for o in draft["object_types"] if o["name"] == "order")
    label_prop = next(p for p in draft["properties"] if p["owner_type_id"] == customer["id"] and p["name"] == "label")
    link_type = draft["link_types"][0]

    # Make label required and add an integer score property + constraint rule (score >= 0).
    setup = _apply(
        client,
        session["id"],
        [
            {
                "operation": "patch",
                "target_kind": "property",
                "target_id": label_prop["id"],
                "fields": {"required": True},
            },
            {
                "operation": "create",
                "target_kind": "property",
                "client_ref": "p_score",
                "fields": {
                    "owner_type_id": customer["id"],
                    "name": "credit_score",
                    "display_name": "信用分",
                    "value_kind": "integer",
                },
            },
            {
                "operation": "create",
                "target_kind": "rule",
                "client_ref": "r_score",
                "fields": {
                    "name": "score_non_negative",
                    "display_name": "信用分非负",
                    "owner_kind": "object_type",
                    "owner_id": customer["id"],
                    "rule_kind": "constraint",
                    "expression": "customer.credit_score >= 0",
                },
            },
        ],
    )
    assert setup["issues"] == []

    # Case A: Missing required value & constraint violation -> write succeeds with issues, publish blocks!
    bad_inst = _apply(
        client,
        session["id"],
        [
            {
                "operation": "create",
                "target_kind": "material_object",
                "client_ref": "bad_c",
                "fields": {"type_id": customer["id"], "values": {"credit_score": -10}},
            }
        ],
    )
    bad_codes = {i["code"] for i in bad_inst["issues"]}
    assert "INSTANCE_VALUE_INVALID" in bad_codes
    assert "RULE_VIOLATION" in bad_codes
    bad_id = bad_inst["written"][0]["target_id"]

    issues = _publish_issues(client, session["id"])
    assert issues["publishable"] is False
    assert any("待补全" in i["message"] for i in issues["issues"])
    assert any("信用分非负" in i["message"] for i in issues["issues"])

    preview = client.post(
        ROOT + f"/sessions/{session['id']}/publish-preview",
        json={"expected_session_revision": _current(client, session["id"])["revision"]},
    )
    assert preview.status_code == 200, preview.text
    assert preview.json()["validation"]["publishable"] is False
    assert len(preview.json()["affected_instances"]) >= 2

    pub_blocked = publish(client, _current(client, session["id"]))
    assert pub_blocked.status_code == 409
    assert pub_blocked.json()["error"]["code"] == "INSTANCE_REFERENCES_BLOCK_PUBLISH"

    # Fix the instance: issues clear!
    fixed = _apply(
        client,
        session["id"],
        [
            {
                "operation": "patch",
                "target_kind": "material_object",
                "target_id": bad_id,
                "fields": {"values": {"label": "合规客户", "credit_score": 80}},
            }
        ],
    )
    assert fixed["issues"] == []
    assert _publish_issues(client, session["id"])["publishable"] is True

    # Case B: MANY_TO_ONE multiplicity violation -> write succeeds with issue, publish blocks!
    src_type, tgt_type = (
        (order, customer) if link_type["source_type_id"] == order["id"] else (customer, order)
    )
    src_vals = {"order_no": "O-MULT"} if src_type["name"] == "order" else {"label": "多源", "credit_score": 10}
    tgt_vals_1 = {"label": "目标一", "credit_score": 10} if tgt_type["name"] == "customer" else {"order_no": "O-T1"}
    tgt_vals_2 = {"label": "目标二", "credit_score": 10} if tgt_type["name"] == "customer" else {"order_no": "O-T2"}

    mult_res = _apply(
        client,
        session["id"],
        [
            {"operation": "create", "target_kind": "material_object", "client_ref": "ms", "fields": {"type_id": src_type["id"], "values": src_vals}},
            {"operation": "create", "target_kind": "material_object", "client_ref": "mt1", "fields": {"type_id": tgt_type["id"], "values": tgt_vals_1}},
            {"operation": "create", "target_kind": "material_object", "client_ref": "mt2", "fields": {"type_id": tgt_type["id"], "values": tgt_vals_2}},
            {"operation": "create", "target_kind": "material_link", "client_ref": "ml1", "fields": {"type_id": link_type["id"], "source_id": {"client_ref": "ms"}, "target_id": {"client_ref": "mt1"}}},
            {"operation": "create", "target_kind": "material_link", "client_ref": "ml2", "fields": {"type_id": link_type["id"], "source_id": {"client_ref": "ms"}, "target_id": {"client_ref": "mt2"}}},
        ],
    )
    assert any(i["code"] == "LINK_MULTIPLICITY_VIOLATION" for i in mult_res["issues"])
    assert _publish_issues(client, session["id"])["publishable"] is False

    pub_mult_blocked = publish(client, _current(client, session["id"]))
    assert pub_mult_blocked.status_code == 409
    assert pub_mult_blocked.json()["error"]["code"] == "INSTANCE_REFERENCES_BLOCK_PUBLISH"

    # Undo the second link -> now publishable and publish succeeds!
    ml2_event = next(w["event_id"] for w in mult_res["written"] if w["client_ref"] == "ml2")
    assert _undo(client, session["id"], ml2_event).status_code == 200
    assert _publish_issues(client, session["id"])["publishable"] is True
    pub_ok = publish(client, _current(client, session["id"]))
    assert pub_ok.status_code == 200, pub_ok.text


# --- 8. Review fix round 1 regressions (#1-#4, #6-#8) -------------------------


def test_resolve_merge_diff_list_and_undo_cutoff(client):
    """Fix2 #1 & #2: unpublished list diffs draft vs session baseline; resolve-merge
    advances the undo cutoff so pre-merge/merge edits stay visible without undo while
    post-merge edits can be undone safely."""
    from test_modeling import published_snapshot

    session_a = create_session(client)
    session_b = create_session(client)
    obj_a, obj_b = session_a["draft"]["object_types"][:2]

    # Session A edits obj_a (both display_name and description) and obj_b, and publishes v2.
    _apply(
        client,
        session_a["id"],
        [
            {
                "operation": "patch",
                "target_kind": "object_type",
                "target_id": obj_a["id"],
                "fields": {"display_name": "甲显示名A", "description": "甲发布A"},
            },
            {
                "operation": "patch",
                "target_kind": "object_type",
                "target_id": obj_b["id"],
                "fields": {"description": "甲发布B"},
            },
        ],
    )
    pub_a = publish(client, _current(client, session_a["id"]))
    assert pub_a.status_code == 200, pub_a.text
    v2_id = pub_a.json()["version"]["version_id"]

    # Session B edits obj_a.description (conflicts with A) AND creates a new local object_type.
    b_pre = _apply(
        client,
        session_b["id"],
        [
            {
                "operation": "patch",
                "target_kind": "object_type",
                "target_id": obj_a["id"],
                "fields": {"description": "乙冲突A"},
            },
            {
                "operation": "create",
                "target_kind": "object_type",
                "client_ref": "local_c",
                "fields": {"name": "fiction_local_c", "display_name": "本地C"},
            },
        ],
    )
    local_c_id = next(w["target_id"] for w in b_pre["written"] if w["client_ref"] == "local_c")
    local_c_ev_id = next(w["event_id"] for w in b_pre["written"] if w["client_ref"] == "local_c")

    sb = _current(client, session_b["id"])
    preview_err = client.post(
        ROOT + f"/sessions/{sb['id']}/publish-preview",
        json={"expected_session_revision": sb["revision"]},
    )
    assert preview_err.status_code == 409
    conflicts = preview_err.json()["error"]["conflicts"]
    resolved = client.post(
        ROOT + f"/sessions/{sb['id']}/resolve-merge",
        json={
            "expected_session_revision": sb["revision"],
            "expected_current_version_id": v2_id,
            "resolutions": {c["key"]: {"choice": "custom", "value": "乙合并A"} for c in conflicts},
        },
    )
    assert resolved.status_code == 200, resolved.text

    # Unpublished list is computed by diffing draft vs v2 (session baseline):
    # - obj_b matches v2 ("甲发布B") -> NOT in unpublished-changes!
    # - obj_a differs from v2 (keeps A's display_name "甲显示名A", description "甲发布A" -> "乙合并A") -> visible, undo_event_id=None!
    # - local_c differs from v2 (added) -> visible, undo_event_id=None!
    unpub = _unpublished(client, sb["id"])
    by_target = {item["target_id"]: item for item in unpub["items"]}
    assert obj_b["id"] not in by_target
    assert obj_a["id"] in by_target
    assert by_target[obj_a["id"]]["before"]["description"] == "甲发布A"
    assert by_target[obj_a["id"]]["before"]["display_name"] == "甲显示名A"
    assert by_target[obj_a["id"]]["after"]["description"] == "乙合并A"
    assert by_target[obj_a["id"]]["after"]["display_name"] == "甲显示名A"
    assert by_target[obj_a["id"]]["undo_event_id"] is None
    assert by_target[obj_a["id"]]["undoable_event_ids"] == []
    assert local_c_id in by_target
    assert by_target[local_c_id]["undo_event_id"] is None

    # Direct undo against ANY pre-merge or merge-resolve event (synced, custom, or local) is rejected!
    audit_all = client.get(ROOT + f"/sessions/{sb['id']}/change-events").json()["items"]
    audit_b = next(e for e in audit_all if e["target_id"] == obj_b["id"])
    audit_a_merge = next(
        e
        for e in audit_all
        if e["target_id"] == obj_a["id"] and (e["after"] or {}).get("description") == "乙合并A"
    )
    for blocked_ev_id in (audit_b["id"], audit_a_merge["id"], local_c_ev_id):
        res_undo = _undo(client, sb["id"], blocked_ev_id)
        assert res_undo.status_code == 409
        assert res_undo.json()["error"]["code"] == "CHANGE_NOT_UNDOABLE"

    # A NEW edit after resolve-merge IS undoable and restores post-merge state (preserving A's display_name!).
    post_merge = _apply(
        client,
        sb["id"],
        [
            {
                "operation": "patch",
                "target_kind": "object_type",
                "target_id": obj_a["id"],
                "fields": {"description": "乙合并后再改A"},
            }
        ],
    )
    post_ev_id = post_merge["written"][0]["event_id"]
    unpub_after = _unpublished(client, sb["id"])
    a_entry = next(i for i in unpub_after["items"] if i["target_id"] == obj_a["id"])
    assert a_entry["undo_event_id"] == post_ev_id
    assert a_entry["after"]["description"] == "乙合并后再改A"

    undone_post = _undo(client, sb["id"], post_ev_id)
    assert undone_post.status_code == 200, undone_post.text
    restored_a = next(
        o for o in undone_post.json()["session"]["draft"]["object_types"] if o["id"] == obj_a["id"]
    )
    assert restored_a["description"] == "乙合并A"
    assert restored_a["display_name"] == "甲显示名A"

    # Publishing session B preserves A's published obj_b and obj_a.display_name.
    pub_b = publish(client, _current(client, sb["id"]))
    assert pub_b.status_code == 200, pub_b.text
    snap = published_snapshot(client)
    by_id = {o["id"]: o for o in snap["object_types"]}
    assert by_id[obj_b["id"]]["description"] == "甲发布B"
    assert by_id[obj_a["id"]]["display_name"] == "甲显示名A"
    assert by_id[obj_a["id"]]["description"] == "乙合并A"


def test_resolve_merge_keeps_local_field_visible_when_same_element_syncs_other_field(client):
    """Review1 regression #1: syncing one field on an element never hides the local
    unpublished edit on another field of the same element."""
    session_a = create_session(client)
    session_b = create_session(client)
    obj_a, obj_b = session_a["draft"]["object_types"][:2]

    # Session A edits obj_a.display_name and obj_b.description, publishes v2.
    _apply(
        client,
        session_a["id"],
        [
            {
                "operation": "patch",
                "target_kind": "object_type",
                "target_id": obj_a["id"],
                "fields": {"display_name": "甲新标题"},
            },
            {
                "operation": "patch",
                "target_kind": "object_type",
                "target_id": obj_b["id"],
                "fields": {"description": "甲冲突B"},
            },
        ],
    )
    pub_a = publish(client, _current(client, session_a["id"]))
    assert pub_a.status_code == 200, pub_a.text
    v2_id = pub_a.json()["version"]["version_id"]

    # Session B edits obj_a.description (no conflict with A's display_name) and obj_b.description (conflict).
    _apply(
        client,
        session_b["id"],
        [
            {
                "operation": "patch",
                "target_kind": "object_type",
                "target_id": obj_a["id"],
                "fields": {"description": "乙保留说明"},
            },
            {
                "operation": "patch",
                "target_kind": "object_type",
                "target_id": obj_b["id"],
                "fields": {"description": "乙冲突B"},
            },
        ],
    )
    sb = _current(client, session_b["id"])
    conflicts = client.post(
        ROOT + f"/sessions/{sb['id']}/publish-preview",
        json={"expected_session_revision": sb["revision"]},
    ).json()["error"]["conflicts"]
    resolved = client.post(
        ROOT + f"/sessions/{sb['id']}/resolve-merge",
        json={
            "expected_session_revision": sb["revision"],
            "expected_current_version_id": v2_id,
            "resolutions": {c["key"]: {"choice": "latest"} for c in conflicts},
        },
    )
    assert resolved.status_code == 200, resolved.text

    # obj_b chose latest -> disappears from unpublished list;
    # obj_a STILL appears in unpublished list with its local description diff (undo_event_id=None).
    items = _unpublished(client, sb["id"])["items"]
    assert [i["target_id"] for i in items] == [obj_a["id"]]
    assert items[0]["before"]["display_name"] == "甲新标题"
    assert items[0]["after"]["display_name"] == "甲新标题"
    assert items[0]["after"]["description"] == "乙保留说明"
    assert [fc["path"] for fc in items[0]["field_changes"]] == ["description"]
    assert items[0]["undo_event_id"] is None


def test_definition_change_breaking_staged_instance_rejected_atomically(client):
    """Fix #2: deleting a definition referenced by a staged instance fails atomically."""
    session = create_session(client)
    draft = session["draft"]
    customer = next(o for o in draft["object_types"] if o["name"] == "customer")
    order = next(o for o in draft["object_types"] if o["name"] == "order")
    link_type = draft["link_types"][0]
    src_type, tgt_type = (
        (order, customer) if link_type["source_type_id"] == order["id"] else (customer, order)
    )
    src_vals = {"order_no": "O-BRK-1"} if src_type["name"] == "order" else {"label": "源"}
    tgt_vals = {"label": "客"} if tgt_type["name"] == "customer" else {"order_no": "O-BRK-2"}

    staged = _apply(
        client,
        session["id"],
        [
            {"operation": "create", "target_kind": "material_object", "client_ref": "s", "fields": {"type_id": src_type["id"], "values": src_vals}},
            {"operation": "create", "target_kind": "material_object", "client_ref": "t", "fields": {"type_id": tgt_type["id"], "values": tgt_vals}},
            {"operation": "create", "target_kind": "material_link", "client_ref": "l", "fields": {"type_id": link_type["id"], "source_id": {"client_ref": "s"}, "target_id": {"client_ref": "t"}}},
        ],
    )
    link_id = next(w["target_id"] for w in staged["written"] if w["client_ref"] == "l")
    before_session = _current(client, session["id"])
    before_events = _unpublished(client, session["id"])["items"]

    # Deleting link_type while staged material_link references it must be rejected!
    with pytest.raises(ServiceError) as exc:
        _apply(
            client,
            session["id"],
            [{"operation": "delete", "target_kind": "link_type", "target_id": link_type["id"]}],
        )
    assert exc.value.status_code == 422
    assert exc.value.code == "VALIDATION_FAILED"

    # Draft, staged instances, and change events are all completely untouched.
    after_session = _current(client, session["id"])
    assert after_session["revision"] == before_session["revision"]
    assert after_session["draft"] == before_session["draft"]
    assert _unpublished(client, session["id"])["items"] == before_events
    with client.app.state.session_factory() as db:
        assert db.get(InstanceLinkRecord, link_id).state == "staged"


def test_pre_upgrade_change_events_visible_in_list_without_undo(client):
    """Fix #3 / Fix2 #1-#2: pre-upgrade draft diffs remain visible in the list without
    an undo_event_id, and direct undo returns 409 CHANGE_PRE_UPGRADE."""
    from datetime import UTC, datetime, timedelta

    from ontofoundry_api.db_models import ChangeLogCutoffRecord
    from ontofoundry_api.services import change_log

    session = create_session(client)
    customer = session["draft"]["object_types"][0]
    cutoff_time = datetime.now(UTC) - timedelta(seconds=5)
    pre_time = cutoff_time - timedelta(minutes=10)

    # Seed cutoff, pre-upgrade draft mutation, and pre-upgrade event directly in DB.
    with client.app.state.session_factory() as db:
        db.add(ChangeLogCutoffRecord(name="draft_undo", cutoff_at=cutoff_time))
        row = db.get(ModelingSessionRecord, session["id"])
        updated_draft = deepcopy(row.draft_json)
        updated_draft["object_types"][0]["description"] = "升级前已接受"
        row.draft_json = updated_draft
        pre_event = change_log.record_draft_event(
            db,
            workspace_id=session["workspace_id"],
            session_id=session["id"],
            actor_id=DEV_USER_ID,
            actor_kind="human",
            action="updated",
            target_kind="object_type",
            target_id=customer["id"],
            before=customer,
            after={**customer, "description": "升级前已接受"},
            at=pre_time,
        )
        pre_event_id = pre_event.id
        db.commit()

    # Apply one post-upgrade change on the second object.
    other = session["draft"]["object_types"][1]
    post = _apply(
        client,
        session["id"],
        [
            {
                "operation": "patch",
                "target_kind": "object_type",
                "target_id": other["id"],
                "fields": {"description": "升级后修改"},
            }
        ],
    )
    post_event_id = post["written"][0]["event_id"]

    # Both diffs are visible in the list; pre-upgrade has undo_event_id=None, post-upgrade has post_event_id.
    listed = _unpublished(client, session["id"])
    assert listed["total"] == 2
    by_target = {i["target_id"]: i for i in listed["items"]}
    assert by_target[customer["id"]]["after"]["description"] == "升级前已接受"
    assert by_target[customer["id"]]["undo_event_id"] is None
    assert by_target[customer["id"]]["undoable_event_ids"] == []
    assert by_target[other["id"]]["undo_event_id"] == post_event_id

    # Direct undo of pre-upgrade event returns 409 CHANGE_PRE_UPGRADE.
    rejected = _undo(client, session["id"], pre_event_id)
    assert rejected.status_code == 409
    assert rejected.json()["error"]["code"] == "CHANGE_PRE_UPGRADE"


def test_undo_blocked_by_incompatible_link_names_blocking_element_and_creating_event(client):
    """Fix #4 / Fix2 #6: undo blocked by endpoint type mismatch names the blocking link
    and its CREATING event id (even after a later evidence patch on that link)."""
    session = create_session(client)
    draft = session["draft"]
    customer = next(o for o in draft["object_types"] if o["name"] == "customer")
    order = next(o for o in draft["object_types"] if o["name"] == "order")
    link_type = draft["link_types"][0]
    src_type, tgt_type = (
        (order, customer) if link_type["source_type_id"] == order["id"] else (customer, order)
    )
    src_vals = {"order_no": "O-BLK"} if src_type["name"] == "order" else {"label": "源端"}
    tgt_vals = {"label": "目标端"} if tgt_type["name"] == "customer" else {"order_no": "O-TGT"}

    # 1. Stage obj1 as tgt_type, and partner as tgt_type.
    r1 = _apply(
        client,
        session["id"],
        [
            {"operation": "create", "target_kind": "material_object", "client_ref": "o1", "fields": {"type_id": tgt_type["id"], "values": tgt_vals}},
            {"operation": "create", "target_kind": "material_object", "client_ref": "partner", "fields": {"type_id": tgt_type["id"], "values": {**tgt_vals}}},
        ],
    )
    o1_id = next(w["target_id"] for w in r1["written"] if w["client_ref"] == "o1")
    partner_id = next(w["target_id"] for w in r1["written"] if w["client_ref"] == "partner")

    # 2. Change o1 from tgt_type to src_type.
    r2 = _apply(
        client,
        session["id"],
        [
            {
                "operation": "patch",
                "target_kind": "material_object",
                "target_id": o1_id,
                "fields": {"type_id": src_type["id"], "values": src_vals},
            }
        ],
    )
    type_change_event_id = r2["written"][0]["event_id"]

    # 3. Create link requiring src_type -> tgt_type using o1 -> partner.
    r3 = _apply(
        client,
        session["id"],
        [
            {
                "operation": "create",
                "target_kind": "material_link",
                "client_ref": "blk_link",
                "fields": {"type_id": link_type["id"], "source_id": o1_id, "target_id": partner_id},
            }
        ],
    )
    link_event_id = r3["written"][0]["event_id"]
    link_id = r3["written"][0]["target_id"]

    # 4. Patch the link later to attach manual evidence (must NOT replace link_event_id in blocker hint!).
    r4 = _apply(
        client,
        session["id"],
        [
            {
                "operation": "patch",
                "target_kind": "material_link",
                "target_id": link_id,
                "fields": {"evidence": [{"kind": "manual", "note": "后来补录的证据"}]},
            }
        ],
    )
    evidence_patch_event_id = r4["written"][0]["event_id"]
    assert evidence_patch_event_id != link_event_id

    # 5. Undoing type_change_event_id names the blocking link & its CREATING event_id (not evidence patch).
    blocked = _undo(client, session["id"], type_change_event_id)
    assert blocked.status_code == 409, blocked.text
    err = blocked.json()["error"]
    assert err["code"] == "UNDO_BLOCKED"
    assert link_event_id in err["message"]
    assert evidence_patch_event_id not in err["message"]
    assert any(
        b["target_id"] == link_id and b["event_id"] == link_event_id and b["display_name"] in err["message"]
        for b in err["blockers"]
    )

    # 6. Following the hint (undoing link_event_id) cascades the evidence patch and unblocks type change undo!
    undo_link = _undo(client, session["id"], link_event_id)
    assert undo_link.status_code == 200, undo_link.text
    assert set(undo_link.json()["undone_event_ids"]) == {link_event_id, evidence_patch_event_id}
    ok = _undo(client, session["id"], type_change_event_id)
    assert ok.status_code == 200, ok.text
    with client.app.state.session_factory() as db:
        assert db.get(DocumentInstanceRecord, o1_id).type_id == tgt_type["id"]


def test_publish_issues_matches_publish_preview_across_sessions(client):
    """Fix #6: /publish-issues evaluates the 3-way merged result just like publish-preview."""
    from ontofoundry_api.db_models import MetadataSnapshotRecord

    # 1. Publish v1 with a document-only (unbound) object_type `fiction_contract`.
    seed = create_session(client)
    created = _apply(
        client,
        seed["id"],
        [
            {
                "operation": "create",
                "target_kind": "object_type",
                "client_ref": "c_obj",
                "fields": {"name": "fiction_contract", "display_name": "合同"},
            },
            {
                "operation": "create",
                "target_kind": "property",
                "client_ref": "c_no",
                "fields": {
                    "owner_type_id": {"client_ref": "c_obj"},
                    "name": "contract_no",
                    "value_kind": "string",
                    "identifier": True,
                    "unique": True,
                },
            },
        ],
    )
    contract_id = next(w["target_id"] for w in created["written"] if w["client_ref"] == "c_obj")
    assert publish(client, _current(client, seed["id"])).status_code == 200

    # 2. Both Session A and Session B branch from v1.
    session_a = create_session(client)
    session_b = create_session(client)

    # 3. Session B binds a synced table & mapping to fiction_contract and publishes v2.
    conn_id = str(uuid4())
    with client.app.state.session_factory() as db:
        db.add(
            ConnectionRecord(
                id=conn_id,
                workspace_id=session_b["workspace_id"],
                name="虚构合同库",
                kind="mysql",
                config_json={"database": "fiction_crm", "schemas": ["fiction_crm"]},
                secret_encrypted="",
            )
        )
        db.add(
            MetadataSnapshotRecord(
                connection_id=conn_id,
                schema_name="fiction_crm",
                snapshot_json={
                    "tables": [
                        {
                            "name": "t_contract",
                            "columns": [{"name": "contract_no", "type": "varchar(64)"}],
                        }
                    ]
                },
            )
        )
        db.commit()
    _apply(
        client,
        session_b["id"],
        [
            {
                "operation": "create",
                "target_kind": "dataset",
                "client_ref": "ds_c",
                "fields": {
                    "name": "fiction_contract_tbl",
                    "source_kind": "table",
                    "connection_id": conn_id,
                    "schema_name": "fiction_crm",
                    "table_name": "t_contract",
                },
            },
            {
                "operation": "create",
                "target_kind": "mapping",
                "client_ref": "map_c",
                "fields": {
                    "type_id": contract_id,
                    "binding_mode": "independent",
                    "sources": [
                        {
                            "id": "main",
                            "dataset_id": {"client_ref": "ds_c"},
                            "key_columns": ["contract_no"],
                        }
                    ],
                    "fields": {
                        "contract_no": {"kind": "column", "source_id": "main", "column": "contract_no"}
                    },
                },
            },
        ],
    )
    assert publish(client, _current(client, session_b["id"])).status_code == 200

    # 4. Session A (still on v1 without mapping) adds a new property `sign_region`.
    _apply(
        client,
        session_a["id"],
        [
            {
                "operation": "create",
                "target_kind": "property",
                "client_ref": "p_reg",
                "fields": {
                    "owner_type_id": contract_id,
                    "name": "sign_region",
                    "value_kind": "string",
                },
            }
        ],
    )
    sa_cur = _current(client, session_a["id"])
    preview = client.post(
        ROOT + f"/sessions/{sa_cur['id']}/publish-preview",
        json={"expected_session_revision": sa_cur["revision"]},
    )
    assert preview.status_code == 200, preview.text
    issues = _publish_issues(client, sa_cur["id"])
    assert preview.json()["validation"]["publishable"] is False
    assert issues["publishable"] is False
    assert any(
        i["code"] == "PROPERTY_UNBOUND" and "sign_region" in i["message"]
        for i in issues["issues"]
    )


def test_query_dataset_readonly_sql_enforced_with_and_without_connection(client):
    """Fix #7: read-only SQL check runs on both bound and unbound query datasets."""
    session = create_session(client)
    conn_id = str(uuid4())
    with client.app.state.session_factory() as db:
        db.add(
            ConnectionRecord(
                id=conn_id,
                workspace_id=session["workspace_id"],
                name="虚构查询库",
                kind="mysql",
                config_json={"database": "fiction_q", "schemas": ["fiction_q"]},
                secret_encrypted="",
            )
        )
        db.commit()

    # 1. Unbound query dataset with non-SELECT SQL -> rejected with SQL_NOT_READ_ONLY.
    with pytest.raises(ServiceError) as exc:
        _apply(
            client,
            session["id"],
            [
                {
                    "operation": "create",
                    "target_kind": "dataset",
                    "client_ref": "unbound_dml",
                    "fields": {
                        "name": "fiction_unbound_dml",
                        "source_kind": "query",
                        "query_sql": "DELETE FROM fiction_q.orders",
                    },
                }
            ],
        )
    assert exc.value.status_code == 422
    assert exc.value.code == "SQL_NOT_READ_ONLY"

    # 2. Bound query dataset with multi-statement SQL -> rejected with SQL_MULTIPLE_STATEMENTS.
    with pytest.raises(ServiceError) as exc:
        _apply(
            client,
            session["id"],
            [
                {
                    "operation": "create",
                    "target_kind": "dataset",
                    "client_ref": "bound_multi",
                    "fields": {
                        "name": "fiction_bound_multi",
                        "source_kind": "query",
                        "connection_id": conn_id,
                        "query_sql": "SELECT 1; SELECT 2",
                    },
                }
            ],
        )
    assert exc.value.status_code == 422
    assert exc.value.code == "SQL_MULTIPLE_STATEMENTS"

    # 3. Unbound query dataset with valid SELECT -> succeeds with CONNECTION_UNBOUND issue.
    ok = _apply(
        client,
        session["id"],
        [
            {
                "operation": "create",
                "target_kind": "dataset",
                "client_ref": "unbound_select",
                "fields": {
                    "name": "fiction_unbound_select",
                    "source_kind": "query",
                    "query_sql": "SELECT id FROM fiction_q.orders",
                },
            }
        ],
    )
    assert any(i["code"] == "CONNECTION_UNBOUND" for i in ok["issues"])


@pytest.mark.parametrize(
    ("target_kind", "fields", "expected_path"),
    [
        ("mapping", {"type_id": "{customer_id}", "sources": None}, "sources"),
        ("mapping", {"type_id": "{customer_id}", "sources": ["bad"]}, "sources[0]"),
        ("mapping", {"type_id": "{customer_id}", "inherited_link_bindings": "bad"}, "inherited_link_bindings"),
        (
            "mapping",
            {
                "type_id": "{customer_id}",
                "inherited_link_bindings": [{"link_type_id": "{link_type_id}", "data_join": None}],
            },
            "inherited_link_bindings[0].data_join",
        ),
        ("object_type", {"name": "fiction_bad_derived", "derived_by": "bad"}, "derived_by"),
        (
            "object_type",
            {"name": "fiction_bad_derived_path", "derived_by": [{"conditions": [{"path": None}]}]},
            "derived_by[0].conditions[0].path",
        ),
        (
            "link_type",
            {
                "name": "fiction_bad_join",
                "source_type_id": "{customer_id}",
                "target_type_id": "{order_id}",
                "data_join": {"kind": "direct", "source_property_ids": None, "target_property_ids": []},
            },
            "data_join.source_property_ids",
        ),
        (
            "link_type",
            {
                "name": "fiction_bad_join_kind",
                "source_type_id": "{customer_id}",
                "target_type_id": "{order_id}",
                "data_join": {"kind": None},
            },
            "data_join.kind",
        ),
        (
            "link_type",
            {
                "name": "fiction_bad_source_key",
                "source_type_id": "{customer_id}",
                "target_type_id": "{order_id}",
                "data_join": {
                    "kind": "mapping_table",
                    "dataset_id": "{dataset_id}",
                    "source_columns": ["a"],
                    "target_columns": ["b"],
                    "source_key": None,
                    "target_key": {"kind": "mapping_key"},
                },
            },
            "data_join.source_key",
        ),
        (
            "link_type",
            {
                "name": "fiction_bad_target_key",
                "source_type_id": "{customer_id}",
                "target_type_id": "{order_id}",
                "data_join": {
                    "kind": "mapping_table",
                    "dataset_id": "{dataset_id}",
                    "source_columns": ["a"],
                    "target_columns": ["b"],
                    "source_key": {"kind": "mapping_key"},
                    "target_key": None,
                },
            },
            "data_join.target_key",
        ),
        (
            "link_type",
            {
                "name": "fiction_bad_key_props",
                "source_type_id": "{customer_id}",
                "target_type_id": "{order_id}",
                "data_join": {
                    "kind": "mapping_table",
                    "dataset_id": "{dataset_id}",
                    "source_columns": ["a"],
                    "target_columns": ["b"],
                    "source_key": {"kind": "properties", "property_ids": None},
                    "target_key": {"kind": "mapping_key"},
                },
            },
            "data_join.source_key.property_ids",
        ),
        (
            "metric",
            {
                "name": "fiction_bad_filter",
                "kind": "atomic",
                "aggregation": "count",
                "filters": [{"column": None, "op": "eq", "value": "x"}],
            },
            "filters[0].column",
        ),
        ("object_type", {"name": "fiction_bad_ev", "evidence": "not-a-list"}, "evidence"),
    ],
)
def test_invalid_container_field_types_return_422_with_field_path(
    client, target_kind, fields, expected_path
):
    """Fix #8 / Fix2 #7: malformed nested containers return 422 VALIDATION_FAILED with field path, never 500."""
    session = create_session(client)
    customer_id = next(o["id"] for o in session["draft"]["object_types"] if o["name"] == "customer")
    order_id = next(o["id"] for o in session["draft"]["object_types"] if o["name"] == "order")
    link_type_id = session["draft"]["link_types"][0]["id"]
    dataset_id = session["draft"]["datasets"][0]["id"]

    def _subst(val):
        if isinstance(val, str):
            return val.format(
                customer_id=customer_id,
                order_id=order_id,
                link_type_id=link_type_id,
                dataset_id=dataset_id,
            )
        if isinstance(val, list):
            return [_subst(v) for v in val]
        if isinstance(val, dict):
            return {k: _subst(v) for k, v in val.items()}
        return val

    resolved = _subst(fields)
    with pytest.raises(ServiceError) as exc:
        _apply(
            client,
            session["id"],
            [{"operation": "create", "target_kind": target_kind, "client_ref": "bad", "fields": resolved}],
        )
    assert exc.value.status_code == 422
    assert exc.value.code == "VALIDATION_FAILED"
    assert any(err["path"] == expected_path for err in (exc.value.details or {}).get("errors", []))


# --- 9. Review fix round 2 regressions (#3, #4, #5) ---------------------------


def test_publish_issues_returns_structural_failure_on_invalid_three_way_merge(client):
    """Fix2 #3: structurally invalid 3-way merge returns failure report (200, publishable=False),
    skipping dataset_checks instead of crashing with 500."""
    seed = create_session(client)
    created = _apply(
        client,
        seed["id"],
        [
            {
                "operation": "create",
                "target_kind": "object_type",
                "client_ref": "p_parent",
                "fields": {"name": "fiction_parent", "display_name": "父对象"},
            },
            {
                "operation": "create",
                "target_kind": "property",
                "client_ref": "p_tier",
                "fields": {
                    "owner_type_id": {"client_ref": "p_parent"},
                    "name": "tier",
                    "value_kind": "string",
                },
            },
            {
                "operation": "create",
                "target_kind": "object_type",
                "client_ref": "p_child",
                "fields": {
                    "name": "fiction_child",
                    "display_name": "子对象",
                    "extends": {"client_ref": "p_parent"},
                },
            },
        ],
    )
    ids = {w["client_ref"]: w["target_id"] for w in created["written"]}
    assert publish(client, _current(client, seed["id"])).status_code == 200

    session_a = create_session(client)
    session_b = create_session(client)

    # Session B adds derived_by referencing parent's property on p_child and publishes v2.
    _apply(
        client,
        session_b["id"],
        [
            {
                "operation": "patch",
                "target_kind": "object_type",
                "target_id": ids["p_child"],
                "fields": {
                    "derived_by": [
                        {
                            "kind": "simple",
                            "conditions": [
                                {
                                    "path": {"property_id": ids["p_tier"], "links": []},
                                    "operator": "eq",
                                    "values": ["vip"],
                                }
                            ],
                        }
                    ]
                },
            }
        ],
    )
    assert publish(client, _current(client, session_b["id"])).status_code == 200

    # Session A removes extends from p_child -> clean 3-way merge yields derived_by without extends!
    _apply(
        client,
        session_a["id"],
        [
            {
                "operation": "patch",
                "target_kind": "object_type",
                "target_id": ids["p_child"],
                "fields": {"extends": None},
            }
        ],
    )

    issues = _publish_issues(client, session_a["id"])
    assert issues["publishable"] is False
    assert any(i["category"] == "structure" for i in issues["issues"])

    sa_cur = _current(client, session_a["id"])
    preview = client.post(
        ROOT + f"/sessions/{sa_cur['id']}/publish-preview",
        json={"expected_session_revision": sa_cur["revision"]},
    )
    assert preview.status_code == 200, preview.text
    assert preview.json()["validation"]["publishable"] is False


def test_broken_staged_instance_does_not_block_unrelated_save_but_blocks_publish(client):
    """Fix2 #4: an already-broken staged instance does not prevent saving unrelated definitions,
    while publish-issues and publish still reject it."""
    session_a = create_session(client)
    session_b = create_session(client)
    draft = session_a["draft"]
    customer = next(o for o in draft["object_types"] if o["name"] == "customer")
    order = next(o for o in draft["object_types"] if o["name"] == "order")
    link_type = draft["link_types"][0]
    src_type, tgt_type = (
        (order, customer) if link_type["source_type_id"] == order["id"] else (customer, order)
    )
    src_vals = {"order_no": "O-ORPHAN"} if src_type["name"] == "order" else {"label": "源"}
    tgt_vals = {"label": "客"} if tgt_type["name"] == "customer" else {"order_no": "O-ORPHAN2"}

    # Session A stages a material_link referencing link_type AND edits customer.description (for conflict).
    _apply(
        client,
        session_a["id"],
        [
            {"operation": "create", "target_kind": "material_object", "client_ref": "s", "fields": {"type_id": src_type["id"], "values": src_vals}},
            {"operation": "create", "target_kind": "material_object", "client_ref": "t", "fields": {"type_id": tgt_type["id"], "values": tgt_vals}},
            {"operation": "create", "target_kind": "material_link", "client_ref": "l", "fields": {"type_id": link_type["id"], "source_id": {"client_ref": "s"}, "target_id": {"client_ref": "t"}}},
            {"operation": "patch", "target_kind": "object_type", "target_id": customer["id"], "fields": {"description": "甲说明"}},
        ],
    )

    # Session B deletes link_type and edits customer.description, then publishes v2.
    _apply(
        client,
        session_b["id"],
        [
            {"operation": "delete", "target_kind": "link_type", "target_id": link_type["id"]},
            {"operation": "patch", "target_kind": "object_type", "target_id": customer["id"], "fields": {"description": "乙说明"}},
        ],
    )
    pub_b = publish(client, _current(client, session_b["id"]))
    assert pub_b.status_code == 200, pub_b.text
    v2_id = pub_b.json()["version"]["version_id"]

    # Session A resolves the conflict on customer -> syncs deletion of link_type, leaving staged link broken!
    sa = _current(client, session_a["id"])
    conflicts = client.post(
        ROOT + f"/sessions/{sa['id']}/publish-preview",
        json={"expected_session_revision": sa["revision"]},
    ).json()["error"]["conflicts"]
    resolved = client.post(
        ROOT + f"/sessions/{sa['id']}/resolve-merge",
        json={
            "expected_session_revision": sa["revision"],
            "expected_current_version_id": v2_id,
            "resolutions": {c["key"]: {"choice": "latest"} for c in conflicts},
        },
    )
    assert resolved.status_code == 200, resolved.text

    # Session A can STILL edit an unrelated object_type (order) without being blocked by the broken staged link!
    ok = _apply(
        client,
        sa["id"],
        [
            {
                "operation": "patch",
                "target_kind": "object_type",
                "target_id": order["id"],
                "fields": {"description": "无关修改应成功"},
            }
        ],
    )
    assert len(ok["written"]) == 1

    # Publishing and /publish-issues STILL block on the broken staged link!
    issues = _publish_issues(client, sa["id"])
    assert issues["publishable"] is False
    assert any(i["category"] == "instance" for i in issues["issues"])
    pub_a = publish(client, _current(client, sa["id"]))
    assert pub_a.status_code == 409
    assert pub_a.json()["error"]["code"] == "INSTANCE_REFERENCES_BLOCK_PUBLISH"


def test_unpublished_changes_cursor_pagination_across_definitions_and_instances(client):
    """Fix2 #5: cursor + limit pagination spans definition and staged instance diffs cleanly,
    validates cursors, and supports SQL-pushed actor filtering."""
    session = create_session(client)
    other_user = str(uuid4())
    with client.app.state.session_factory() as db:
        db.add(UserRecord(id=other_user, username="fiction-pager", display_name="分页用户"))
        db.commit()

    customer = next(o for o in session["draft"]["object_types"] if o["name"] == "customer")

    # Create 2 definition diffs + 3 staged instance diffs (total 5) across 2 actors.
    r1 = _apply(
        client,
        session["id"],
        [
            {"operation": "create", "target_kind": "object_type", "client_ref": "o_a", "fields": {"name": "fiction_pg_a", "display_name": "甲"}},
            {"operation": "create", "target_kind": "object_type", "client_ref": "o_b", "fields": {"name": "fiction_pg_b", "display_name": "乙"}},
            {"operation": "create", "target_kind": "material_object", "client_ref": "i_1", "fields": {"type_id": customer["id"], "values": {"label": "实例1"}}},
            {"operation": "create", "target_kind": "material_object", "client_ref": "i_2", "fields": {"type_id": customer["id"], "values": {"label": "实例2"}}},
        ],
        actor=DEV_USER_ID,
        actor_kind="agent",
    )
    r2 = _apply(
        client,
        session["id"],
        [
            {"operation": "create", "target_kind": "material_object", "client_ref": "i_3", "fields": {"type_id": customer["id"], "values": {"label": "实例3"}}},
        ],
        actor=other_user,
        actor_kind="human",
    )
    expected_ids = sorted(
        [w["target_id"] for w in r1["written"]] + [w["target_id"] for w in r2["written"]]
    )

    # Walk all pages with limit=2.
    collected = []
    cursor = None
    pages = 0
    while True:
        params = {"limit": 2}
        if cursor is not None:
            params["cursor"] = cursor
        page = _unpublished(client, session["id"], **params)
        assert page["total"] == 5
        collected.extend(page["items"])
        pages += 1
        cursor = page["next_cursor"]
        if cursor is None:
            break
    assert pages == 3
    assert [i["target_id"] for i in collected] == expected_ids

    # Actor filter + pagination returns only other_user's item.
    human_page = _unpublished(client, session["id"], actor_id=other_user, limit=1)
    assert human_page["total"] == 1
    assert human_page["next_cursor"] is None
    assert [i["target_id"] for i in human_page["items"]] == [r2["written"][0]["target_id"]]

    # Invalid cursor returns 422 INVALID_CURSOR.
    bad = client.get(
        ROOT + f"/sessions/{session['id']}/unpublished-changes",
        params={"cursor": "non-existent-cursor"},
    )
    assert bad.status_code == 422
    assert bad.json()["error"]["code"] == "INVALID_CURSOR"


def test_unpublished_changes_reports_session_revision_and_stale_undo_returns_409(client):
    """C2 fix1 #4: unpublished-changes returns session_revision; undoing with a stale
    revision is rejected with 409 SESSION_REVISION_CHANGED so unseen later edits are
    never silently cascade-undone."""
    session = create_session(client)
    first = _apply(
        client,
        session["id"],
        [
            {
                "operation": "create",
                "target_kind": "object_type",
                "client_ref": "vendor",
                "fields": {"name": "fiction_vendor", "display_name": "虚构供应商", "description": "初版"},
            }
        ],
    )
    vendor_id = first["written"][0]["target_id"]

    initial_page = _unpublished(client, session["id"])
    cur_after_first = _current(client, session["id"])
    assert initial_page["session_revision"] == cur_after_first["revision"]
    vendor_item = next(i for i in initial_page["items"] if i["target_id"] == vendor_id)
    assert vendor_item["undo_event_id"] is not None

    # Another edit modifies the same object, advancing session revision.
    _apply(
        client,
        session["id"],
        [
            {
                "operation": "patch",
                "target_kind": "object_type",
                "target_id": vendor_id,
                "fields": {"description": "他人补充后的描述"},
            }
        ],
        actor_kind="human",
    )

    # Undoing using the revision captured when the stale card was loaded returns 409.
    stale_resp = _undo(
        client,
        session["id"],
        vendor_item["undo_event_id"],
        expected_revision=initial_page["session_revision"],
    )
    assert stale_resp.status_code == 409
    assert stale_resp.json()["error"]["code"] == "SESSION_REVISION_CHANGED"

    # The later edit remains intact in the draft.
    after_cur = _current(client, session["id"])
    vendor = next(o for o in after_cur["draft"]["object_types"] if o["id"] == vendor_id)
    assert vendor["description"] == "他人补充后的描述"


# --- 10. Phase 3 Track H: core fixes (undo extends precision & publish 422) ---


def test_undo_extends_change_keeps_independent_added_property(client):
    """P1: undoing an extends change must not cascade-delete an independent property
    added on the subtype afterward."""
    seed = create_session(client)
    created = _apply(
        client,
        seed["id"],
        [
            {
                "operation": "create",
                "target_kind": "object_type",
                "client_ref": "asset",
                "fields": {"name": "fiction_asset", "display_name": "资产"},
            },
            {
                "operation": "create",
                "target_kind": "property",
                "client_ref": "asset_code",
                "fields": {
                    "owner_type_id": {"client_ref": "asset"},
                    "name": "asset_code",
                    "display_name": "资产编码",
                    "value_kind": "string",
                },
            },
            {
                "operation": "create",
                "target_kind": "object_type",
                "client_ref": "device",
                "fields": {"name": "fiction_device", "display_name": "设备"},
            },
        ],
    )
    ids = {w["client_ref"]: w["target_id"] for w in created["written"]}
    assert publish(client, _current(client, seed["id"])).status_code == 200

    session = create_session(client)
    ext_res = _apply(
        client,
        session["id"],
        [
            {
                "operation": "patch",
                "target_kind": "object_type",
                "target_id": ids["device"],
                "fields": {"extends": ids["asset"]},
            }
        ],
    )
    extends_event_id = ext_res["written"][0]["event_id"]

    note_res = _apply(
        client,
        session["id"],
        [
            {
                "operation": "create",
                "target_kind": "property",
                "client_ref": "inspection_note",
                "fields": {
                    "owner_type_id": ids["device"],
                    "name": "inspection_note",
                    "display_name": "巡检备注",
                    "value_kind": "string",
                },
            }
        ],
    )
    note_prop_id = note_res["written"][0]["target_id"]

    # Preview in unpublished-changes must report no dependent cascade for extends.
    listing = _unpublished(client, session["id"])
    device_entry = next(i for i in listing["items"] if i["target_id"] == ids["device"])
    assert device_entry["undo_event_id"] == extends_event_id
    assert device_entry["dependent_event_ids"] == []

    # Undoing extends reverts only the extends patch and preserves inspection_note.
    undone = _undo(client, session["id"], extends_event_id)
    assert undone.status_code == 200, undone.text
    assert undone.json()["undone_event_ids"] == [extends_event_id]

    draft = undone.json()["session"]["draft"]
    device = next(o for o in draft["object_types"] if o["id"] == ids["device"])
    assert device["extends"] is None
    assert any(p["id"] == note_prop_id and p["name"] == "inspection_note" for p in draft["properties"])


def test_undo_extends_change_cascades_events_broken_by_losing_inherited_property(client):
    """P1 counter-example: undoing an extends change must still cascade events that
    actually become invalid without the parent (rule and instance using inherited
    property), while keeping independent properties intact."""
    seed = create_session(client)
    created = _apply(
        client,
        seed["id"],
        [
            {
                "operation": "create",
                "target_kind": "object_type",
                "client_ref": "asset",
                "fields": {"name": "fiction_base_asset", "display_name": "基础资产"},
            },
            {
                "operation": "create",
                "target_kind": "property",
                "client_ref": "asset_code",
                "fields": {
                    "owner_type_id": {"client_ref": "asset"},
                    "name": "asset_code",
                    "display_name": "资产编码",
                    "value_kind": "string",
                },
            },
            {
                "operation": "create",
                "target_kind": "object_type",
                "client_ref": "device",
                "fields": {"name": "fiction_field_device", "display_name": "现场设备"},
            },
        ],
    )
    ids = {w["client_ref"]: w["target_id"] for w in created["written"]}
    assert publish(client, _current(client, seed["id"])).status_code == 200

    session = create_session(client)
    ext_res = _apply(
        client,
        session["id"],
        [
            {
                "operation": "patch",
                "target_kind": "object_type",
                "target_id": ids["device"],
                "fields": {"extends": ids["asset"]},
            }
        ],
    )
    extends_event_id = ext_res["written"][0]["event_id"]

    # Independent property on device (must survive undo).
    note_res = _apply(
        client,
        session["id"],
        [
            {
                "operation": "create",
                "target_kind": "property",
                "client_ref": "inspection_note",
                "fields": {
                    "owner_type_id": ids["device"],
                    "name": "inspection_note",
                    "display_name": "巡检备注",
                    "value_kind": "string",
                },
            }
        ],
    )
    note_prop_id = note_res["written"][0]["target_id"]
    note_event_id = note_res["written"][0]["event_id"]

    # Rule referencing inherited asset_code (must cascade-undo).
    rule_res = _apply(
        client,
        session["id"],
        [
            {
                "operation": "create",
                "target_kind": "rule",
                "client_ref": "r_code_nonempty",
                "fields": {
                    "name": "device_asset_code_present",
                    "display_name": "资产编码非空",
                    "owner_kind": "object_type",
                    "owner_id": ids["device"],
                    "rule_kind": "constraint",
                    "expression": "fiction_field_device.asset_code != ''",
                },
            }
        ],
    )
    rule_id = rule_res["written"][0]["target_id"]
    rule_event_id = rule_res["written"][0]["event_id"]

    # Staged instance referencing inherited asset_code (must cascade-undo).
    inst_res = _apply(
        client,
        session["id"],
        [
            {
                "operation": "create",
                "target_kind": "material_object",
                "client_ref": "dev_inst",
                "fields": {
                    "type_id": ids["device"],
                    "values": {"asset_code": "FA-001", "inspection_note": "正常"},
                },
            }
        ],
    )
    inst_id = inst_res["written"][0]["target_id"]
    inst_event_id = inst_res["written"][0]["event_id"]

    listing = _unpublished(client, session["id"])
    device_entry = next(i for i in listing["items"] if i["target_id"] == ids["device"])
    assert set(device_entry["dependent_event_ids"]) == {rule_event_id, inst_event_id}
    assert note_event_id not in device_entry["dependent_event_ids"]

    undone = _undo(client, session["id"], extends_event_id)
    assert undone.status_code == 200, undone.text
    assert set(undone.json()["undone_event_ids"]) == {
        extends_event_id,
        rule_event_id,
        inst_event_id,
    }

    draft = undone.json()["session"]["draft"]
    device = next(o for o in draft["object_types"] if o["id"] == ids["device"])
    assert device["extends"] is None
    assert all(r["id"] != rule_id for r in draft["rules"])
    assert any(p["id"] == note_prop_id for p in draft["properties"])
    with client.app.state.session_factory() as db:
        base = instance_store.baseline(db, session["workspace_id"], session["id"])
        assert all(i["target_id"] != inst_id for i in base["items"])


def test_publish_and_publish_issues_return_diagnostics_and_422_on_invalid_three_way_merge(client):
    """P2: when a clean 3-way merge is structurally invalid (derived_by without extends),
    /publish-issues returns 200 with diagnostics (publishable=False) and /publish returns
    422 VALIDATION_FAILED with diagnostics instead of 500."""
    seed = create_session(client)
    created = _apply(
        client,
        seed["id"],
        [
            {
                "operation": "create",
                "target_kind": "object_type",
                "client_ref": "parent",
                "fields": {"name": "fiction_merge_parent", "display_name": "合并父类型"},
            },
            {
                "operation": "create",
                "target_kind": "property",
                "client_ref": "tier",
                "fields": {
                    "owner_type_id": {"client_ref": "parent"},
                    "name": "tier",
                    "value_kind": "string",
                },
            },
            {
                "operation": "create",
                "target_kind": "object_type",
                "client_ref": "child",
                "fields": {
                    "name": "fiction_merge_child",
                    "display_name": "合并子类型",
                    "extends": {"client_ref": "parent"},
                },
            },
        ],
    )
    ids = {w["client_ref"]: w["target_id"] for w in created["written"]}
    assert publish(client, _current(client, seed["id"])).status_code == 200

    session_a = create_session(client)
    session_b = create_session(client)

    # Session B adds derived_by referencing parent's property on child and publishes.
    _apply(
        client,
        session_b["id"],
        [
            {
                "operation": "patch",
                "target_kind": "object_type",
                "target_id": ids["child"],
                "fields": {
                    "derived_by": [
                        {
                            "kind": "simple",
                            "conditions": [
                                {
                                    "path": {"property_id": ids["tier"], "links": []},
                                    "operator": "eq",
                                    "values": ["gold"],
                                }
                            ],
                        }
                    ]
                },
            }
        ],
    )
    pub_b = publish(client, _current(client, session_b["id"]))
    assert pub_b.status_code == 200, pub_b.text
    latest_version_number = pub_b.json()["version"]["version"]

    # Session A drops extends from child -> 3-way merge yields derived_by with extends=None.
    _apply(
        client,
        session_a["id"],
        [
            {
                "operation": "patch",
                "target_kind": "object_type",
                "target_id": ids["child"],
                "fields": {"extends": None},
            }
        ],
    )

    # 1. /publish-issues returns 200 with publishable=False and structural diagnostic.
    issues = _publish_issues(client, session_a["id"])
    assert issues["publishable"] is False
    assert any(
        i["category"] == "structure" and i["code"] == "VALIDATION_FAILED" and i["message"]
        for i in issues["issues"]
    )

    # 2. /publish-preview returns 200 with publishable=False and a fallback merged hash.
    sa_cur = _current(client, session_a["id"])
    preview_resp = client.post(
        ROOT + f"/sessions/{sa_cur['id']}/publish-preview",
        json={"expected_session_revision": sa_cur["revision"]},
    )
    assert preview_resp.status_code == 200, preview_resp.text
    preview_body = preview_resp.json()
    assert preview_body["validation"]["publishable"] is False

    # 3. Strict /publish using preview's version and hash returns 422 with diagnostics (not 500).
    pub_strict = client.post(
        ROOT + f"/sessions/{sa_cur['id']}/publish",
        json={
            "expected_session_revision": sa_cur["revision"],
            "expected_current_version_id": preview_body["current_version_id"],
            "expected_merged_snapshot_sha256": preview_body["merged_snapshot_sha256"],
            "expected_instance_change_sequence": preview_body["instance_change_sequence"],
            "message": "should fail with 422",
        },
    )
    assert pub_strict.status_code == 422, pub_strict.text
    err = pub_strict.json()["error"]
    assert err["code"] == "VALIDATION_FAILED"
    assert err["errors"] and err["errors"][0]["message"]

    # Published version did not advance.
    assert client.get(ONTOLOGY + "/version").json()["version"] == latest_version_number
