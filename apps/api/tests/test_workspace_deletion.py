"""Workspace disable, restore, permanent delete, access gating and gateway tests (WD-01..WD-05)."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from uuid import uuid4

import pytest
from gateway_helpers import call as gateway_call
from gateway_helpers import token as create_token
from sqlalchemy import func, select

from ontofoundry_api.api.auth import Principal, current_principal
from ontofoundry_api.db_models import (
    Base,
    ConnectionRecord,
    DocumentInstanceRecord,
    InstanceEvidenceRecord,
    InstanceHistoryRecord,
    InstanceLinkRecord,
    MetadataSnapshotRecord,
    MetadataSyncBatchRecord,
    MetadataSyncJobRecord,
    OntologyFeedbackRecord,
    OntologyGatewayCallRecord,
    OntologyGatewayCallWorkspaceRecord,
    PersonalAccessTokenRecord,
    UserRecord,
    WorkspaceRecord,
    utc_now,
)
from ontofoundry_api.services import (
    connections,
    exports,
    imports,
    instance_store,
    mcp_modeling,
    users,
)
from ontofoundry_api.services.access import (
    can_edit_workspace,
    can_manage_workspace,
    can_read_workspace,
)
from ontofoundry_api.services.errors import NotFoundError
from ontofoundry_api.services.workspaces import DEV_USER_ID


def _make_user(client, username: str, display_name: str, *, platform_admin: bool = False) -> Principal:
    uid = str(uuid4())
    with client.app.state.session_factory() as db:
        db.add(UserRecord(id=uid, username=username, display_name=display_name))
        db.commit()
    return Principal(uid, username, display_name, None, is_platform_admin=platform_admin)


def _as_user(client, principal: Principal | None) -> None:
    if principal is None:
        client.app.dependency_overrides.pop(current_principal, None)
    else:
        client.app.dependency_overrides[current_principal] = lambda: principal


def _populate_workspace(client, name: str, slug: str, member: Principal) -> dict:
    """Create a workspace with versions, sessions, materials, imports, connections and instances."""
    created = client.post(
        "/api/v1/workspaces",
        json={"name": name, "slug": slug, "description": "虚构测试空间"},
    )
    assert created.status_code == 201, created.text
    wid = created.json()["id"]
    root = f"/api/v1/workspaces/{wid}"

    assert client.post(root + "/members", json={"user_id": member.id, "role": "admin"}).status_code == 201

    material = client.post(root + "/materials?name=spec.md", content=b"# Fictional\nline 2\n")
    assert material.status_code == 201, material.text
    material_id = material.json()["id"]

    created_session = client.post(root + "/sessions", json={"title": "星帆会话"})
    assert created_session.status_code == 201, created_session.text
    session_data = created_session.json()
    obj_id = str(uuid4())
    link_id = str(uuid4())
    draft = session_data["draft"]
    draft["object_types"].append(
        {
            "id": obj_id,
            "name": "fictional_vessel",
            "display_name": "星帆舰船",
            "description": "虚构业务对象",
            "synonyms": [],
            "tags": [],
            "evidence": [],
            "extends": None,
            "derived_by": [],
            "title_property_id": None,
        }
    )
    saved_obj = client.post(
        f"{root}/sessions/{session_data['id']}/element-saves",
        json={
            "idempotency_key": str(uuid4()),
            "target_kind": "object_type",
            "target_id": obj_id,
            "expected_session_revision": session_data["revision"],
            "draft": draft,
        },
    )
    assert saved_obj.status_code == 200, saved_obj.text
    session_data = saved_obj.json()
    draft = session_data["draft"]
    draft["link_types"].append(
        {
            "id": link_id,
            "name": "fictional_escorts",
            "display_name": "护航",
            "description": "",
            "source_type_id": obj_id,
            "target_type_id": obj_id,
            "multiplicity": "many_to_many",
            "synonyms": [],
            "tags": [],
            "evidence": [],
            "verbalizes": [],
            "source_role_name": None,
            "target_role_name": None,
            "data_join": None,
        }
    )
    saved_link = client.post(
        f"{root}/sessions/{session_data['id']}/element-saves",
        json={
            "idempotency_key": str(uuid4()),
            "target_kind": "link_type",
            "target_id": link_id,
            "expected_session_revision": session_data["revision"],
            "draft": draft,
        },
    )
    assert saved_link.status_code == 200, saved_link.text
    session_data = saved_link.json()
    preview_res = client.post(
        f"{root}/sessions/{session_data['id']}/publish-preview",
        json={"expected_session_revision": session_data["revision"]},
    )
    assert preview_res.status_code == 200, preview_res.text
    preview = preview_res.json()
    pub_res = client.post(
        f"{root}/sessions/{session_data['id']}/publish",
        json={
            "expected_session_revision": preview["session_revision"],
            "expected_current_version_id": preview["current_version_id"],
            "expected_merged_snapshot_sha256": preview["merged_snapshot_sha256"],
            "expected_instance_change_sequence": preview["instance_change_sequence"],
            "message": "首次发布",
        },
    )
    assert pub_res.status_code == 200, pub_res.text
    version_id = pub_res.json()["version"]["version_id"]

    # Create an export and an import preview so import artifacts and records exist.
    export_res = client.get(f"{root}/exports/ontofoundry-core-1?version_id={version_id}")
    assert export_res.status_code == 200, export_res.text
    raw = client.get(export_res.json()["download_url"]).content
    imp = client.post(f"{root}/imports/ontofoundry-core-1?name=roundtrip.json", content=raw)
    assert imp.status_code == 201, imp.text

    # Add connection, metadata snapshot, sync job/batch, instances, feedback and gateway call link.
    conn_id = str(uuid4())
    job_id = str(uuid4())
    batch_id = str(uuid4())
    inst_a = str(uuid4())
    inst_b = str(uuid4())
    inst_link = str(uuid4())
    token_id = str(uuid4())
    call_id = str(uuid4())
    with client.app.state.session_factory() as db:
        db.add(
            ConnectionRecord(
                id=conn_id,
                workspace_id=wid,
                name="虚构只读库",
                kind="postgresql",
                config_json={"host": "db.example.invalid", "database": "fictional"},
                secret_encrypted="",
            )
        )
        db.flush()
        db.add(
            MetadataSnapshotRecord(
                connection_id=conn_id,
                schema_name="public",
                snapshot_json={"tables": []},
                changes_json=[],
            )
        )
        db.add(
            MetadataSyncJobRecord(
                id=job_id,
                workspace_id=wid,
                connection_id=conn_id,
                schema_name="public",
                scope="all",
                state="succeeded",
                created_by=DEV_USER_ID,
            )
        )
        db.flush()
        db.add(
            MetadataSyncBatchRecord(
                id=batch_id,
                job_id=job_id,
                ordinal=0,
                table_names_json=["fictional_table"],
                state="succeeded",
            )
        )
        db.add_all(
            [
                DocumentInstanceRecord(
                    id=inst_a,
                    workspace_id=wid,
                    state="active",
                    session_id=None,
                    revision=1,
                    created_by=DEV_USER_ID,
                    updated_by=DEV_USER_ID,
                    type_id=obj_id,
                    values={},
                ),
                DocumentInstanceRecord(
                    id=inst_b,
                    workspace_id=wid,
                    state="active",
                    session_id=None,
                    revision=1,
                    created_by=DEV_USER_ID,
                    updated_by=DEV_USER_ID,
                    type_id=obj_id,
                    values={},
                ),
            ]
        )
        db.flush()
        db.add(
            InstanceLinkRecord(
                id=inst_link,
                workspace_id=wid,
                state="active",
                session_id=None,
                revision=1,
                created_by=DEV_USER_ID,
                updated_by=DEV_USER_ID,
                link_type_id=link_id,
                source_instance_id=inst_a,
                target_instance_id=inst_b,
            )
        )
        db.add(
            InstanceEvidenceRecord(
                id=str(uuid4()),
                workspace_id=wid,
                owner_kind="instance",
                owner_id=inst_a,
                kind="manual",
                note="虚构依据",
                created_by=DEV_USER_ID,
            )
        )
        db.add(
            InstanceHistoryRecord(
                workspace_id=wid,
                owner_kind="instance",
                owner_id=inst_a,
                revision=1,
                operation="create",
                before=None,
                after={"values": {}},
                actor=DEV_USER_ID,
            )
        )
        db.add(
            PersonalAccessTokenRecord(
                id=token_id,
                user_id=member.id,
                name="虚构审计令牌",
                permissions=["ontology:read"],
                token_sha256=uuid4().hex + uuid4().hex,
            )
        )
        db.flush()
        db.add(
            OntologyFeedbackRecord(
                id=str(uuid4()),
                workspace_id=wid,
                user_id=member.id,
                token_id=token_id,
                kind="suggestion",
                user_text="虚构反馈",
                agent_text="虚构回复",
                element_ids=[],
                version_id=version_id,
            )
        )
        db.add(
            OntologyGatewayCallRecord(
                id=call_id,
                user_id=member.id,
                token_id=token_id,
                request_id="req-1",
                tool="get_ontology",
                arguments={"workspace_id": wid},
                outcome="ok",
            )
        )
        db.flush()
        db.add(
            OntologyGatewayCallWorkspaceRecord(
                call_id=call_id,
                workspace_id=wid,
                version_id=version_id,
                version_number=1,
                created_at=utc_now(),
            )
        )
        db.commit()

    return {
        "id": wid,
        "name": name,
        "slug": slug,
        "version_id": version_id,
        "session_id": session_data["id"],
        "material_id": material_id,
        "connection_id": conn_id,
    }


def _workspace_row_counts(db, workspace_id: str) -> dict[str, int]:
    tables = Base.metadata.sorted_tables
    owned = {table.name for table in tables if "workspace_id" in table.c}
    counts: dict[str, int] = {}
    for table in tables:
        if table.name == "workspaces":
            count = db.scalar(select(func.count()).select_from(table).where(table.c.id == workspace_id))
        elif "workspace_id" in table.c:
            count = db.scalar(
                select(func.count()).select_from(table).where(table.c.workspace_id == workspace_id)
            )
        else:
            links = [
                (fk.parent, fk.column.table)
                for fk in table.foreign_keys
                if fk.column.table.name in owned
            ]
            if not links:
                continue
            column, parent = links[0]
            count = db.scalar(
                select(func.count())
                .select_from(table)
                .where(column.in_(select(parent.c.id).where(parent.c.workspace_id == workspace_id)))
            )
        counts[table.name] = count or 0
    return counts


def test_u1_and_u2_disable_and_restore_preserve_data_and_gate_all_readers(client):
    member = _make_user(client, "fiction-ws-admin", "虚构空间管理员")
    ws = _populate_workspace(client, "星帆测试空间", "xingfan-test", member)
    wid = ws["id"]

    # U1: platform admin disables workspace (idempotent).
    disabled = client.post(f"/api/v1/workspaces/{wid}/disable")
    assert disabled.status_code == 200, disabled.text
    first_disabled_at = disabled.json()["disabled_at"]
    assert first_disabled_at is not None

    disabled_again = client.post(f"/api/v1/workspaces/{wid}/disable")
    assert disabled_again.status_code == 200
    assert disabled_again.json()["disabled_at"] == first_disabled_at

    # Hidden from default list, visible in ?status=disabled.
    assert all(item["id"] != wid for item in client.get("/api/v1/workspaces").json()["items"])
    disabled_items = client.get("/api/v1/workspaces?status=disabled").json()["items"]
    assert [item["id"] for item in disabled_items] == [wid]
    assert disabled_items[0]["disabled_at"] == first_disabled_at

    # Hidden from /api/v1/me/workspaces and /api/v1/admin/workspaces.
    assert all(item["id"] != wid for item in client.get("/api/v1/admin/workspaces").json()["items"])
    _as_user(client, member)
    assert all(item["id"] != wid for item in client.get("/api/v1/me/workspaces").json()["items"])
    _as_user(client, None)

    # Disabled workspace behaves as non-existent even for platform admin (WD-02).
    assert client.get(f"/api/v1/workspaces/{wid}").status_code == 404
    assert client.patch(f"/api/v1/workspaces/{wid}", json={"name": "新名字"}).status_code == 403
    assert client.put(
        f"/api/v1/admin/users/{member.id}/workspaces/{wid}", json={"role": "viewer"}
    ).status_code == 404

    with client.app.state.session_factory() as db:
        # Data remains in DB while disabled.
        counts = _workspace_row_counts(db, wid)
        assert counts["workspaces"] == 1
        assert counts["ontology_versions"] == 1
        assert counts["modeling_sessions"] == 1
        assert counts["materials"] == 2
        assert counts["data_connections"] == 1

        dev_principal = Principal(DEV_USER_ID, "dev", "admin", None, is_platform_admin=True)
        assert not can_read_workspace(db, wid, dev_principal)
        assert not can_edit_workspace(db, wid, dev_principal)
        assert not can_manage_workspace(db, wid, dev_principal)
        assert not can_read_workspace(db, wid, member)

        # Direct service readers also reject disabled workspaces.
        with pytest.raises(NotFoundError):
            mcp_modeling.resolve_modeling_session(
                db, ws["session_id"], lambda u, _: Principal(u.id, u.username, u.display_name, None)
            )
        with pytest.raises(NotFoundError):
            exports.export_snapshot(db, client.app.state.settings, wid, "ontofoundry-core-1", ws["version_id"])
        with pytest.raises(NotFoundError):
            imports.preview_import(db, client.app.state.settings, wid, DEV_USER_ID, "ontofoundry-core-1", "a.json", b"{}")
        with pytest.raises(NotFoundError):
            connections.connection_references(db, wid, ws["connection_id"])
        with pytest.raises(NotFoundError):
            instance_store.lock_workspace(db, wid)
        with pytest.raises(NotFoundError):
            instance_store.published_model(db, wid)
        with pytest.raises(NotFoundError):
            users.membership(db, wid, member.id, "viewer")

    # U2: platform admin restores workspace (idempotent).
    restored = client.post(f"/api/v1/workspaces/{wid}/restore")
    assert restored.status_code == 200, restored.text
    assert restored.json()["disabled_at"] is None
    assert client.post(f"/api/v1/workspaces/{wid}/restore").status_code == 200

    assert any(item["id"] == wid for item in client.get("/api/v1/workspaces").json()["items"])
    assert client.get("/api/v1/workspaces?status=disabled").json()["items"] == []

    # Member can re-enter and versions, sessions, materials and connections are intact.
    _as_user(client, member)
    assert client.get(f"/api/v1/workspaces/{wid}").status_code == 200
    assert client.get(f"/api/v1/workspaces/{wid}/version").json()["version_id"] == ws["version_id"]
    assert any(s["id"] == ws["session_id"] for s in client.get(f"/api/v1/workspaces/{wid}/sessions").json()["items"])
    assert any(m["id"] == ws["material_id"] for m in client.get(f"/api/v1/workspaces/{wid}/materials").json()["items"])
    assert any(c["id"] == ws["connection_id"] for c in client.get(f"/api/v1/workspaces/{wid}/connections").json()["items"])
    _as_user(client, None)


def test_u3_delete_requires_disabled_purges_all_rows_and_files_and_keeps_other_spaces(client):
    member = _make_user(client, "fiction-delete-member", "虚构成员")
    target = _populate_workspace(client, "星帆测试空间", "xingfan-test", member)
    bystander = _populate_workspace(client, "云杉留存空间", "yunshan-keep", member)
    tid, bid = target["id"], bystander["id"]

    data_dir = client.app.state.settings.data_dir.resolve()
    assert (data_dir / tid).is_dir()
    assert (data_dir / bid).is_dir()

    with client.app.state.session_factory() as db:
        bystander_before = _workspace_row_counts(db, bid)

    # Deleting an active workspace is rejected with 409 WORKSPACE_NOT_DISABLED.
    active_delete = client.delete(f"/api/v1/workspaces/{tid}")
    assert active_delete.status_code == 409, active_delete.text
    assert active_delete.json()["error"]["code"] == "WORKSPACE_NOT_DISABLED"
    assert (data_dir / tid).is_dir()

    # Deleting a non-existent workspace returns 404.
    assert client.delete(f"/api/v1/workspaces/{uuid4()}").status_code == 404

    # Disable then permanently delete.
    assert client.post(f"/api/v1/workspaces/{tid}/disable").status_code == 200
    deleted = client.delete(f"/api/v1/workspaces/{tid}")
    assert deleted.status_code == 204, deleted.text

    # Every row for target workspace is gone; bystander rows are untouched.
    with client.app.state.session_factory() as db:
        target_after = _workspace_row_counts(db, tid)
        bystander_after = _workspace_row_counts(db, bid)
        assert all(count == 0 for count in target_after.values()), target_after
        assert bystander_after == bystander_before

    # Target disk directory is removed; bystander files remain intact.
    assert not (data_dir / tid).exists()
    assert (data_dir / bid).is_dir()

    # The freed name and slug can be created again.
    recreated = client.post(
        "/api/v1/workspaces",
        json={"name": "星帆测试空间", "slug": "xingfan-test", "description": "重建空间"},
    )
    assert recreated.status_code == 201, recreated.text
    assert recreated.json()["id"] != tid


def test_u4_gateway_and_workspace_mcp_hide_and_reject_disabled_workspace(client):
    member = _make_user(client, "fiction-gateway-member", "虚构问数成员")
    ws = _populate_workspace(client, "星帆问数空间", "xingfan-query", member)
    wid = ws["id"]

    _as_user(client, member)
    credential = create_token(client)["token"]
    _as_user(client, None)

    # Before disable: gateway list_spaces, get_ontology, and workspace MCP succeed.
    before_spaces = gateway_call(client, credential, "list_spaces")["structuredContent"]["spaces"]
    assert any(s["workspace_id"] == wid for s in before_spaces)
    assert not gateway_call(client, credential, "get_ontology", {"workspace_id": wid})["isError"]

    mcp_headers = {
        "Authorization": f"Bearer {client.app.state.settings.mcp_token}",
        "Accept": "application/json, text/event-stream",
        "MCP-Protocol-Version": "2025-11-25",
    }
    mcp_payload = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
    assert client.post(f"/api/v1/workspaces/{wid}/mcp", headers=mcp_headers, json=mcp_payload).status_code == 200
    assert any(item["id"] == wid for item in client.get("/api/v1/mcp/workspaces").json()["items"])

    # Disable workspace as platform admin.
    assert client.post(f"/api/v1/workspaces/{wid}/disable").status_code == 200

    # After disable: gateway list_spaces hides it, get_ontology fails with workspace_unavailable.
    after_spaces = gateway_call(client, credential, "list_spaces")["structuredContent"]["spaces"]
    assert all(s["workspace_id"] != wid for s in after_spaces)
    denied = gateway_call(client, credential, "get_ontology", {"workspace_id": wid})
    assert denied["isError"]
    assert denied["structuredContent"]["code"] == "workspace_unavailable"

    # Workspace MCP endpoint returns 404 WORKSPACE_NOT_FOUND and directory omits it.
    mcp_after = client.post(f"/api/v1/workspaces/{wid}/mcp", headers=mcp_headers, json=mcp_payload)
    assert mcp_after.status_code == 404
    assert mcp_after.json()["error"]["code"] == "WORKSPACE_NOT_FOUND"
    assert all(item["id"] != wid for item in client.get("/api/v1/mcp/workspaces").json()["items"])


def test_workspace_admin_and_non_admin_receive_403_on_lifecycle_endpoints(client):
    ws_admin = _make_user(client, "fiction-space-admin", "虚构空间管理员", platform_admin=False)
    ws = _populate_workspace(client, "星帆权限空间", "xingfan-perm", ws_admin)
    wid = ws["id"]

    _as_user(client, ws_admin)
    for method, path in [
        ("GET", "/api/v1/workspaces?status=disabled"),
        ("POST", f"/api/v1/workspaces/{wid}/disable"),
        ("POST", f"/api/v1/workspaces/{wid}/restore"),
        ("DELETE", f"/api/v1/workspaces/{wid}"),
    ]:
        res = client.request(method, path)
        assert res.status_code == 403, (method, path, res.text)
        assert res.json()["error"]["code"] == "PLATFORM_ADMIN_REQUIRED"
    _as_user(client, None)


def test_demo_purge_script_delegates_to_service(client):
    script_path = (
        Path(__file__).resolve().parents[3]
        / "docs/demo/coffee-channel-sales/scripts/purge_workspace.py"
    )
    spec = importlib.util.spec_from_file_location("purge_workspace_script", script_path)
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(module)

    member = _make_user(client, "fiction-script-user", "虚构演示用户")
    ws = _populate_workspace(client, "星帆演示清理空间", "xingfan-script-purge", member)
    data_dir = client.app.state.settings.data_dir.resolve()
    assert (data_dir / ws["id"]).is_dir()

    module.purge(client.app.state.settings.database_url, ws["slug"], data_dir=data_dir)
    with client.app.state.session_factory() as db:
        assert db.get(WorkspaceRecord, ws["id"]) is None
    assert not (data_dir / ws["id"]).exists()


def test_workspace_disabled_at_migration_upgrade_and_downgrade(monkeypatch):
    import sqlalchemy as sa
    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    migration_path = (
        Path(__file__).parents[1]
        / "src/ontofoundry_api/alembic/versions/20261225_000001_workspace_disabled_at.py"
    )
    spec = importlib.util.spec_from_file_location("workspace_disabled_at_migration", migration_path)
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(module)

    with sa.create_engine("sqlite://").begin() as conn:
        conn.execute(sa.text("CREATE TABLE workspaces (id VARCHAR(36) PRIMARY KEY, name VARCHAR(120))"))
        conn.execute(sa.text("INSERT INTO workspaces (id, name) VALUES ('ws-1', '星帆测试空间')"))
        monkeypatch.setattr(module, "op", Operations(MigrationContext.configure(conn)))
        module.upgrade()
        assert "disabled_at" in {c["name"] for c in sa.inspect(conn).get_columns("workspaces")}
        assert conn.scalar(sa.text("SELECT disabled_at FROM workspaces WHERE id = 'ws-1'")) is None
        module.downgrade()
        assert "disabled_at" not in {c["name"] for c in sa.inspect(conn).get_columns("workspaces")}
