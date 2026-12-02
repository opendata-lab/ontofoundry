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
from test_modeling import ROOT, create_session, publish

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

        migration.downgrade()
        cols_after = {c["name"] for c in sa.inspect(db).get_columns("change_events")}
        assert "atomic_group_id" not in cols_after
        assert "undone_at" not in cols_after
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

    # 4. Unsafe SQL on a connection-bound dataset -> rejected.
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
                        "schema_name": "fiction_db",
                        "query_sql": "DELETE FROM fiction_db.orders",
                    },
                }
            ],
        )
    assert exc.value.status_code == 422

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
    assert listing["total_active"] == 4
    root_entry = next(item for item in listing["items"] if item["id"] == obj_event_id)
    assert set(root_entry["dependent_event_ids"]) == {patch_event_id, prop_event_id, inst_event_id}

    only_human = _unpublished(client, session["id"], actor_id=other_user)
    assert [i["id"] for i in only_human["items"]] == [patch_event_id]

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

    # Active unpublished list is now empty; include_undone=true shows all 4 marked undone.
    assert _unpublished(client, session["id"])["items"] == []
    with_undone = _unpublished(client, session["id"], include_undone=True)
    assert len(with_undone["items"]) == 4
    assert all(i["undone"] is True and i["undone_at"] is not None for i in with_undone["items"])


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
