"""Tests for POST /api/v1/mcp/modeling, auth isolation, RPC transport, 6 read tools, and 2 write tools."""

from __future__ import annotations

import json
from collections.abc import Iterator
from copy import deepcopy
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from jsonschema import Draft202012Validator
from test_core1_import_flow import confirm as confirm_import
from test_core1_import_flow import preview as preview_import
from test_core1_ossie_import import (
    dataset,
    document,
    entity,
    field,
    mapped_concept,
    ontology_map,
    property_mapping,
    rel,
)
from test_element_save import submit as submit_element_save
from test_instance_store import accept_all, baseline, instance_update
from test_modeling import ONTOLOGY, ROOT, create_session, mcp_request, publish, save

from ontofoundry_api.api.mcp_rpc import (
    META,
    MODELING_MAX_REQUEST_BYTES,
    PROTOCOL_VERSION,
    ToolSpec,
    execute_tool,
    handle_rpc,
)
from ontofoundry_api.config import Settings
from ontofoundry_api.db_models import (
    ConnectionRecord,
    MetadataSnapshotRecord,
    ModelingSessionRecord,
    UserRecord,
    WorkspaceMemberRecord,
)
from ontofoundry_api.main import create_app
from ontofoundry_api.services.demo import DEMO_WORKSPACE_ID
from ontofoundry_api.services.errors import ForbiddenError, ServiceError
from ontofoundry_api.services.mcp_modeling import MODELING_PAGE_BYTES

WID = str(DEMO_WORKSPACE_ID)

ASK_TOKEN = "fiction-ask-mcp-token-0123456789"
MODEL_TOKEN = "fiction-modeling-mcp-token-9876543210"
ENDPOINT = "/api/v1/mcp/modeling"


def _settings(tmp_path, **extra) -> Settings:
    values = {
        "environment": "test",
        "database_url": f"sqlite+pysqlite:///{tmp_path / 'modeling_mcp.db'}",
        "data_dir": tmp_path / "files",
        "auto_create_schema": True,
        "seed_demo": True,
        "auth_mode": "dev",
        "session_secret": "test-session-secret-with-more-than-32-chars",
        "mcp_token": ASK_TOKEN,
        "modeling_mcp_token": MODEL_TOKEN,
        **extra,
    }
    return Settings(**values)


@pytest.fixture
def mcp_client(tmp_path) -> Iterator[TestClient]:
    with TestClient(create_app(_settings(tmp_path))) as client:
        yield client


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _rpc(
    client: TestClient,
    method: str,
    params: dict | None = None,
    *,
    token: str | None = MODEL_TOKEN,
    legacy: bool = False,
):
    body_params = dict(params or {})
    headers = {"Accept": "application/json, text/event-stream"}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    if legacy:
        headers["MCP-Protocol-Version"] = "2025-11-25"
    else:
        headers["MCP-Protocol-Version"] = PROTOCOL_VERSION
        headers["Mcp-Method"] = method
        if method == "tools/call" and isinstance(body_params.get("name"), str):
            headers["Mcp-Name"] = body_params["name"]
        body_params["_meta"] = {
            META + "protocolVersion": PROTOCOL_VERSION,
            META + "clientCapabilities": {},
        }
    return client.post(
        ENDPOINT,
        json={"jsonrpc": "2.0", "id": 1, "method": method, "params": body_params},
        headers=headers,
    )


def _call(client: TestClient, name: str, arguments: dict, *, token: str = MODEL_TOKEN) -> dict:
    resp = _rpc(client, "tools/call", {"name": name, "arguments": arguments}, token=token)
    assert resp.status_code == 200, resp.text
    result = resp.json()["result"]
    assert json.loads(result["content"][0]["text"]) == result["structuredContent"]
    return result


def _seed_tables(client: TestClient, conn_name: str, kind: str, schema: str, tables: list[dict], *, schemas=None) -> str:
    conn_id = str(uuid4())
    with client.app.state.session_factory() as db:
        config = {"host": "fiction.invalid", "database": "fiction_db"}
        if schemas is not None:
            config["schemas"] = schemas
        db.add(
            ConnectionRecord(
                id=conn_id,
                workspace_id=WID,
                name=conn_name,
                kind=kind,
                config_json=config,
                secret_encrypted="",
            )
        )
        db.flush()
        db.add(
            MetadataSnapshotRecord(
                connection_id=conn_id,
                schema_name=schema,
                snapshot_json={"tables": tables},
                changes_json=[],
            )
        )
        db.commit()
    return conn_id


# --- Auth, config, protocol & transport -------------------------------------


def test_config_validates_modeling_token(tmp_path):
    with pytest.raises(ValueError, match="at least 24"):
        _settings(tmp_path, modeling_mcp_token="too-short")
    with pytest.raises(ValueError, match="must differ"):
        _settings(tmp_path, mcp_token=ASK_TOKEN, modeling_mcp_token=ASK_TOKEN)


def test_unconfigured_modeling_token_returns_503(tmp_path):
    with TestClient(create_app(_settings(tmp_path, modeling_mcp_token=""))) as client:
        resp = _rpc(client, "tools/list", token=MODEL_TOKEN)
        assert resp.status_code == 503


def test_auth_isolation_between_modeling_and_ask_mcp(mcp_client):
    assert mcp_client.get(ENDPOINT).status_code == 405
    # Missing, wrong, or ask-data token are rejected by modeling endpoint.
    assert _rpc(mcp_client, "tools/list", token=None).status_code == 401
    assert _rpc(mcp_client, "tools/list", token="wrong-token").status_code == 401
    assert _rpc(mcp_client, "tools/list", token=ASK_TOKEN).status_code == 401
    assert _rpc(mcp_client, "tools/list", token=MODEL_TOKEN).status_code == 200

    # Ask-data /mcp rejects the modeling token while continuing to accept mcp_token.
    assert mcp_request(mcp_client, "tools/list", headers=_bearer(MODEL_TOKEN)).status_code == 401
    assert mcp_request(mcp_client, "tools/list", headers=_bearer(ASK_TOKEN)).status_code == 200

    # Personal-token gateway /api/v1/mcp also rejects the modeling token.
    gateway_resp = mcp_client.post(
        "/api/v1/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
        headers={
            "Authorization": f"Bearer {MODEL_TOKEN}",
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": "2025-11-25",
        },
    )
    assert gateway_resp.status_code == 401


def test_tools_list_annotations_and_2mb_request_limit(mcp_client):
    listed = _rpc(mcp_client, "tools/list").json()["result"]["tools"]
    read_tools = {
        "list_changes",
        "list_tables",
        "describe_tables",
        "read_material",
        "search_elements",
        "get_element",
    }
    write_tools = {"apply_changes", "add_objects_from_tables"}
    assert {t["name"] for t in listed} == read_tools | write_tools
    for tool in listed:
        assert "session_id" in tool["inputSchema"]["properties"]
        assert "session_id" in tool["inputSchema"]["required"]
        expected_read_only = tool["name"] in read_tools
        assert tool["annotations"] == {
            "readOnlyHint": expected_read_only,
            "destructiveHint": False,
        }

    # Modeling endpoint accepts > 256 KB bodies (up to 2 MB) and rejects > 2 MB with 413.
    big_valid = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "ping",
            "params": {"padding": "a" * 300_000},
        }
    ).encode("utf-8")
    ok_resp = mcp_client.post(
        ENDPOINT,
        content=big_valid,
        headers={
            **_bearer(MODEL_TOKEN),
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": "2025-11-25",
            "Content-Type": "application/json",
        },
    )
    assert ok_resp.status_code == 200, ok_resp.text

    too_big = mcp_client.post(
        ENDPOINT,
        content=b"x" * (MODELING_MAX_REQUEST_BYTES + 1),
        headers={
            **_bearer(MODEL_TOKEN),
            "Accept": "application/json, text/event-stream",
        },
    )
    assert too_big.status_code == 413

    # Ask-data /mcp keeps its 256 KB request limit unchanged.
    ask_too_big = mcp_client.post(
        ONTOLOGY + "/mcp",
        content=b"x" * 262_145,
        headers={
            **_bearer(ASK_TOKEN),
            "Accept": "application/json, text/event-stream",
        },
    )
    assert ask_too_big.status_code == 413


def test_mcp_rpc_declared_write_annotations_and_error_classification():
    import asyncio

    from pydantic import BaseModel

    class _DummyIn(BaseModel):
        value: int

    class _FakeRequest:
        headers = {
            "accept": "application/json, text/event-stream",
            "mcp-protocol-version": "2025-11-25",
        }

        def __init__(self, payload: dict):
            self._raw = json.dumps(payload).encode("utf-8")

        async def stream(self):
            yield self._raw

    tools = {
        "read_op": ToolSpec("读", "只读工具", read_only=True, destructive=False),
        "write_op": ToolSpec("写", "写入工具", read_only=False, destructive=False),
    }
    resp = asyncio.run(
        handle_rpc(
            _FakeRequest({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}),
            tools=tools,
            inputs={"read_op": _DummyIn, "write_op": _DummyIn},
            instructions="",
            call_tool=lambda *_: {},
        )
    )
    by_name = {t["name"]: t["annotations"] for t in resp["result"]["tools"]}
    assert by_name["read_op"] == {"readOnlyHint": True, "destructiveHint": False}
    assert by_name["write_op"] == {"readOnlyHint": False, "destructiveHint": False}

    # Business validation errors return isError: False; auth/5xx return isError: True.
    val_res = execute_tool(
        lambda: _DummyIn.model_validate({"value": "not-an-int"}),
        business_errors_as_result=True,
    )
    assert val_res["isError"] is False
    assert val_res["structuredContent"]["ok"] is False
    assert val_res["structuredContent"]["errors"][0]["path"] == "/value"

    forbidden_res = execute_tool(
        lambda: (_ for _ in ()).throw(ForbiddenError("禁止")),
        business_errors_as_result=True,
    )
    assert forbidden_res["isError"] is True

    server_err_res = execute_tool(
        lambda: (_ for _ in ()).throw(ServiceError("内部错误", code="INTERNAL", status_code=500)),
        business_errors_as_result=True,
    )
    assert server_err_res["isError"] is True


def test_session_permission_abandoned_and_business_errors(mcp_client):
    # Missing session_id -> business error with isError: False and field error.
    missing_arg = _call(mcp_client, "list_tables", {})
    assert missing_arg["isError"] is False
    assert missing_arg["structuredContent"]["ok"] is False
    assert missing_arg["structuredContent"]["code"] == "invalid_arguments"
    assert missing_arg["structuredContent"]["errors"][0]["path"] == "/session_id"

    # Unknown session_id -> business error with isError: False.
    unknown = _call(mcp_client, "list_tables", {"session_id": str(uuid4())})
    assert unknown["isError"] is False
    assert unknown["structuredContent"]["code"] == "session_not_found"

    # Abandoned session -> business error with isError: False.
    session = create_session(mcp_client)
    abandoned = mcp_client.post(ROOT + f"/sessions/{session['id']}/abandon")
    assert abandoned.status_code == 200, abandoned.text
    after_abandon = _call(mcp_client, "list_tables", {"session_id": session["id"]})
    assert after_abandon["isError"] is False
    assert after_abandon["structuredContent"]["code"] == "session_abandoned"

    # Session created by a viewer (no edit permission) -> auth error with isError: True.
    viewer_session = create_session(mcp_client)
    viewer_id = str(uuid4())
    with mcp_client.app.state.session_factory() as db:
        db.add(
            UserRecord(
                id=viewer_id,
                username="fiction_viewer",
                display_name="虚构只读用户",
                email="viewer@fiction.invalid",
            )
        )
        db.flush()
        db.add(
            WorkspaceMemberRecord(
                workspace_id=WID,
                user_id=viewer_id,
                role="viewer",
            )
        )
        rec = db.get(ModelingSessionRecord, viewer_session["id"])
        rec.created_by = viewer_id
        db.commit()
    denied = _call(mcp_client, "list_tables", {"session_id": viewer_session["id"]})
    assert denied["isError"] is True
    assert denied["structuredContent"]["code"] == "workspace_edit_required"


# --- Tool 1: list_changes ---------------------------------------------------


def test_list_changes_filters_publish_boundary_and_pagination(mcp_client):
    session = create_session(mcp_client)
    obj0 = session["draft"]["object_types"][0]
    obj1 = session["draft"]["object_types"][1]

    # Edit obj0 and publish: pre-publish changes should NOT appear as unpublished.
    d_pub = deepcopy(session["draft"])
    d_pub["object_types"][0]["description"] = "发布前修改"
    s_pub = submit_element_save(mcp_client, d_pub, target_id=obj0["id"], session=session).json()
    pub_resp = publish(mcp_client, s_pub)
    assert pub_resp.status_code == 200, pub_resp.text
    s_cur = pub_resp.json()["session"]

    empty = _call(mcp_client, "list_changes", {"session_id": s_cur["id"]})
    assert empty["isError"] is False
    assert empty["structuredContent"]["total"] == 0
    assert empty["structuredContent"]["items"] == []

    # Make one human edit (obj0) and one agent edit via apply_changes (obj1) after publish.
    d1 = deepcopy(s_cur["draft"])
    d1["object_types"][0]["description"] = "发布后人工修改一"
    s_cur = submit_element_save(mcp_client, d1, target_id=obj0["id"], session=s_cur).json()

    agent_patch = _call(
        mcp_client,
        "apply_changes",
        {
            "session_id": s_cur["id"],
            "ops": [
                {
                    "operation": "patch",
                    "target_kind": "object_type",
                    "target_id": obj1["id"],
                    "fields": {"description": "发布后智能体修改二"},
                }
            ],
        },
    )
    assert agent_patch["isError"] is False
    assert agent_patch["structuredContent"]["ok"] is True

    all_changes = _call(mcp_client, "list_changes", {"session_id": s_cur["id"]})["structuredContent"]
    assert all_changes["total"] == 2
    # draft_writes.list_unpublished_changes returns baseline diffs sorted ascending by target_id.
    assert [item["target_id"] for item in all_changes["items"]] == sorted([obj0["id"], obj1["id"]])
    by_tid = {item["target_id"]: item for item in all_changes["items"]}
    human_item = by_tid[obj0["id"]]
    agent_item = by_tid[obj1["id"]]
    assert human_item["actor_kind"] == "human"
    assert agent_item["actor_kind"] == "agent"
    assert human_item["action"] == "updated"
    assert human_item["before"]["description"] != human_item["after"]["description"]
    assert any(fc["path"] == "description" for fc in human_item["field_changes"])
    assert human_item["undo_event_id"] is not None
    assert isinstance(human_item["undoable_event_ids"], list)
    assert isinstance(human_item["dependent_event_ids"], list)
    assert "display_name" in human_item

    # Filter by element_id, actor_kind="human", and actor_kind="agent".
    by_el = _call(
        mcp_client,
        "list_changes",
        {"session_id": s_cur["id"], "element_id": obj0["id"], "actor_kind": "human"},
    )["structuredContent"]
    assert by_el["total"] == 1
    assert by_el["items"][0]["target_id"] == obj0["id"]

    by_agent = _call(
        mcp_client,
        "list_changes",
        {"session_id": s_cur["id"], "actor_kind": "agent"},
    )["structuredContent"]
    assert by_agent["total"] == 1
    assert by_agent["items"][0]["target_id"] == obj1["id"]

    # Pagination with limit=1.
    p1 = _call(mcp_client, "list_changes", {"session_id": s_cur["id"], "limit": 1})["structuredContent"]
    assert len(p1["items"]) == 1 and p1["next_cursor"]
    p2 = _call(
        mcp_client,
        "list_changes",
        {"session_id": s_cur["id"], "limit": 1, "cursor": p1["next_cursor"]},
    )["structuredContent"]
    assert len(p2["items"]) == 1 and p2["next_cursor"] is None
    assert p1["items"][0]["target_id"] != p2["items"][0]["target_id"]

    # Undoing the human edit removes it from baseline diffs (proves list_unpublished_changes).
    undo_resp = mcp_client.post(
        ROOT + f"/sessions/{s_cur['id']}/unpublished-changes/{human_item['undo_event_id']}/undo"
    )
    assert undo_resp.status_code == 200, undo_resp.text
    after_undo = _call(mcp_client, "list_changes", {"session_id": s_cur["id"]})["structuredContent"]
    assert after_undo["total"] == 1
    assert [i["target_id"] for i in after_undo["items"]] == [obj1["id"]]

    # Invalid cursor returns business error at /cursor.
    bad_cur = _call(
        mcp_client,
        "list_changes",
        {"session_id": s_cur["id"], "cursor": "tampered-cursor"},
    )
    assert bad_cur["isError"] is False
    assert bad_cur["structuredContent"]["code"] == "cursor_invalid"
    assert bad_cur["structuredContent"]["errors"][0]["path"] == "/cursor"


@pytest.mark.parametrize("resolution", ["patch", "mapping_table", "delete"])
def test_list_changes_review_tracks_import_gaps_and_snapshot_candidates(mcp_client, resolution):
    orders = dataset(
        "fiction_orders",
        source="fiction_review.fiction_orders",
        fields=[field("code"), field("shop_ref", "shop_code")],
    )
    shops = dataset("fiction_shops", source="fiction_review.fiction_shops", primary_key=[])
    mapping = ontology_map([orders, shops], concepts=[
        mapped_concept("fiction_shop", "fiction_shops.code"),
        mapped_concept("fiction_order", "fiction_orders.code", [
            property_mapping("shop_code", "fiction_orders.shop_ref"),
            {
                "relationship": "shop",
                "object_mapping": {"concept": "fiction_shop", "expression": "fiction_orders.shop_ref"},
            },
        ]),
    ])
    mapping["semantic_model"]["relationships"] = [{
        "name": "fiction_order_shop",
        "from": "fiction_orders",
        "to": "fiction_shops",
        "from_columns": ["shop_ref"],
        "to_columns": ["code"],
    }]
    source = document(
        entity("fiction_shop", identify_by=["code"], relationships=[rel("code", "String")]),
        entity("fiction_order", identify_by=["code"], relationships=[
            rel("code", "String"),
            rel("shop_code", "String"),
            rel("shop", "fiction_shop", source="fiction_order", multiplicity="ManyToOne"),
        ]),
        ontology_mappings=[mapping],
    )
    registered_columns = [
        {"name": "code", "type": "VARCHAR(32)"},
        {"name": "shop_code", "type": "VARCHAR(32)"},
        {"name": "as_of", "type": "DATEV2", "comment": "当日全量状态"},
        {"name": "received_at", "type": "DATETIMEV2(3)", "comment": "登记时间"},
        {"name": "date_label", "type": "VARCHAR(32)", "comment": "日期字符串"},
    ]
    conn_id = _seed_tables(mcp_client, "虚构审阅源", "mysql", "fiction_review", [
        {"name": "fiction_orders", "columns": registered_columns, "primary_key": ["code"]},
        {"name": "fiction_shops", "columns": [{"name": "code", "type": "VARCHAR(32)"}]},
    ])
    preview = preview_import(mcp_client, WID, json.dumps(source).encode(), "ossie", prepare=False)
    confirmed = confirm_import(mcp_client, WID, preview)
    assert confirmed.status_code == 200, confirmed.text
    sid = confirmed.json()["session_id"]
    session_url = ROOT + f"/sessions/{sid}"
    session = mcp_client.get(session_url).json()
    df = session["draft"]
    source_ds = next(d for d in df["datasets"] if d["table_name"] == "fiction_orders")
    target_ds = next(d for d in df["datasets"] if d["table_name"] == "fiction_shops")
    order = next(o for o in df["object_types"] if o["name"] == "fiction_order")
    shop = next(o for o in df["object_types"] if o["name"] == "fiction_shop")
    link = next(link for link in df["link_types"] if link["name"] == "shop")
    assert source_ds["connection_id"] is None and source_ds["snapshot_date_column"] is None
    assert link["data_join"] is None

    query = {"session_id": sid, "view": "review"}
    review_list = []
    for page_no in range(1, 7):
        page = _call(mcp_client, "list_changes", {**query, "limit": 1, "page": page_no})[
            "structuredContent"
        ]
        assert page["total"] == 6
        assert page["page"] == page_no and page["total_pages"] == 6
        assert page["remaining"] == 6 - page_no
        [item] = page["review_items"]
        review_list.append(item)
    review = {
        item["kind"]: item
        for item in review_list
        if item["kind"] != "dataset_connection_candidate"
    }
    conn_cands = {
        item["target_id"]: item
        for item in review_list
        if item["kind"] == "dataset_connection_candidate"
    }
    assert set(conn_cands) == {source_ds["id"], target_ds["id"]}
    target_conn_cand = next(
        c for c in conn_cands[target_ds["id"]]["candidates"] if c["connection_id"] == conn_id
    )
    assert target_conn_cand["table_synced"] is True
    assert target_conn_cand["apply_op"] == {
        "operation": "patch",
        "target_kind": "dataset",
        "target_id": target_ds["id"],
        "fields": {"connection_id": conn_id},
    }
    join_cand = review["link_join_candidate"]
    assert join_cand["target_kind"] == "link_type" and join_cand["target_id"] == link["id"]
    assert join_cand["candidates"], join_cand
    first_cand = join_cand["candidates"][0]
    assert first_cand["dataset_id"] == source_ds["id"]
    assert first_cand["source_columns"] == ["code"]
    assert first_cand["target_columns"] == ["shop_code"]
    assert first_cand["basis"]["kind"] == "import_declaration"
    assert first_cand["basis"]["summary"]
    physical = review["physical_relationship"]
    assert physical["target_kind"] == "dataset" and physical["target_id"] == source_ds["id"]
    assert physical["basis"]["datasets"]["from"] == {
        "id": source_ds["id"],
        "schema_name": "fiction_review",
        "table_name": "fiction_orders",
        "physical_columns": ["shop_code"],
    }
    assert physical["basis"]["datasets"]["to"] == {
        "id": target_ds["id"],
        "schema_name": "fiction_review",
        "table_name": "fiction_shops",
        "physical_columns": ["code"],
    }
    assert physical["basis"]["link_type_ids"] == [link["id"]]
    assert physical["basis"]["source_locator"]["line_start"] > 0
    binding = review["relationship_binding"]
    assert binding["target_kind"] == "link_type" and binding["target_id"] == link["id"]
    assert binding["basis"]["link_type_id"] == link["id"]
    assert binding["basis"]["datasets"]["from"] == {
        "id": source_ds["id"],
        "schema_name": "fiction_review",
        "table_name": "fiction_orders",
        "source_columns": ["code"],
        "physical_columns": ["shop_code"],
    }
    assert binding["basis"]["datasets"]["to"] == {
        "id": target_ds["id"],
        "schema_name": "fiction_review",
        "table_name": "fiction_shops",
        "physical_columns": ["code"],
    }
    assert binding["basis"]["material_id"] == preview["material_id"]
    candidate = review["snapshot_date_candidate"]
    assert candidate["target_kind"] == "dataset" and candidate["target_id"] == source_ds["id"]
    assert candidate["basis"]["connection_id"] == conn_id
    assert [{k: v for k, v in col.items() if k != "apply_op"} for col in candidate["basis"]["columns"]] == [
        {"name": "as_of", "physical_type": "DATEV2", "comment": "当日全量状态", "basis": "日期类型"},
        {"name": "received_at", "physical_type": "DATETIMEV2(3)", "comment": "登记时间", "basis": "日期类型"},
        {"name": "date_label", "physical_type": "VARCHAR(32)", "comment": "日期字符串", "basis": "注释指明日期"},
    ]
    assert candidate["basis"]["columns"][0]["apply_op"] == {
        "operation": "patch",
        "target_kind": "dataset",
        "target_id": source_ds["id"],
        "fields": {"connection_id": conn_id, "snapshot_date_column": "as_of"},
    }
    scoped = _call(mcp_client, "list_changes", {**query, "element_id": target_ds["id"]})
    assert scoped["structuredContent"]["review_items"] == [
        physical,
        binding,
        conn_cands[target_ds["id"]],
    ]
    scoped_link = _call(mcp_client, "list_changes", {**query, "element_id": link["id"]})
    assert scoped_link["structuredContent"]["review_items"] == [join_cand, physical, binding]
    other_session = create_session(mcp_client)
    unrelated = _call(mcp_client, "list_changes", {**query, "session_id": other_session["id"]})
    assert unrelated["structuredContent"]["review_items"] == []
    assert mcp_client.get(session_url).json()["revision"] == session["revision"]
    publish_issues = mcp_client.get(session_url + "/publish-issues").json()
    assert "review_items" not in publish_issues
    assert all(issue["code"] not in review for issue in publish_issues["issues"])

    if resolution == "patch":
        source_prop = next(p for p in df["properties"] if p["owner_type_id"] == order["id"] and p["name"] == "shop_code")
        target_prop = next(p for p in df["properties"] if p["owner_type_id"] == shop["id"] and p["name"] == "code")
        ops = [
            {
                "operation": "patch", "target_kind": "link_type", "target_id": link["id"],
                "fields": {"data_join": {
                    "kind": "direct",
                    "source_property_ids": [source_prop["id"]],
                    "target_property_ids": [target_prop["id"]],
                }},
            },
            {
                "operation": "patch", "target_kind": "dataset", "target_id": source_ds["id"],
                "fields": {"connection_id": conn_id, "snapshot_date_column": "as_of"},
            },
            target_conn_cand["apply_op"],
        ]
    elif resolution == "mapping_table":
        target_prop = next(p for p in df["properties"] if p["owner_type_id"] == shop["id"] and p["name"] == "code")
        ops = [
            {
                "operation": "patch", "target_kind": "link_type", "target_id": link["id"],
                "fields": {"data_join": {
                    "kind": "mapping_table",
                    "dataset_id": source_ds["id"],
                    "source_columns": ["code"],
                    "target_columns": ["shop_code"],
                    "source_key": {"kind": "mapping_key"},
                    "target_key": {"kind": "properties", "property_ids": [target_prop["id"]]},
                }},
            },
            {
                "operation": "patch", "target_kind": "dataset", "target_id": source_ds["id"],
                "fields": {"connection_id": conn_id, "snapshot_date_column": "as_of"},
            },
            target_conn_cand["apply_op"],
        ]
    else:
        order_mapping = next(m for m in df["mappings"] if m["type_id"] == order["id"])
        ops = [
            {"operation": "delete", "target_kind": kind, "target_id": item["id"]}
            for kind, item in (("link_type", link), ("mapping", order_mapping), ("dataset", source_ds))
        ] + [target_conn_cand["apply_op"]]
    written = _call(mcp_client, "apply_changes", {"session_id": sid, "ops": ops})
    assert written["structuredContent"]["ok"], written
    resolved = _call(mcp_client, "list_changes", query)["structuredContent"]
    assert resolved["total"] == 0
    assert resolved["review_items"] == []


def test_list_changes_enforces_12kb_page_budget(mcp_client):
    session = create_session(mcp_client)
    ops = [
        {
            "operation": "create",
            "target_kind": "object_type",
            "client_ref": f"budget_obj_{i:02d}",
            "fields": {
                "name": f"fiction_budget_obj_{i:02d}",
                "display_name": f"虚构分页变更对象_{i:02d}",
                "description": f"用于验证 list_changes 十二千字节分页预算的说明文字_{i:02d}_" + ("星" * 180),
            },
        }
        for i in range(25)
    ]
    write_res = _call(mcp_client, "apply_changes", {"session_id": session["id"], "ops": ops})
    assert write_res["isError"] is False
    expected_ids = {w["target_id"] for w in write_res["structuredContent"]["written"]}

    seen_ids: list[str] = []
    cursor = None
    pages = 0
    while True:
        args = {"session_id": session["id"], "limit": 100}
        if cursor is not None:
            args["cursor"] = cursor
        res = _call(mcp_client, "list_changes", args)
        assert res["isError"] is False
        assert len(res["content"][0]["text"].encode("utf-8")) <= MODELING_PAGE_BYTES
        sc = res["structuredContent"]
        assert sc["total"] == 25
        seen_ids.extend(item["target_id"] for item in sc["items"])
        pages += 1
        cursor = sc["next_cursor"]
        if cursor is None:
            break
    assert pages >= 2
    assert len(seen_ids) == 25
    assert set(seen_ids) == expected_ids


# --- Tool 2 & 3: list_tables & describe_tables ------------------------------


def test_list_tables_search_names_filters_and_12kb_pagination(mcp_client):
    session = create_session(mcp_client)
    conn_id = _seed_tables(
        mcp_client,
        "星港分析库",
        "doris",
        "dw_sales",
        [
            {
                "name": "dwd_order_detail",
                "kind": "table",
                "comment": "销售订单明细宽表",
                "primary_key": ["order_id"],
                "columns": [
                    {"name": "order_id", "type": "BIGINT", "nullable": False, "comment": "订单主键"},
                    {"name": "pay_amt", "type": "DECIMALV3(18,2)", "nullable": True, "comment": "实付金额"},
                    {"name": "dt", "type": "DATEV2", "nullable": False, "comment": "业务日期"},
                ],
            },
            {
                "name": "dim_warehouse",
                "kind": "table",
                "comment": "仓库维表",
                "primary_key": [],
                "columns": [
                    {"name": "wh_code", "type": "STRING", "nullable": False, "comment": "仓库编码"},
                    {"name": "region_tag", "type": "VARCHAR(64)", "nullable": True, "comment": "大区标签"},
                ],
            },
            {
                "name": "v_order_summary",
                "kind": "view",
                "comment": "订单汇总视图",
                "primary_key": [],
                "columns": [
                    {"name": "order_cnt", "type": "LARGEINT", "nullable": False, "comment": "订单数"},
                ],
            },
            {
                "name": "deleted_legacy_tbl",
                "kind": "table",
                "missing": True,
                "comment": "已删除表",
                "columns": [],
            },
        ],
    )

    # Search by column comment matches dwd_order_detail and surfaces matched_columns.
    by_col = _call(
        mcp_client,
        "list_tables",
        {"session_id": session["id"], "query": "实付金额"},
    )["structuredContent"]
    assert by_col["total"] == 1
    assert by_col["items"][0]["table_name"] == "dwd_order_detail"
    assert by_col["items"][0]["matched_columns"] == [{"name": "pay_amt", "comment": "实付金额"}]

    # Search by names[] returns matched tables and reports missing_names; missing tables are excluded.
    by_names = _call(
        mcp_client,
        "list_tables",
        {
            "session_id": session["id"],
            "names": ["dw_sales.dim_warehouse", "deleted_legacy_tbl", "nonexistent_tbl"],
        },
    )["structuredContent"]
    assert [t["table_name"] for t in by_names["items"]] == ["dim_warehouse"]
    assert by_names["missing_names"] == ["deleted_legacy_tbl", "nonexistent_tbl"]

    # Filter by kind="view" and connection_id.
    views = _call(
        mcp_client,
        "list_tables",
        {"session_id": session["id"], "connection_id": conn_id, "kind": "view"},
    )["structuredContent"]
    assert [t["table_name"] for t in views["items"]] == ["v_order_summary"]

    # Seed 80 tables to verify 12 KB automatic pagination without truncation.
    many_tables = [
        {
            "name": f"fct_metric_batch_{i:03d}",
            "kind": "table",
            "comment": f"虚构批量业务指标汇总表第 {i:03d} 号用于验证十二千字节自动分页机制",
            "primary_key": ["biz_id"],
            "columns": [
                {"name": "biz_id", "type": "BIGINT", "nullable": False, "comment": "业务编号"},
                {"name": "stat_date", "type": "DATEV2", "nullable": False, "comment": "统计日期"},
            ],
        }
        for i in range(80)
    ]
    batch_conn = _seed_tables(mcp_client, "虚构大仓", "doris", "ods_batch", many_tables)
    collected = []
    cursor = None
    pages = 0
    while True:
        res = _call(
            mcp_client,
            "list_tables",
            {"session_id": session["id"], "connection_id": batch_conn, "limit": 200, "cursor": cursor},
        )
        assert len(res["content"][0]["text"].encode("utf-8")) <= MODELING_PAGE_BYTES
        sc = res["structuredContent"]
        collected.extend(t["table_name"] for t in sc["items"])
        pages += 1
        cursor = sc["next_cursor"]
        if cursor is None:
            break
    assert pages >= 2
    assert len(collected) == 80
    assert len(set(collected)) == 80


def test_describe_tables_value_kind_inference_and_oversized_single_table(mcp_client):
    session = create_session(mcp_client)
    conn_id = _seed_tables(
        mcp_client,
        "星港多类型库",
        "doris",
        "dw_types",
        [
            {
                "name": "olap_events",
                "kind": "table",
                "comment": "无主键 OLAP 事件表",
                "primary_key": [],
                "foreign_keys": [],
                "columns": [
                    {"name": "evt_id", "type": "LARGEINT", "nullable": False, "comment": "事件ID"},
                    {"name": "amt", "type": "DECIMALV3(18,4)", "nullable": True, "comment": "金额"},
                    {"name": "biz_dt", "type": "DATEV2", "nullable": False, "comment": "日期"},
                    {"name": "created_ts", "type": "DATETIMEV2(3)", "nullable": False, "comment": "创建时间"},
                    {"name": "is_valid", "type": "BOOLEAN", "nullable": False, "comment": "有效标记"},
                    {"name": "payload_raw", "type": "JSON", "nullable": True, "comment": "原始报文"},
                ],
            },
            {
                "name": "very_wide_table",
                "kind": "table",
                "comment": "超宽单表",
                "primary_key": ["col_000"],
                "columns": [
                    {
                        "name": f"col_{i:03d}",
                        "type": "VARCHAR(255)",
                        "nullable": True,
                        "comment": f"超宽表业务字段说明编号 {i:03d} 用于构造超过 12 KB 的单个表结构",
                    }
                    for i in range(120)
                ],
            },
        ],
    )

    described = _call(
        mcp_client,
        "describe_tables",
        {
            "session_id": session["id"],
            "tables": [
                "dw_types.olap_events",
                {"table_name": "missing_tbl", "connection_id": conn_id},
            ],
        },
    )["structuredContent"]
    assert described["missing"] == [{"table_name": "missing_tbl", "schema_name": None, "connection_id": conn_id}]
    assert len(described["tables"]) == 1
    tbl = described["tables"][0]
    assert tbl["primary_key"] == []
    kinds = {c["name"]: c["value_kind"] for c in tbl["columns"]}
    assert kinds == {
        "evt_id": "integer",
        "amt": "decimal",
        "biz_dt": "date",
        "created_ts": "datetime",
        "is_valid": "boolean",
        "payload_raw": "string",
    }

    # Column query filter works.
    filtered = _call(
        mcp_client,
        "describe_tables",
        {"session_id": session["id"], "tables": ["olap_events"], "column_query": "金额"},
    )["structuredContent"]
    assert [c["name"] for c in filtered["tables"][0]["columns"]] == ["amt"]

    # Oversized single table (> 12 KB) is returned in full without truncation (design §6).
    wide = _call(
        mcp_client,
        "describe_tables",
        {"session_id": session["id"], "tables": ["dw_types.very_wide_table"]},
    )
    assert len(wide["content"][0]["text"].encode("utf-8")) > MODELING_PAGE_BYTES
    assert len(wide["structuredContent"]["tables"][0]["columns"]) == 120


# --- Tool 4: read_material --------------------------------------------------


def test_read_material_search_lines_outline_json_pointer_and_oversized_line(mcp_client):
    session = create_session(mcp_client)

    md_text = "\n".join(
        [
            "# 销售域口径",
            "订单按付款时间统计。",
            "## 退货规则",
            "部分退货不冲减订单笔数。",
            *[f"补充条目 {i}：" + ("虚构说明文字" * 20) for i in range(1, 140)],
        ]
    )
    md_mat = mcp_client.post(
        ROOT + "/materials",
        params={"name": "销售口径手册.md"},
        content=md_text.encode("utf-8"),
    ).json()

    json_doc = {
        "domain": "starlane",
        "entities": [
            {"name": "order", "title": "订单", "note": "主业务实体"},
            {"name": "shipment", "title": "运单", "note": "履约交付单"},
        ],
    }
    json_text = json.dumps(json_doc, ensure_ascii=False, indent=2)
    json_mat = mcp_client.post(
        ROOT + "/materials",
        params={"name": "实体清单.json"},
        content=json_text.encode("utf-8"),
    ).json()

    archived_mat = mcp_client.post(
        ROOT + "/materials",
        params={"name": "旧口径归档.md"},
        content="归档文档第一行\n归档文档第二行".encode(),
    ).json()
    assert mcp_client.post(ROOT + f"/materials/{archived_mat['id']}/archive").status_code == 200

    # Without material_id: search by name; archived excluded by default.
    listed = _call(mcp_client, "read_material", {"session_id": session["id"]})["structuredContent"]
    listed_ids = {m["id"] for m in listed["materials"]}
    assert {md_mat["id"], json_mat["id"]} <= listed_ids
    assert archived_mat["id"] not in listed_ids

    searched = _call(
        mcp_client,
        "read_material",
        {"session_id": session["id"], "query": "口径"},
    )["structuredContent"]
    assert [m["id"] for m in searched["materials"]] == [md_mat["id"]]

    # Archived material is still readable by explicit material_id.
    archived_read = _call(
        mcp_client,
        "read_material",
        {"session_id": session["id"], "material_id": archived_mat["id"]},
    )["structuredContent"]
    assert "1→归档文档第一行" in archived_read["content"]

    # Markdown outline returns headings with real 1-based line numbers.
    md_outline = _call(
        mcp_client,
        "read_material",
        {"session_id": session["id"], "material_id": md_mat["id"], "outline": True},
    )["structuredContent"]
    assert md_outline["outline_kind"] == "text"
    assert [(h["level"], h["line_start"], h["heading"]) for h in md_outline["items"]] == [
        (1, 1, "销售域口径"),
        (2, 3, "退货规则"),
    ]

    # Paginated line reading stays <= 12 KB per page and preserves exact line numbers.
    pages = []
    cursor = None
    while True:
        res = _call(
            mcp_client,
            "read_material",
            {"session_id": session["id"], "material_id": md_mat["id"], "cursor": cursor},
        )
        assert len(res["content"][0]["text"].encode("utf-8")) <= MODELING_PAGE_BYTES
        sc = res["structuredContent"]
        pages.append(sc)
        cursor = sc["next_cursor"]
        if cursor is None:
            break
    assert len(pages) >= 2
    assert pages[0]["line_start"] == 1
    assert pages[-1]["line_end"] == len(md_text.splitlines())
    for prev_p, next_p in zip(pages, pages[1:], strict=False):
        assert next_p["line_start"] == prev_p["line_end"] + 1

    # JSON outline + json_pointer with real line numbers.
    j_outline = _call(
        mcp_client,
        "read_material",
        {"session_id": session["id"], "material_id": json_mat["id"], "outline": True},
    )["structuredContent"]
    assert j_outline["outline_kind"] == "json"
    assert any(item["pointer"] == "/entities/1" for item in j_outline["items"])

    j_ptr = _call(
        mcp_client,
        "read_material",
        {"session_id": session["id"], "material_id": json_mat["id"], "json_pointer": "/entities/1"},
    )["structuredContent"]
    assert len(j_ptr["items"]) == 1
    entry = j_ptr["items"][0]
    assert entry["value"]["name"] == "shipment"
    json_lines = json_text.splitlines()
    slice_text = "\n".join(json_lines[entry["line_start"] - 1 : entry["line_end"]])
    assert '"shipment"' in slice_text

    # Invalid JSON pointer returns business error (isError: False).
    bad_ptr = _call(
        mcp_client,
        "read_material",
        {"session_id": session["id"], "material_id": json_mat["id"], "json_pointer": "/nope"},
    )
    assert bad_ptr["isError"] is False
    assert bad_ptr["structuredContent"]["code"] == "pointer_not_found"

    # Single line > 12 KB is returned in full without truncation.
    huge_line = "超长单行" * 4000  # ~48 KB UTF-8
    huge_mat = mcp_client.post(
        ROOT + "/materials",
        params={"name": "超长单行.txt"},
        content=(huge_line + "\n第二行").encode("utf-8"),
    ).json()
    huge_p1 = _call(
        mcp_client,
        "read_material",
        {"session_id": session["id"], "material_id": huge_mat["id"]},
    )["structuredContent"]
    assert huge_p1["line_start"] == 1 and huge_p1["line_end"] == 1
    assert huge_p1["content"] == f"1→{huge_line}"
    assert huge_p1["next_cursor"] is not None
    huge_p2 = _call(
        mcp_client,
        "read_material",
        {"session_id": session["id"], "material_id": huge_mat["id"], "cursor": huge_p1["next_cursor"]},
    )["structuredContent"]
    assert huge_p2["content"] == "2→第二行"
    assert huge_p2["next_cursor"] is None


# --- Tool 5 & 6: search_elements & get_element (MM-14 shared layer) ---------


def test_search_elements_and_get_element_cover_draft_mappings_staged_instances_and_isolate_ask_mcp(mcp_client):
    session = create_session(mcp_client)
    draft = deepcopy(session["draft"])
    obj = draft["object_types"][0]
    ds = draft["datasets"][0]
    mapping = {
        "id": str(uuid4()),
        "type_id": obj["id"],
        "binding_mode": "independent",
        "sources": [{"id": "main", "dataset_id": ds["id"], "key_columns": [ds["columns"][0]["name"]]}],
        "fields": {},
        "membership_source_id": None,
        "inherited_link_bindings": {},
    }
    draft["mappings"].append(mapping)

    # Unpublished definition edit in this session.
    draft["object_types"][0]["display_name"] = "星港未发布伙伴"
    draft["object_types"][0]["description"] = "仅本会话可见的未发布说明"
    session = save(mcp_client, session, draft).json()

    # Staged new instance + pending update to an existing published instance in this session.
    customer_fact = baseline(mcp_client, session)["items"][0]
    order_type = next(t for t in session["draft"]["object_types"] if t["name"] == "order")
    link_type = session["draft"]["link_types"][0]
    updated_fact = deepcopy(customer_fact["element"])
    updated_fact.pop("id", None)
    updated_fact["values"]["label"] = "草稿修改后客户名"
    session, batch = accept_all(
        mcp_client,
        session,
        [
            {
                "client_ref": "staged-order",
                "operation": "create",
                "target_kind": "material_object",
                "after": {"type_id": order_type["id"], "values": {"order_no": "ORD-STAGED-77"}},
            },
            {
                "client_ref": "staged-link",
                "operation": "create",
                "target_kind": "material_link",
                "after": {
                    "type_id": link_type["id"],
                    "source_id": {"client_ref": "staged-order"},
                    "target_id": customer_fact["target_id"],
                },
            },
            {
                **instance_update(customer_fact),
                "operation": "update",
                "after": updated_fact,
            },
        ],
    )
    staged_order_id = next(
        i["target_id"] for i in batch["items"] if i["client_ref"] == "staged-order"
    )
    staged_link_id = next(
        i["target_id"] for i in batch["items"] if i["client_ref"] == "staged-link"
    )

    # 1. Modeling search_elements sees unpublished definition edits, mappings, and staged instances.
    hit_def = _call(
        mcp_client,
        "search_elements",
        {"session_id": session["id"], "query": "星港未发布伙伴"},
    )["structuredContent"]
    assert any(i["id"] == obj["id"] and i["kind"] == "object_type" for i in hit_def["items"])
    # Expansion from object_type pulls in its mapping!
    assert any(i["id"] == mapping["id"] and i["kind"] == "mapping" for i in hit_def["items"])

    hit_mapping = _call(
        mcp_client,
        "search_elements",
        {"session_id": session["id"], "query": "", "kinds": ["mapping"]},
    )["structuredContent"]
    assert any(i["id"] == mapping["id"] for i in hit_mapping["items"])

    hit_staged = _call(
        mcp_client,
        "search_elements",
        {"session_id": session["id"], "query": "ORD-STAGED-77", "kinds": ["material_object"]},
    )["structuredContent"]
    assert [i["id"] for i in hit_staged["items"]] == [staged_order_id]

    hit_pending_update = _call(
        mcp_client,
        "search_elements",
        {"session_id": session["id"], "query": "草稿修改后客户名", "kinds": ["material_object"]},
    )["structuredContent"]
    assert [i["id"] for i in hit_pending_update["items"]] == [customer_fact["target_id"]]

    hit_link = _call(
        mcp_client,
        "search_elements",
        {"session_id": session["id"], "query": "ORD-STAGED-77", "kinds": ["material_link"]},
    )["structuredContent"]
    assert [i["id"] for i in hit_link["items"]] == [staged_link_id]

    # 2. Ask-data /mcp stays strictly on the published version + active visible() instances!
    ask_search = mcp_request(
        mcp_client,
        "tools/call",
        {"name": "search_ontology", "arguments": {"query": "星港未发布伙伴"}},
        headers=_bearer(ASK_TOKEN),
    ).json()["result"]["structuredContent"]
    assert ask_search["items"] == []

    ask_objects = mcp_request(
        mcp_client,
        "tools/call",
        {"name": "search_objects", "arguments": {"q": "ORD-STAGED-77"}},
        headers=_bearer(ASK_TOKEN),
    ).json()["result"]["structuredContent"]
    assert ask_objects["items"] == []

    ask_updated = mcp_request(
        mcp_client,
        "tools/call",
        {"name": "search_objects", "arguments": {"q": "草稿修改后客户名"}},
        headers=_bearer(ASK_TOKEN),
    ).json()["result"]["structuredContent"]
    assert ask_updated["items"] == []

    # 3. get_element returns full definition + referenced_by, omits evidence by default, includes on demand.
    el_no_ev = _call(
        mcp_client,
        "get_element",
        {"session_id": session["id"], "id": customer_fact["target_id"]},
    )["structuredContent"]
    assert el_no_ev["kind"] == "material_object"
    assert "evidence" not in el_no_ev["definition"]
    assert el_no_ev["evidence_count"] == len(updated_fact["evidence"])
    assert any(ref["id"] == staged_link_id for ref in el_no_ev["referenced_by"])

    el_with_ev = _call(
        mcp_client,
        "get_element",
        {"session_id": session["id"], "id": customer_fact["target_id"], "include_evidence": True},
    )["structuredContent"]
    assert el_with_ev["definition"]["evidence"] == updated_fact["evidence"]

    # get_element works for mapping and object_type (referenced_by includes properties, mapping, instances).
    el_map = _call(
        mcp_client,
        "get_element",
        {"session_id": session["id"], "id": mapping["id"]},
    )["structuredContent"]
    assert el_map["kind"] == "mapping"
    assert el_map["definition"]["id"] == mapping["id"]

    el_obj = _call(
        mcp_client,
        "get_element",
        {"session_id": session["id"], "id": obj["id"]},
    )["structuredContent"]
    ref_ids = {r["id"] for r in el_obj["referenced_by"]}
    assert mapping["id"] in ref_ids

    # Missing element returns business error (isError: False).
    missing_el = _call(
        mcp_client,
        "get_element",
        {"session_id": session["id"], "id": str(uuid4())},
    )
    assert missing_el["isError"] is False
    assert missing_el["structuredContent"]["code"] == "element_not_found"

    # Deleting a published instance in this session hides it from modeling reads,
    # while ask-data /mcp still reads the published active instance.
    latest_customer = next(
        i for i in baseline(mcp_client, session)["items"] if i["target_id"] == customer_fact["target_id"]
    )
    session, _ = accept_all(
        mcp_client,
        session,
        [{**instance_update(latest_customer), "operation": "delete", "after": None}],
    )
    after_del = _call(
        mcp_client,
        "get_element",
        {"session_id": session["id"], "id": customer_fact["target_id"]},
    )
    assert after_del["isError"] is False
    assert after_del["structuredContent"]["code"] == "element_not_found"

    ask_still_sees = mcp_request(
        mcp_client,
        "tools/call",
        {"name": "get_object", "arguments": {"id": customer_fact["target_id"]}},
        headers=_bearer(ASK_TOKEN),
    ).json()["result"]
    assert ask_still_sees["isError"] is False
    assert ask_still_sees["structuredContent"]["item"]["id"] == customer_fact["target_id"]


def test_search_elements_paginates_within_12kb(mcp_client):
    session = create_session(mcp_client)
    draft = deepcopy(session["draft"])
    owner_id = draft["object_types"][0]["id"]
    for i in range(60):
        draft["properties"].append(
            {
                "id": str(uuid4()),
                "owner_type_id": owner_id,
                "name": f"extra_field_{i:03d}",
                "display_name": f"虚构分页属性_{i:03d}",
                "description": f"用于验证 search_elements 十二千字节分页机制的虚构属性说明编号 {i:03d}",
                "synonyms": [f"分页别名{i:03d}"],
                "value_kind": "string",
                "value_type_id": None,
                "identifier": False,
                "required": False,
                "evidence": [],
            }
        )
    session = save(mcp_client, session, draft).json()
    collected = []
    cursor = None
    pages = 0
    while True:
        res = _call(
            mcp_client,
            "search_elements",
            {
                "session_id": session["id"],
                "query": "",
                "kinds": ["property"],
                "limit": 100,
                "cursor": cursor,
            },
        )
        assert len(res["content"][0]["text"].encode("utf-8")) <= MODELING_PAGE_BYTES
        sc = res["structuredContent"]
        collected.extend(item["id"] for item in sc["items"])
        pages += 1
        cursor = sc["next_cursor"]
        if cursor is None:
            break
    assert pages >= 2
    assert len(collected) >= 60
    assert len(collected) == len(set(collected))


def test_get_element_returns_oversized_single_element_in_full(mcp_client):
    session = create_session(mcp_client)
    draft = deepcopy(session["draft"])
    # Dataset with 140 columns easily exceeds 12 KB on its own.
    ds = draft["datasets"][0]
    ds["columns"] = [
        {
            "name": f"metric_col_{i:03d}",
            "physical_type": "VARCHAR(128)",
            "comment": f"超宽数据集列注释编号 {i:03d} 用于验证单元素超过 12 KB 整份返回不截断",
        }
        for i in range(140)
    ]
    session = save(mcp_client, session, draft).json()

    res = _call(
        mcp_client,
        "get_element",
        {"session_id": session["id"], "id": ds["id"]},
    )
    assert res["isError"] is False
    assert len(res["content"][0]["text"].encode("utf-8")) > MODELING_PAGE_BYTES
    assert len(res["structuredContent"]["definition"]["columns"]) == 140


# --- Fix round 1 regressions (#2, #3, #5, #7, #8) ---------------------------


def test_read_material_large_file_streams_first_page_and_caps_structured_reads(mcp_client, monkeypatch):
    import hashlib
    from pathlib import Path

    from ontofoundry_api.db_models import MaterialRecord
    from ontofoundry_api.services.mcp_modeling import MAX_STRUCTURED_MATERIAL_BYTES

    session = create_session(mcp_client)
    # Build a > 5 MiB text file directly on disk + register its MaterialRecord.
    line_template = "虚构大材料测试行数据用于验证流式读取与首屏预算" + ("X" * 60) + "\n"
    line_count = (MAX_STRUCTURED_MATERIAL_BYTES // len(line_template.encode())) + 200
    raw_bytes = (line_template * line_count).encode()
    assert len(raw_bytes) > MAX_STRUCTURED_MATERIAL_BYTES
    sha = hashlib.sha256(raw_bytes).hexdigest()
    mat_id = str(uuid4())
    dest = mcp_client.app.state.settings.data_dir.resolve() / WID / f"{sha}.md"
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(raw_bytes)
    with mcp_client.app.state.session_factory() as db:
        db.add(
            MaterialRecord(
                id=mat_id,
                workspace_id=WID,
                name="虚构大体积材料.json",
                sha256=sha,
                origin="upload",
                byte_size=len(raw_bytes),
                chunk_count=0,
            )
        )
        db.commit()

    # Structured reads (outline / json_pointer) reject > 5 MiB before loading into memory.
    orig_read_text = Path.read_text

    def forbid_read_text(self, *args, **kwargs):
        if self.resolve() == dest:
            raise AssertionError("Large material must not be loaded with read_text()")
        return orig_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", forbid_read_text)

    outline_err = _call(
        mcp_client,
        "read_material",
        {"session_id": session["id"], "material_id": mat_id, "outline": True},
    )
    assert outline_err["isError"] is False
    assert outline_err["structuredContent"]["code"] == "material_too_large_for_structured_read"
    assert outline_err["structuredContent"]["errors"][0]["path"] == "/outline"

    ptr_err = _call(
        mcp_client,
        "read_material",
        {"session_id": session["id"], "material_id": mat_id, "json_pointer": ""},
    )
    assert ptr_err["isError"] is False
    assert ptr_err["structuredContent"]["code"] == "material_too_large_for_structured_read"
    assert ptr_err["structuredContent"]["errors"][0]["path"] == "/json_pointer"

    # Streaming line read serves page 1 and page 2 cleanly without calling read_text().
    p1 = _call(
        mcp_client,
        "read_material",
        {"session_id": session["id"], "material_id": mat_id, "start_line": 1},
    )
    assert p1["isError"] is False
    assert len(p1["content"][0]["text"].encode()) <= MODELING_PAGE_BYTES
    sc1 = p1["structuredContent"]
    assert sc1["line_start"] == 1
    assert sc1["line_end"] >= 1
    assert sc1["next_cursor"] is not None
    assert sc1["content"].startswith("1→")

    p2 = _call(
        mcp_client,
        "read_material",
        {
            "session_id": session["id"],
            "material_id": mat_id,
            "start_line": 1,
            "cursor": sc1["next_cursor"],
        },
    )
    assert p2["isError"] is False
    assert len(p2["content"][0]["text"].encode()) <= MODELING_PAGE_BYTES
    sc2 = p2["structuredContent"]
    assert sc2["line_start"] == sc1["line_end"] + 1
    assert sc2["next_cursor"] is not None


def test_list_tables_budgets_missing_names_within_12kb_with_continuation(mcp_client):
    import hashlib

    session = create_session(mcp_client)
    # Use incompressible ~200-char table names so a naive cursor embedding raw `names`
    # would exceed 12 KiB on its own.
    missing_req = [
        f"dw_missing.t_{i:03d}_"
        + "".join(hashlib.sha256(f"tbl-{i}-{k}".encode()).hexdigest() for k in range(3))[:180]
        for i in range(100)
    ]

    collected = []
    cursor = None
    pages = 0
    first_cursor = None
    while True:
        args = {"session_id": session["id"], "names": missing_req}
        if cursor is not None:
            args["cursor"] = cursor
        res = _call(mcp_client, "list_tables", args)
        assert res["isError"] is False
        assert len(res["content"][0]["text"].encode()) <= MODELING_PAGE_BYTES
        sc = res["structuredContent"]
        assert "missing_names_next_cursor" not in sc
        assert sc["missing_names_total"] == 100
        collected.extend(sc["missing_names"])
        pages += 1
        cursor = sc["next_cursor"]
        if first_cursor is None and cursor is not None:
            first_cursor = cursor
            assert len(cursor.encode()) < 1024
        if cursor is None:
            break
    assert pages >= 2
    assert collected == missing_req

    # Cursor still binds the exact filter input via its fixed-length digest.
    tampered = _call(
        mcp_client,
        "list_tables",
        {"session_id": session["id"], "names": [*missing_req[:-1], "dw_missing.other"], "cursor": first_cursor},
    )
    assert tampered["isError"] is False
    assert tampered["structuredContent"]["code"] == "cursor_invalid"
    assert tampered["structuredContent"]["errors"][0]["path"] == "/cursor"


def test_get_element_budgets_referenced_by_within_12kb_with_continuation(mcp_client):
    session = create_session(mcp_client)
    draft = deepcopy(session["draft"])
    owner = draft["object_types"][0]
    added_ids = []
    for i in range(180):
        pid = str(uuid4())
        added_ids.append(pid)
        draft["properties"].append(
            {
                "id": pid,
                "owner_type_id": owner["id"],
                "name": f"ref_budget_prop_{i:03d}",
                "display_name": f"虚构反查分页属性_{i:03d}",
                "description": "",
                "synonyms": [],
                "value_kind": "string",
                "value_type_id": None,
                "identifier": False,
                "required": False,
                "evidence": [],
            }
        )
    session = save(mcp_client, session, draft).json()

    first = _call(
        mcp_client,
        "get_element",
        {"session_id": session["id"], "id": owner["id"]},
    )
    assert first["isError"] is False
    assert len(first["content"][0]["text"].encode()) <= MODELING_PAGE_BYTES
    sc = first["structuredContent"]
    assert "referenced_by_next_cursor" not in sc
    assert sc["definition"]["id"] == owner["id"]
    total_refs = sc["referenced_by_total"]
    assert total_refs >= 180
    assert sc["next_cursor"] is not None

    seen_refs = [r["id"] for r in sc["referenced_by"]]
    cursor = sc["next_cursor"]
    pages = 1
    while cursor is not None:
        nxt = _call(
            mcp_client,
            "get_element",
            {"session_id": session["id"], "id": owner["id"], "cursor": cursor},
        )
        assert nxt["isError"] is False
        assert len(nxt["content"][0]["text"].encode()) <= MODELING_PAGE_BYTES
        nsc = nxt["structuredContent"]
        assert "referenced_by_next_cursor" not in nsc
        assert nsc["referenced_by_total"] == total_refs
        seen_refs.extend(r["id"] for r in nsc["referenced_by"])
        cursor = nsc["next_cursor"]
        pages += 1

    assert pages >= 2
    assert len(seen_refs) == total_refs
    assert len(set(seen_refs)) == total_refs
    assert set(added_ids) <= set(seen_refs)


def test_read_material_json_pointer_u2028_matches_lines_and_evidence_check(mcp_client):
    from ontofoundry_api.domain.evidence import check_material_evidence
    from ontofoundry_api.services.materials_lookup import material_lookup

    session = create_session(mcp_client)
    # Include a literal U+2028 line separator before the target field.
    raw_json = '{\n  "intro": "第一段\u2028第二段",\n  "target": "星港订单口径"\n}\n'
    mat = mcp_client.post(
        ROOT + "/materials",
        params={"name": "含行分隔符.json"},
        content=raw_json.encode(),
    ).json()

    ptr_res = _call(
        mcp_client,
        "read_material",
        {"session_id": session["id"], "material_id": mat["id"], "json_pointer": "/target"},
    )["structuredContent"]
    entry = ptr_res["items"][0]
    ls, le = entry["line_start"], entry["line_end"]
    assert ls == 4 and le == 4

    # Normal streaming line read at (ls, le) returns the exact same target line.
    line_res = _call(
        mcp_client,
        "read_material",
        {
            "session_id": session["id"],
            "material_id": mat["id"],
            "start_line": ls,
            "end_line": le,
        },
    )["structuredContent"]
    assert "星港订单口径" in line_res["content"]
    assert line_res["line_start"] == ls and line_res["line_end"] == le

    # Evidence validation passes with the exact line range returned by json_pointer.
    with mcp_client.app.state.session_factory() as db:
        lookup = material_lookup(db, mcp_client.app.state.settings, WID)
        check_material_evidence(
            {
                "id": str(uuid4()),
                "kind": "material",
                "material_id": mat["id"],
                "material_sha256": mat["sha256"],
                "locator": {"line_start": ls, "line_end": le},
                "quote": "星港订单口径",
            },
            lookup,
            "test",
        )


def test_locatable_business_errors_include_field_paths(mcp_client):
    session = create_session(mcp_client)
    mat = mcp_client.post(
        ROOT + "/materials",
        params={"name": "短文本.txt"},
        content="第一行\n第二行".encode(),
    ).json()

    cases = [
        (
            "read_material",
            {"session_id": session["id"], "material_id": mat["id"], "start_line": 99},
            "invalid_line_range",
            "/start_line",
        ),
        (
            "read_material",
            {"session_id": session["id"], "material_id": mat["id"], "start_line": 2, "end_line": 1},
            "invalid_line_range",
            "/end_line",
        ),
        (
            "read_material",
            {"session_id": session["id"], "material_id": mat["id"], "json_pointer": "/a"},
            "invalid_json",
            "/json_pointer",
        ),
        (
            "read_material",
            {"session_id": session["id"], "material_id": str(uuid4())},
            "material_not_found",
            "/material_id",
        ),
        (
            "get_element",
            {"session_id": session["id"], "id": str(uuid4())},
            "element_not_found",
            "/id",
        ),
        (
            "list_tables",
            {"session_id": str(uuid4())},
            "session_not_found",
            "/session_id",
        ),
        (
            "list_tables",
            {"session_id": session["id"], "cursor": "tampered-cursor"},
            "cursor_invalid",
            "/cursor",
        ),
    ]
    for tool_name, arguments, expected_code, expected_path in cases:
        res = _call(mcp_client, tool_name, arguments)
        assert res["isError"] is False, (tool_name, res)
        sc = res["structuredContent"]
        assert sc["ok"] is False
        assert sc["code"] == expected_code
        assert sc["errors"][0]["path"] == expected_path


def test_two_modeling_sessions_are_isolated_for_staged_and_published_instance_changes(mcp_client):
    session_a = create_session(mcp_client)
    session_b = create_session(mcp_client)

    # Session A edits a definition and creates/modifies instances.
    draft_a = deepcopy(session_a["draft"])
    obj_id = draft_a["object_types"][0]["id"]
    draft_a["object_types"][0]["display_name"] = "会话A专属伙伴"
    session_a = save(mcp_client, session_a, draft_a).json()

    customer_fact = baseline(mcp_client, session_a)["items"][0]
    original_label = customer_fact["element"]["values"]["label"]
    order_type = next(t for t in session_a["draft"]["object_types"] if t["name"] == "order")
    link_type = session_a["draft"]["link_types"][0]
    modified_customer = deepcopy(customer_fact["element"])
    modified_customer.pop("id", None)
    modified_customer["values"]["label"] = "云帆商行独享名"

    session_a, batch_a = accept_all(
        mcp_client,
        session_a,
        [
            {
                "client_ref": "only-in-a",
                "operation": "create",
                "target_kind": "material_object",
                "after": {"type_id": order_type["id"], "values": {"order_no": "ORD-ONLY-A-99"}},
            },
            {
                "client_ref": "link-in-a",
                "operation": "create",
                "target_kind": "material_link",
                "after": {
                    "type_id": link_type["id"],
                    "source_id": {"client_ref": "only-in-a"},
                    "target_id": customer_fact["target_id"],
                },
            },
            {
                **instance_update(customer_fact),
                "operation": "update",
                "after": modified_customer,
            },
        ],
    )
    staged_a_id = next(i["target_id"] for i in batch_a["items"] if i["client_ref"] == "only-in-a")
    link_a_id = next(i["target_id"] for i in batch_a["items"] if i["client_ref"] == "link-in-a")

    # Session A sees its own edits, staged object, staged link, and modified published instance.
    assert _call(
        mcp_client, "get_element", {"session_id": session_a["id"], "id": obj_id}
    )["structuredContent"]["definition"]["display_name"] == "会话A专属伙伴"
    assert _call(
        mcp_client, "get_element", {"session_id": session_a["id"], "id": staged_a_id}
    )["structuredContent"]["definition"]["values"]["order_no"] == "ORD-ONLY-A-99"
    assert _call(
        mcp_client, "get_element", {"session_id": session_a["id"], "id": customer_fact["target_id"]}
    )["structuredContent"]["definition"]["values"]["label"] == "云帆商行独享名"

    # Session B does NOT see A's draft edit, staged object, staged link, or pending instance update.
    assert _call(
        mcp_client, "get_element", {"session_id": session_b["id"], "id": obj_id}
    )["structuredContent"]["definition"]["display_name"] != "会话A专属伙伴"
    assert _call(
        mcp_client,
        "search_elements",
        {"session_id": session_b["id"], "query": "ORD-ONLY-A-99"},
    )["structuredContent"]["items"] == []
    assert _call(
        mcp_client, "get_element", {"session_id": session_b["id"], "id": staged_a_id}
    )["structuredContent"]["code"] == "element_not_found"
    assert _call(
        mcp_client, "get_element", {"session_id": session_b["id"], "id": link_a_id}
    )["structuredContent"]["code"] == "element_not_found"

    b_customer = _call(
        mcp_client, "get_element", {"session_id": session_b["id"], "id": customer_fact["target_id"]}
    )["structuredContent"]
    assert b_customer["definition"]["values"]["label"] == original_label
    assert _call(
        mcp_client,
        "search_elements",
        {"session_id": session_b["id"], "query": "云帆商行独享名"},
    )["structuredContent"]["items"] == []

    # Session A deletes the published instance -> invisible in A, still original in B.
    latest_a_customer = next(
        i for i in baseline(mcp_client, session_a)["items"] if i["target_id"] == customer_fact["target_id"]
    )
    session_a, _ = accept_all(
        mcp_client,
        session_a,
        [{**instance_update(latest_a_customer), "operation": "delete", "after": None}],
    )
    assert _call(
        mcp_client, "get_element", {"session_id": session_a["id"], "id": customer_fact["target_id"]}
    )["structuredContent"]["code"] == "element_not_found"

    b_customer_after_a_del = _call(
        mcp_client, "get_element", {"session_id": session_b["id"], "id": customer_fact["target_id"]}
    )["structuredContent"]
    assert b_customer_after_a_del["definition"]["values"]["label"] == original_label
    assert any(
        i["id"] == customer_fact["target_id"]
        for i in _call(
            mcp_client,
            "search_elements",
            {"session_id": session_b["id"], "query": original_label, "kinds": ["material_object"]},
        )["structuredContent"]["items"]
    )


# --- Fix round 2 regressions (line cap, cursor digest, unified next_cursor, total_lines doc)


def test_iter_material_lines_matches_splitlines_across_small_chunks(tmp_path):
    from ontofoundry_api.services.material_source import (
        iter_material_lines,
        split_material_lines,
    )

    samples = [
        "",
        "single-no-newline",
        "single-with-newline\n",
        "\n\n",
        "a\r\nb\rc\nd\u2028e\u2029f\x85g\x0bh\x0ci\r\n",
        "\ufeffbom-line1\r\nline2\r\r\nline4",
    ]
    for idx, text in enumerate(samples):
        path = tmp_path / f"sample_{idx}.txt"
        path.write_text(text, encoding="utf-8")
        expected = split_material_lines(text.removeprefix("\ufeff"))
        for chunk_size in (1, 2, 3, 7, 64):
            stream = iter_material_lines(path, chunk_size=chunk_size)
            got = list(stream)
            assert got == list(enumerate(expected, 1)), (idx, chunk_size)
            assert stream.seen_lines == len(expected)
            assert stream.reached_eof is True

            if len(expected) >= 2:
                sliced = iter_material_lines(path, start_line=2, chunk_size=chunk_size)
                assert list(sliced) == list(enumerate(expected[1:], 2))
                assert sliced.seen_lines == len(expected)
                assert sliced.reached_eof is True


def test_read_material_caps_oversized_single_line_and_skips_prior_huge_lines(mcp_client):
    from ontofoundry_api.services.mcp_modeling import MAX_MATERIAL_LINE_BYTES

    session = create_session(mcp_client)
    # Line 1 is short; line 2 is a 300 KiB minified JSON line (> 64 KiB cap); line 3 is short.
    huge_json_line = '{"blob":"' + ("a" * 300_000) + '"}'
    content = f"首行标题\n{huge_json_line}\n第三行尾声\n"
    resp = mcp_client.post(
        ROOT + "/materials",
        params={"name": "含超长行材料.txt"},
        content=content.encode("utf-8"),
    )
    assert resp.status_code in (200, 201), resp.text
    mat = resp.json()

    # Reading from line 1 succeeds without waiting for line 2 to finish scanning,
    # returning line 1 and a next_cursor pointing to line 2.
    p1 = _call(
        mcp_client,
        "read_material",
        {"session_id": session["id"], "material_id": mat["id"], "start_line": 1},
    )
    assert p1["isError"] is False
    sc1 = p1["structuredContent"]
    assert sc1["line_start"] == 1 and sc1["line_end"] == 1
    assert sc1["content"] == "1→首行标题"
    assert sc1["next_cursor"] is not None
    assert "total_lines" not in sc1["material"]

    # Continuing to line 2 hits the 64 KiB single-line cap and returns a locatable business error.
    p2 = _call(
        mcp_client,
        "read_material",
        {
            "session_id": session["id"],
            "material_id": mat["id"],
            "start_line": 1,
            "cursor": sc1["next_cursor"],
        },
    )
    assert p2["isError"] is False
    sc2 = p2["structuredContent"]
    assert sc2["ok"] is False
    assert sc2["code"] == "line_too_long"
    assert sc2["errors"][0]["path"] == "/start_line"
    assert sc2["line"] == 2
    assert sc2["max_line_bytes"] == MAX_MATERIAL_LINE_BYTES

    # Skipping past line 2 with start_line=3 discards line 2 without buffering or failing,
    # and reaches EOF so material.total_lines is populated.
    p3 = _call(
        mcp_client,
        "read_material",
        {"session_id": session["id"], "material_id": mat["id"], "start_line": 3},
    )
    assert p3["isError"] is False
    sc3 = p3["structuredContent"]
    assert sc3["line_start"] == 3 and sc3["line_end"] == 3
    assert sc3["content"] == "3→第三行尾声"
    assert sc3["next_cursor"] is None
    assert sc3["material"]["total_lines"] == 3


def test_list_and_describe_tables_mixed_matched_and_missing_paginate_via_next_cursor(mcp_client):
    import hashlib

    session = create_session(mcp_client)
    seeded = [
        {
            "name": f"fct_mixed_{i:02d}",
            "kind": "table",
            "comment": f"混合分页测试表 {i:02d}",
            "primary_key": ["id"],
            "columns": [
                {"name": "id", "type": "BIGINT", "nullable": False, "comment": "主键"},
                {"name": "amt", "type": "DECIMAL(18,2)", "nullable": True, "comment": "金额"},
            ],
        }
        for i in range(4)
    ]
    _seed_tables(mcp_client, "星港混合仓", "doris", "dw_mixed", seeded)

    incompressible_missing = [
        f"dw_mixed.absent_{i:02d}_"
        + "".join(hashlib.sha256(f"desc-{i}-{k}".encode()).hexdigest() for k in range(3))[:170]
        for i in range(45)
    ]
    matched_names = [f"dw_mixed.fct_mixed_{i:02d}" for i in range(4)]

    # list_tables with limit=2: matched tables span 2 pages, followed by missing_names pages,
    # all driven solely by next_cursor.
    got_tables = []
    got_missing = []
    cursor = None
    pages = 0
    while True:
        args = {
            "session_id": session["id"],
            "names": matched_names + incompressible_missing,
            "limit": 2,
        }
        if cursor is not None:
            args["cursor"] = cursor
        res = _call(mcp_client, "list_tables", args)
        assert res["isError"] is False
        assert len(res["content"][0]["text"].encode()) <= MODELING_PAGE_BYTES
        sc = res["structuredContent"]
        assert "missing_names_next_cursor" not in sc
        assert sc["missing_names_total"] == len(incompressible_missing)
        got_tables.extend(item["table_name"] for item in sc["items"])
        got_missing.extend(sc["missing_names"])
        pages += 1
        cursor = sc["next_cursor"]
        if cursor is not None:
            assert len(cursor.encode()) < 1024
        else:
            break
    assert pages >= 4
    assert got_tables == [f"fct_mixed_{i:02d}" for i in range(4)]
    assert got_missing == incompressible_missing

    # describe_tables with 4 matched + 45 incompressible missing selectors (total 49 <= 50),
    # all paginated strictly within 12 KiB via unified next_cursor.
    desc_tables = []
    desc_missing = []
    cursor = None
    pages = 0
    while True:
        args = {
            "session_id": session["id"],
            "tables": matched_names + incompressible_missing,
            "limit": 20,
        }
        if cursor is not None:
            args["cursor"] = cursor
        res = _call(mcp_client, "describe_tables", args)
        assert res["isError"] is False
        assert len(res["content"][0]["text"].encode()) <= MODELING_PAGE_BYTES
        sc = res["structuredContent"]
        assert "missing_next_cursor" not in sc
        assert sc["missing_total"] == len(incompressible_missing)
        desc_tables.extend(t["table_name"] for t in sc["tables"])
        desc_missing.extend(sc["missing"])
        pages += 1
        cursor = sc["next_cursor"]
        if cursor is not None:
            assert len(cursor.encode()) < 1024
        else:
            break
    assert pages >= 2
    assert desc_tables == [f"fct_mixed_{i:02d}" for i in range(4)]
    assert desc_missing == incompressible_missing


def test_tool_descriptions_document_next_cursor_and_total_lines_semantics(mcp_client):
    listed = {t["name"]: t["description"] for t in _rpc(mcp_client, "tools/list").json()["result"]["tools"]}
    assert "next_cursor" in listed["list_tables"]
    assert "missing_names_next_cursor" not in listed["list_tables"]
    assert "next_cursor" in listed["describe_tables"]
    assert "missing_next_cursor" not in listed["describe_tables"]
    assert "next_cursor" in listed["get_element"]
    assert "referenced_by_next_cursor" not in listed["get_element"]
    assert "material.total_lines" in listed["read_material"]
    assert "end_line" in listed["read_material"]

    # Stopping at explicit end_line omits material.total_lines while reading to EOF includes it.
    session = create_session(mcp_client)
    mat = mcp_client.post(
        ROOT + "/materials",
        params={"name": "两行材料.txt"},
        content="第一行\n第二行".encode(),
    ).json()
    bounded = _call(
        mcp_client,
        "read_material",
        {"session_id": session["id"], "material_id": mat["id"], "start_line": 1, "end_line": 2},
    )["structuredContent"]
    assert bounded["next_cursor"] is None
    assert "total_lines" not in bounded["material"]

    full = _call(
        mcp_client,
        "read_material",
        {"session_id": session["id"], "material_id": mat["id"], "start_line": 1},
    )["structuredContent"]
    assert full["next_cursor"] is None
    assert full["material"]["total_lines"] == 2


# --- Write Tool 1: apply_changes --------------------------------------------


def test_apply_changes_schema_requires_fields_by_operation_and_example_is_valid(mcp_client):
    listed = {
        tool["name"]: tool
        for tool in _rpc(mcp_client, "tools/list").json()["result"]["tools"]
    }
    tool = listed["apply_changes"]
    schema = tool["inputSchema"]
    validator = Draft202012Validator(schema)
    example, _ = json.JSONDecoder().raw_decode(
        tool["description"][tool["description"].index("{"):]
    )
    validator.validate(example)
    patch, = example["ops"]
    assert patch["operation"] == "patch"
    assert set(patch["fields"]) == {"description"}

    operations = {
        "create": ({"fields": {"name": "fiction_shop"}}, {"fields"}),
        "patch": ({"target_id": patch["target_id"], "fields": {}}, {"target_id", "fields"}),
        "delete": ({"target_id": patch["target_id"]}, {"target_id"}),
    }
    for operation, (fields, required) in operations.items():
        op = {"operation": operation, "target_kind": "object_type", **fields}
        assert validator.is_valid({"session_id": example["session_id"], "ops": [op]})
        for key in required | {"operation", "target_kind"}:
            without_key = {k: v for k, v in op.items() if k != key}
            assert not validator.is_valid({"session_id": example["session_id"], "ops": [without_key]})
    delete_with_fields = {**op, "fields": {}}
    assert not validator.is_valid({"session_id": example["session_id"], "ops": [delete_with_fields]})
    assert "objects 每项至少填写 table" in listed["add_objects_from_tables"]["description"]
    assert "view=review" in listed["list_changes"]["description"]


def test_apply_changes_reports_all_missing_fields_and_illegal_keys_in_one_result(mcp_client):
    session = create_session(mcp_client)
    got = _call(mcp_client, "apply_changes", {
        "session_id": session["id"],
        "ops": [
            {"operation": "patch", "definition": {"description": "虚构说明"}, "changes": {}},
            {"op": "create", "kind": "object_type", "patch": {"name": "fiction_shop"}},
            {"operation": "delete", "target_kind": "object_type", "fields": {}},
        ],
    })
    assert got["isError"] is False
    result = got["structuredContent"]
    assert not result["ok"]
    errors = {error["path"]: error for error in result["errors"]}
    assert {path for path, error in errors.items() if error["code"] == "missing"} == {
        "/ops/0/target_kind", "/ops/0/target_id", "/ops/0/fields",
        "/ops/1/operation", "/ops/1/target_kind", "/ops/1/fields",
        "/ops/2/target_id",
    }
    assert {path for path, error in errors.items() if error["code"] == "extra_forbidden"} == {
        "/ops/0/definition", "/ops/0/changes",
        "/ops/1/op", "/ops/1/kind", "/ops/1/patch", "/ops/2/fields",
    }
    for path in ("/ops/0/definition", "/ops/0/changes", "/ops/1/patch"):
        assert "请使用 fields" in errors[path]["message"]
    assert "请使用 operation" in errors["/ops/1/op"]["message"]
    assert "请使用 target_kind" in errors["/ops/1/kind"]["message"]
    assert mcp_client.get(ROOT + f"/sessions/{session['id']}").json()["revision"] == session["revision"]


def test_apply_changes_create_patch_delete_client_ref_and_staged_instances(mcp_client):
    session = create_session(mcp_client)
    customer_fact = baseline(mcp_client, session)["items"][0]
    order_type = next(t for t in session["draft"]["object_types"] if t["name"] == "order")
    link_type = session["draft"]["link_types"][0]

    # Atomic create: object_type + property (via client_ref) + staged material_object + material_link.
    created = _call(
        mcp_client,
        "apply_changes",
        {
            "session_id": session["id"],
            "ops": [
                {
                    "operation": "create",
                    "target_kind": "object_type",
                    "client_ref": "obj_ticket",
                    "fields": {
                        "name": "fiction_work_order",
                        "display_name": "星港工单",
                        "description": "初始描述",
                    },
                },
                {
                    "operation": "create",
                    "target_kind": "property",
                    "client_ref": "prop_ticket_no",
                    "fields": {
                        "owner_type_id": {"client_ref": "obj_ticket"},
                        "name": "ticket_no",
                        "display_name": "工单号",
                        "value_kind": "string",
                        "identifier": True,
                        "required": True,
                        "unique": True,
                    },
                },
                {
                    "operation": "create",
                    "target_kind": "material_object",
                    "client_ref": "staged_order_1",
                    "fields": {
                        "type_id": order_type["id"],
                        "values": {"order_no": "ORD-MCP-9001"},
                    },
                },
                {
                    "operation": "create",
                    "target_kind": "material_link",
                    "client_ref": "staged_link_1",
                    "fields": {
                        "type_id": link_type["id"],
                        "source_id": {"client_ref": "staged_order_1"},
                        "target_id": customer_fact["target_id"],
                    },
                },
            ],
        },
    )
    assert created["isError"] is False
    sc = created["structuredContent"]
    assert sc["ok"] is True
    assert sc["issues"] == []
    assert len(sc["written"]) == 4
    by_ref = {w["client_ref"]: w["target_id"] for w in sc["written"]}
    obj_id = by_ref["obj_ticket"]
    prop_id = by_ref["prop_ticket_no"]
    staged_order_id = by_ref["staged_order_1"]

    # Staged instance is visible in modeling MCP + list_changes (actor=creator, actor_kind="agent"),
    # and invisible in ask-data /mcp.
    changes = _call(
        mcp_client,
        "list_changes",
        {"session_id": session["id"], "actor_kind": "agent"},
    )["structuredContent"]
    changed_ids = {item["target_id"] for item in changes["items"]}
    assert {obj_id, prop_id, staged_order_id} <= changed_ids
    for item in changes["items"]:
        if item["target_id"] in {obj_id, prop_id, staged_order_id}:
            assert item["actor_id"] == session["created_by"]
            assert item["actor_kind"] == "agent"

    ask_objects = mcp_request(
        mcp_client,
        "tools/call",
        {"name": "search_objects", "arguments": {"q": "ORD-MCP-9001"}},
        headers=_bearer(ASK_TOKEN),
    ).json()["result"]["structuredContent"]
    assert ask_objects["items"] == []

    # Patch modifies only the provided fields; other fields remain intact.
    patched = _call(
        mcp_client,
        "apply_changes",
        {
            "session_id": session["id"],
            "ops": [
                {
                    "operation": "patch",
                    "target_kind": "object_type",
                    "target_id": obj_id,
                    "fields": {"description": "仅更新说明文字"},
                }
            ],
        },
    )
    assert patched["isError"] is False
    assert patched["structuredContent"]["ok"] is True
    el = _call(mcp_client, "get_element", {"session_id": session["id"], "id": obj_id})[
        "structuredContent"
    ]
    assert el["definition"]["name"] == "fiction_work_order"
    assert el["definition"]["display_name"] == "星港工单"
    assert el["definition"]["description"] == "仅更新说明文字"

    # Delete removes property cleanly.
    deleted = _call(
        mcp_client,
        "apply_changes",
        {
            "session_id": session["id"],
            "ops": [{"operation": "delete", "target_kind": "property", "target_id": prop_id}],
        },
    )
    assert deleted["isError"] is False
    assert deleted["structuredContent"]["written"][0]["action"] == "removed"
    missing_after_del = _call(
        mcp_client, "get_element", {"session_id": session["id"], "id": prop_id}
    )
    assert missing_after_del["structuredContent"]["code"] == "element_not_found"


def test_apply_changes_manual_evidence_and_material_evidence(mcp_client):
    session = create_session(mcp_client)
    customer_id = next(o["id"] for o in session["draft"]["object_types"] if o["name"] == "customer")

    mat = mcp_client.post(
        ROOT + "/materials",
        params={"name": "星港工单制度.md"},
        content="工单制度第一行\n紧急工单须在两小时内响应。".encode(),
    ).json()

    # Oral fact with ManualEvidence (even if caller passes a spoofed created_by, platform stamps creator)
    # alongside a definition with MaterialEvidence.
    res = _call(
        mcp_client,
        "apply_changes",
        {
            "session_id": session["id"],
            "ops": [
                {
                    "operation": "create",
                    "target_kind": "material_object",
                    "client_ref": "oral_fact",
                    "fields": {
                        "type_id": customer_id,
                        "values": {"label": "星港北仓口述客户"},
                        "evidence": [
                            {
                                "kind": "manual",
                                "note": "工单 WX-101 已由小岚接单",
                                "created_by": "spoofed-actor-id",
                            }
                        ],
                    },
                },
                {
                    "operation": "create",
                    "target_kind": "object_type",
                    "client_ref": "ev_obj",
                    "fields": {
                        "name": "fiction_dispatch",
                        "display_name": "派工单",
                        "evidence": [
                            {
                                "kind": "material",
                                "material_id": mat["id"],
                                "locator": {"line_start": 2, "line_end": 2},
                                "quote": "紧急工单须在两小时内响应",
                            },
                            {
                                "kind": "manual",
                                "note": "用户口述补充：派工单按自然日归档",
                            },
                        ],
                    },
                },
            ],
        },
    )
    assert res["isError"] is False
    sc = res["structuredContent"]
    assert sc["ok"] is True
    by_ref = {w["client_ref"]: w["target_id"] for w in sc["written"]}

    fact_el = _call(
        mcp_client,
        "get_element",
        {"session_id": session["id"], "id": by_ref["oral_fact"], "include_evidence": True},
    )["structuredContent"]
    assert len(fact_el["definition"]["evidence"]) == 1
    ev = fact_el["definition"]["evidence"][0]
    assert ev["kind"] == "manual"
    assert ev["note"] == "工单 WX-101 已由小岚接单"
    assert ev["created_by"] == session["created_by"]
    assert ev["created_at"]

    obj_el = _call(
        mcp_client,
        "get_element",
        {"session_id": session["id"], "id": by_ref["ev_obj"], "include_evidence": True},
    )["structuredContent"]
    evs = obj_el["definition"]["evidence"]
    assert [e["kind"] for e in evs] == ["material", "manual"]
    assert evs[0]["material_sha256"] == mat["sha256"]
    assert evs[1]["created_by"] == session["created_by"]

    # Another user's manual evidence cannot be removed via MCP apply_changes (business error isError=False).
    other_user = str(uuid4())
    with mcp_client.app.state.session_factory() as db:
        db.add(
            UserRecord(
                id=other_user,
                username="fiction_other_editor",
                display_name="另一编辑",
                email="other@fiction.invalid",
            )
        )
        db.flush()
        db.add(WorkspaceMemberRecord(workspace_id=WID, user_id=other_user, role="member"))
        rec = db.get(ModelingSessionRecord, session["id"])
        rec.created_by = other_user
        db.commit()

    tamper = _call(
        mcp_client,
        "apply_changes",
        {
            "session_id": session["id"],
            "ops": [
                {
                    "operation": "patch",
                    "target_kind": "material_object",
                    "target_id": by_ref["oral_fact"],
                    "fields": {"evidence": []},
                }
            ],
        },
    )
    assert tamper["isError"] is False
    tsc = tamper["structuredContent"]
    assert tsc["ok"] is False
    assert tsc["code"] == "manual_evidence_immutable"
    assert tsc["errors"][0]["path"] == "/ops/0/fields/evidence"


def test_apply_changes_structural_rejection_completeness_issues_and_auth(mcp_client):
    session = create_session(mcp_client)
    before_rev = session["revision"]
    customer_name = session["draft"]["object_types"][0]["name"]

    conn_id = _seed_tables(
        mcp_client,
        "星港只读源",
        "mysql",
        "fiction_biz",
        [
            {
                "name": "biz_orders",
                "kind": "table",
                "comment": "虚构订单表",
                "primary_key": [],
                "columns": [
                    {"name": "order_code", "type": "VARCHAR(64)", "nullable": False, "comment": "订单号"},
                    {"name": "amount", "type": "DECIMAL(12,2)", "nullable": True, "comment": "金额"},
                ],
            }
        ],
        schemas=["fiction_biz"],
    )

    # 1. Structural rejections: all return isError=False, ok=False, non-empty field path, no partial writes.
    structural_cases = [
        (
            [
                {
                    "operation": "create",
                    "target_kind": "object_type",
                    "client_ref": "dup_ref",
                    "fields": {"name": "fiction_a"},
                },
                {
                    "operation": "create",
                    "target_kind": "object_type",
                    "client_ref": "dup_ref",
                    "fields": {"name": "fiction_b"},
                },
            ],
            "client_ref_duplicate",
            "/ops/1/client_ref",
        ),
        (
            [{"operation": "create", "target_kind": "object_type"}],
            "operation_shape",
            "/ops/0/fields",
        ),
        (
            [{"operation": "patch", "target_kind": "object_type", "fields": {"description": "x"}}],
            "operation_shape",
            "/ops/0/target_id",
        ),
        (
            [
                {
                    "operation": "delete",
                    "target_kind": "object_type",
                    "target_id": session["draft"]["object_types"][0]["id"],
                    "fields": {"description": "nope"},
                }
            ],
            "operation_shape",
            "/ops/0/fields",
        ),
        (
            [
                {
                    "operation": "create",
                    "target_kind": "property",
                    "fields": {
                        "owner_type_id": str(uuid4()),
                        "name": "ghost_prop",
                        "value_kind": "string",
                    },
                }
            ],
            "reference_unknown",
            "/ops/0/fields",
        ),
        (
            [
                {
                    "operation": "create",
                    "target_kind": "property",
                    "fields": {
                        "owner_type_id": {"client_ref": "nonexistent_ref"},
                        "name": "ghost_prop_2",
                        "value_kind": "string",
                    },
                }
            ],
            "client_ref_unknown",
            "/ops/0/fields",
        ),
        # Atomic rollback: valid op + duplicate-name op must reject completely and point to op 1.
        (
            [
                {
                    "operation": "create",
                    "target_kind": "object_type",
                    "client_ref": "valid_before_fail",
                    "fields": {"name": "fiction_should_rollback"},
                },
                {
                    "operation": "create",
                    "target_kind": "object_type",
                    "fields": {"name": customer_name},
                },
            ],
            "validation_failed",
            "/ops/1/fields",
        ),
        # Unsafe SQL rejected at op 0.
        (
            [
                {
                    "operation": "create",
                    "target_kind": "dataset",
                    "fields": {
                        "name": "fiction_unsafe_sql",
                        "source_kind": "query",
                        "connection_id": conn_id,
                        "query_sql": "DELETE FROM fiction_biz.biz_orders",
                    },
                }
            ],
            "sql_not_read_only",
            "/ops/0/fields",
        ),
        # Unauthorized system schema rejected at op 0.
        (
            [
                {
                    "operation": "create",
                    "target_kind": "dataset",
                    "fields": {
                        "name": "fiction_sys_tbl",
                        "source_kind": "table",
                        "connection_id": conn_id,
                        "schema_name": "mysql",
                        "table_name": "user",
                    },
                }
            ],
            "source_not_registered",
            "/ops/0/fields",
        ),
    ]
    for ops, expected_code, expected_path in structural_cases:
        res = _call(mcp_client, "apply_changes", {"session_id": session["id"], "ops": ops})
        assert res["isError"] is False, (expected_code, res)
        sc = res["structuredContent"]
        assert sc["ok"] is False
        assert sc["code"] == expected_code
        assert sc["errors"][0]["path"] == expected_path

    # Verify zero partial writes occurred across all rejections.
    current = mcp_client.get(ROOT + f"/sessions/{session['id']}").json()
    assert current["revision"] == before_rev
    assert all(
        o["name"] != "fiction_should_rollback" for o in current["draft"]["object_types"]
    )

    # 2. Completeness issues: allowed on write, returned in issues (missing logical key + unbound prop).
    incomplete = _call(
        mcp_client,
        "apply_changes",
        {
            "session_id": session["id"],
            "ops": [
                {
                    "operation": "create",
                    "target_kind": "object_type",
                    "client_ref": "inc_obj",
                    "fields": {"name": "fiction_incomplete", "display_name": "待补全实体"},
                },
                {
                    "operation": "create",
                    "target_kind": "property",
                    "client_ref": "inc_prop",
                    "fields": {
                        "owner_type_id": {"client_ref": "inc_obj"},
                        "name": "unbound_col",
                        "display_name": "未绑定属性",
                        "value_kind": "string",
                    },
                },
                {
                    "operation": "create",
                    "target_kind": "dataset",
                    "client_ref": "inc_ds",
                    "fields": {
                        "name": "biz_orders",
                        "display_name": "订单表数据集",
                        "source_kind": "table",
                        "connection_id": conn_id,
                        "schema_name": "fiction_biz",
                        "table_name": "biz_orders",
                        "dialect": "mysql",
                    },
                },
                {
                    "operation": "create",
                    "target_kind": "mapping",
                    "client_ref": "inc_map",
                    "fields": {
                        "type_id": {"client_ref": "inc_obj"},
                        "binding_mode": "independent",
                        "sources": [
                            {
                                "id": "main",
                                "dataset_id": {"client_ref": "inc_ds"},
                                "key_columns": [],
                            }
                        ],
                        "fields": {},
                    },
                },
            ],
        },
    )
    assert incomplete["isError"] is False
    isc = incomplete["structuredContent"]
    assert isc["ok"] is True
    issue_codes = {i["code"] for i in isc["issues"]}
    assert {"LOGICAL_KEY_MISSING", "PROPERTY_UNBOUND"} <= issue_codes

    # 3. Viewer session -> auth failure returns isError=True.
    viewer_session = create_session(mcp_client)
    viewer_id = str(uuid4())
    with mcp_client.app.state.session_factory() as db:
        db.add(
            UserRecord(
                id=viewer_id,
                username="fiction_write_viewer",
                display_name="虚构只读写测试",
                email="write-viewer@fiction.invalid",
            )
        )
        db.flush()
        db.add(WorkspaceMemberRecord(workspace_id=WID, user_id=viewer_id, role="viewer"))
        rec = db.get(ModelingSessionRecord, viewer_session["id"])
        rec.created_by = viewer_id
        db.commit()
    denied = _call(
        mcp_client,
        "apply_changes",
        {
            "session_id": viewer_session["id"],
            "ops": [
                {
                    "operation": "create",
                    "target_kind": "object_type",
                    "fields": {"name": "fiction_denied"},
                }
            ],
        },
    )
    assert denied["isError"] is True
    assert denied["structuredContent"]["code"] == "workspace_edit_required"


# --- Write Tool 2: add_objects_from_tables ----------------------------------


def test_add_objects_from_tables_full_expansion_rules_and_followup_link(mcp_client):
    session = create_session(mcp_client)
    _seed_tables(
        mcp_client,
        "星港零售库",
        "doris",
        "dw_retail",
        [
            {
                "name": "dim_store",
                "kind": "table",
                "comment": "门店主档，含状态与生鲜标记",
                "primary_key": ["store_id"],
                "columns": [
                    {"name": "store_id", "type": "BIGINT", "nullable": False, "comment": "门店编号"},
                    {"name": "store_name", "type": "VARCHAR(128)", "nullable": False, "comment": "门店名称"},
                    {"name": "status", "type": "VARCHAR(32)", "nullable": False, "comment": "门店状态：营业/装修/闭店"},
                    {"name": "is_fresh", "type": "TINYINT", "nullable": False, "comment": "是否生鲜：1 是 0 否"},
                    {"name": "tier_code", "type": "INT", "nullable": True, "comment": "门店等级：1/2/3"},
                    {"name": "member_note", "type": "VARCHAR(255)", "nullable": True, "comment": "会员备注，散客为空"},
                    {"name": "etl_loaded_at", "type": "DATETIMEV2(0)", "nullable": False, "comment": "同步时间"},
                ],
            },
            {
                "name": "dwd_inventory_snap",
                "kind": "table",
                "comment": "门店日终库存快照",
                "primary_key": ["stat_dt", "inv_id"],
                "columns": [
                    {"name": "stat_dt", "type": "DATEV2", "nullable": False, "comment": "快照日期"},
                    {"name": "inv_id", "type": "BIGINT", "nullable": False, "comment": "库存记录编号"},
                    {"name": "store_id", "type": "BIGINT", "nullable": False, "comment": "归属门店编号"},
                    {"name": "qty", "type": "DECIMALV3(18,2)", "nullable": False, "comment": "可用库存量"},
                ],
            },
            {
                "name": "olap_region_shop",
                "kind": "table",
                "comment": "无DDL主键区域分店表",
                "primary_key": [],
                "columns": [
                    {"name": "region_code", "type": "STRING", "nullable": False, "comment": "大区编码"},
                    {"name": "shop_no", "type": "STRING", "nullable": False, "comment": "分店序号"},
                    {"name": "shop_status", "type": "VARCHAR(32)", "nullable": True, "comment": "分店状态：营业/装修/闭店"},
                ],
            },
            {
                "name": "olap_unkeyed_event",
                "kind": "table",
                "comment": "无主键待确认事件表",
                "primary_key": [],
                "columns": [
                    {"name": "evt_code", "type": "STRING", "nullable": True, "comment": "事件码"},
                    {"name": "evt_msg", "type": "STRING", "nullable": True, "comment": "事件消息"},
                ],
            },
        ],
    )

    res = _call(
        mcp_client,
        "add_objects_from_tables",
        {
            "session_id": session["id"],
            "objects": [
                {
                    "table": "dw_retail.dim_store",
                    "name": "retail_store",
                    "display_name": "零售门店",
                    "title_property": "store_name",
                    "exclude_columns": ["etl_loaded_at"],
                    "boolean_columns": ["is_fresh"],
                    "properties": {
                        "member_note": {"name": "member_remark", "display_name": "会员补充说明"},
                    },
                    "evidence": [{"kind": "manual", "note": "用户口述确认：门店主档按 store_id 唯一"}],
                },
                {
                    "table": "dw_retail.dwd_inventory_snap",
                    "name": "daily_inventory",
                    "display_name": "日终库存",
                    "snapshot_date_column": "stat_dt",
                },
                {
                    "table": "dw_retail.olap_region_shop",
                    "name": "region_shop",
                    "display_name": "区域分店",
                    "key_columns": ["region_code", "shop_no"],
                },
                {
                    "table": "dw_retail.olap_unkeyed_event",
                    "name": "unkeyed_event",
                    "display_name": "待定事件",
                },
            ],
            "value_types": [
                {
                    "name": "store_status_vt",
                    "display_name": "门店经营状态",
                    "columns": ["retail_store.status", "olap_region_shop.shop_status"],
                },
                {
                    "name": "store_tier_vt",
                    "columns": [{"object": "retail_store", "column": "tier_code"}],
                },
            ],
        },
    )
    assert res["isError"] is False
    sc = res["structuredContent"]
    assert sc["ok"] is True
    assert sc["summary"] == {
        "object_types": 4,
        "properties": 6 + 3 + 3 + 2,
        "value_types": 2,
        "rules": 2,
        "datasets": 4,
        "mappings": 4,
    }
    assert len(sc["objects"]) == 4
    assert len(sc["value_types"]) == 2

    objs = {o["name"]: o for o in sc["objects"]}
    vts = {v["name"]: v for v in sc["value_types"]}

    # 1. Standard table expansion + comment splitting + boolean_columns + exclude_columns + override + value_type + manual evidence.
    store = objs["retail_store"]
    assert store["key_columns"] == ["store_id"]
    assert store["title_property_id"] == store["properties"]["store_name"]["property_id"]
    assert "etl_loaded_at" not in store["properties"]
    assert store["properties"]["store_id"]["identifier"] is True
    assert store["properties"]["is_fresh"]["value_kind"] == "boolean"
    assert store["properties"]["status"]["value_type_id"] == vts["store_status_vt"]["value_type_id"]
    assert store["properties"]["tier_code"]["value_type_id"] == vts["store_tier_vt"]["value_type_id"]
    assert store["properties"]["member_note"]["name"] == "member_remark"

    # Verify persisted properties and value type rules via get_element.
    store_el = _call(
        mcp_client,
        "get_element",
        {"session_id": session["id"], "id": store["object_type_id"], "include_evidence": True},
    )["structuredContent"]["definition"]
    assert store_el["title_property_id"] == store["title_property_id"]
    assert store_el["evidence"][0]["kind"] == "manual"
    assert store_el["evidence"][0]["created_by"] == session["created_by"]

    # Covered comment tail is stripped on boolean_columns and value_type columns, kept on open comment.
    is_fresh_el = _call(
        mcp_client,
        "get_element",
        {"session_id": session["id"], "id": store["properties"]["is_fresh"]["property_id"]},
    )["structuredContent"]["definition"]
    assert is_fresh_el["display_name"] == "是否生鲜"
    assert is_fresh_el["description"] == ""
    assert is_fresh_el["value_kind"] == "boolean"

    member_el = _call(
        mcp_client,
        "get_element",
        {"session_id": session["id"], "id": store["properties"]["member_note"]["property_id"]},
    )["structuredContent"]["definition"]
    assert member_el["name"] == "member_remark"
    assert member_el["display_name"] == "会员补充说明"
    assert member_el["description"] == "散客为空"

    status_rule = _call(
        mcp_client,
        "get_element",
        {"session_id": session["id"], "id": vts["store_status_vt"]["rule_id"]},
    )["structuredContent"]["definition"]
    assert status_rule["expression"] == "store_status_vt IN ('营业', '装修', '闭店')"
    tier_rule = _call(
        mcp_client,
        "get_element",
        {"session_id": session["id"], "id": vts["store_tier_vt"]["rule_id"]},
    )["structuredContent"]["definition"]
    assert tier_rule["expression"] == "store_tier_vt IN (1, 2, 3)"

    # 2. Snapshot table: stat_dt on dataset, excluded from properties, inv_id is single unique key.
    inv = objs["daily_inventory"]
    assert inv["snapshot_date_column"] == "stat_dt"
    assert inv["key_columns"] == ["inv_id"]
    assert "stat_dt" not in inv["properties"]
    inv_ds = _call(
        mcp_client, "get_element", {"session_id": session["id"], "id": inv["dataset_id"]}
    )["structuredContent"]["definition"]
    assert inv_ds["snapshot_date_column"] == "stat_dt"

    # 3. OLAP table with explicit composite key_columns: both identifier=True, unique=False.
    shop = objs["region_shop"]
    assert shop["key_columns"] == ["region_code", "shop_no"]
    assert shop["properties"]["shop_status"]["value_type_id"] == vts["store_status_vt"]["value_type_id"]
    rc_prop = _call(
        mcp_client,
        "get_element",
        {"session_id": session["id"], "id": shop["properties"]["region_code"]["property_id"]},
    )["structuredContent"]["definition"]
    assert rc_prop["identifier"] is True
    assert rc_prop["required"] is True
    assert rc_prop["unique"] is False

    # 4. OLAP table with NO DDL PK and omitted key_columns -> succeeds with LOGICAL_KEY_MISSING issue!
    unkeyed = objs["unkeyed_event"]
    assert unkeyed["key_columns"] == []
    assert any(
        i["code"] == "LOGICAL_KEY_MISSING" and i["target_id"] == unkeyed["object_type_id"]
        for i in sc["issues"]
    )
    # The other 3 keyed objects have zero completeness issues.
    keyed_ids = {store["object_type_id"], inv["object_type_id"], shop["object_type_id"]}
    assert all(i["target_id"] not in keyed_ids for i in sc["issues"])

    # 5. Returned property UUIDs work directly in a follow-up apply_changes call (create link_type).
    link_res = _call(
        mcp_client,
        "apply_changes",
        {
            "session_id": session["id"],
            "ops": [
                {
                    "operation": "create",
                    "target_kind": "link_type",
                    "fields": {
                        "name": "inventory_of_store",
                        "display_name": "所属门店",
                        "source_type_id": inv["object_type_id"],
                        "target_type_id": store["object_type_id"],
                        "multiplicity": "many_to_one",
                        "data_join": {
                            "kind": "direct",
                            "source_property_ids": [inv["properties"]["store_id"]["property_id"]],
                            "target_property_ids": [store["properties"]["store_id"]["property_id"]],
                        },
                    },
                }
            ],
        },
    )
    assert link_res["isError"] is False
    assert link_res["structuredContent"]["ok"] is True
    assert link_res["structuredContent"]["issues"] == []

    # 6. Second add_objects_from_tables referencing an already-mapped table reuses its dataset and
    # supports reusing an existing value_type_id on a column override.
    reuse_res = _call(
        mcp_client,
        "add_objects_from_tables",
        {
            "session_id": session["id"],
            "objects": [
                {
                    "table": "dw_retail.dim_store",
                    "name": "retail_store_view",
                    "exclude_columns": ["etl_loaded_at"],
                    "properties": {
                        "status": {"value_type_id": vts["store_status_vt"]["value_type_id"]},
                    },
                }
            ],
        },
    )
    assert reuse_res["isError"] is False
    rsc = reuse_res["structuredContent"]
    assert rsc["ok"] is True
    assert rsc["summary"]["datasets"] == 0  # reused existing dim_store dataset
    assert rsc["objects"][0]["dataset_id"] == store["dataset_id"]
    assert rsc["objects"][0]["properties"]["status"]["value_type_id"] == vts["store_status_vt"]["value_type_id"]


def test_add_objects_from_tables_structural_rejections(mcp_client):
    session = create_session(mcp_client)
    before_rev = session["revision"]

    _seed_tables(
        mcp_client,
        "星港库A",
        "doris",
        "dw_alpha",
        [
            {
                "name": "shared_tbl",
                "kind": "table",
                "comment": "同名表A",
                "primary_key": ["id"],
                "columns": [
                    {"name": "id", "type": "BIGINT", "nullable": False, "comment": "主键"},
                    {"name": "flag_bool", "type": "BOOLEAN", "nullable": False, "comment": "布尔列"},
                    {"name": "num_enum", "type": "INT", "nullable": True, "comment": "状态：1-正常/2-停用"},
                    {"name": "text_col", "type": "VARCHAR(64)", "nullable": True, "comment": "纯说明文本"},
                ],
            }
        ],
    )
    _seed_tables(
        mcp_client,
        "星港库B",
        "doris",
        "dw_beta",
        [
            {
                "name": "shared_tbl",
                "kind": "table",
                "comment": "同名表B",
                "primary_key": ["id"],
                "columns": [
                    {"name": "id", "type": "BIGINT", "nullable": False, "comment": "主键"},
                ],
            }
        ],
    )

    cases = [
        # Missing table.
        (
            {"objects": [{"table": "no_such_table", "name": "fiction_missing"}]},
            "table_not_found",
            "/objects/0/table",
        ),
        # Ambiguous bare table name across two schemas.
        (
            {"objects": [{"table": "shared_tbl", "name": "fiction_ambig"}]},
            "table_ambiguous",
            "/objects/0/table",
        ),
        # Excluding PK column.
        (
            {
                "objects": [
                    {
                        "table": "dw_alpha.shared_tbl",
                        "name": "fiction_excl_pk",
                        "exclude_columns": ["id"],
                    }
                ]
            },
            "key_column_excluded",
            "/objects/0/exclude_columns",
        ),
        # Invalid snapshot_date_column physical type (BOOLEAN).
        (
            {
                "objects": [
                    {
                        "table": "dw_alpha.shared_tbl",
                        "name": "fiction_bad_snap",
                        "snapshot_date_column": "flag_bool",
                    }
                ]
            },
            "invalid_snapshot_column",
            "/objects/0/snapshot_date_column",
        ),
        # Unknown title_property.
        (
            {
                "objects": [
                    {
                        "table": "dw_alpha.shared_tbl",
                        "name": "fiction_bad_title",
                        "title_property": "not_a_col",
                    }
                ]
            },
            "title_property_not_found",
            "/objects/0/title_property",
        ),
        # Numeric value_type with non-numeric comment enum.
        (
            {
                "objects": [{"table": "dw_alpha.shared_tbl", "name": "fiction_num_vt"}],
                "value_types": [
                    {"name": "bad_num_vt", "columns": ["fiction_num_vt.num_enum"]}
                ],
            },
            "value_type_values_invalid",
            "/value_types/0/values",
        ),
        # Value type referencing columns of different base value kinds.
        (
            {
                "objects": [{"table": "dw_alpha.shared_tbl", "name": "fiction_mix_vt"}],
                "value_types": [
                    {
                        "name": "mixed_vt",
                        "columns": ["fiction_mix_vt.num_enum", "fiction_mix_vt.text_col"],
                        "values": ["1", "2"],
                    }
                ],
            },
            "value_type_kind_mismatch",
            "/value_types/0/columns",
        ),
        # Shared namespace collision between object_type and value_type.
        (
            {
                "objects": [{"table": "dw_alpha.shared_tbl", "name": "same_ident"}],
                "value_types": [
                    {
                        "name": "Same_Ident",
                        "columns": ["same_ident.text_col"],
                        "values": ["A", "B"],
                    }
                ],
            },
            "type_name_duplicate",
            "/value_types/0/name",
        ),
    ]

    for payload, expected_code, expected_path in cases:
        res = _call(
            mcp_client,
            "add_objects_from_tables",
            {"session_id": session["id"], **payload},
        )
        assert res["isError"] is False, (expected_code, res)
        sc = res["structuredContent"]
        assert sc["ok"] is False
        assert sc["code"] == expected_code
        assert sc["errors"][0]["path"] == expected_path

    current = mcp_client.get(ROOT + f"/sessions/{session['id']}").json()
    assert current["revision"] == before_rev


def test_material_evidence_missing_fields_returns_business_error_not_500(mcp_client):
    session = create_session(mcp_client)
    mat = mcp_client.post(
        ROOT + "/materials",
        params={"name": "星港校验材料.md"},
        content="第一行正文\n第二行正文".encode(),
    ).json()
    _seed_tables(
        mcp_client,
        "星港证据校验仓",
        "doris",
        "dw_ev",
        [
            {
                "name": "dim_ev_case",
                "kind": "table",
                "comment": "证据校验表",
                "primary_key": ["id"],
                "columns": [
                    {"name": "id", "type": "BIGINT", "nullable": False, "comment": "主键"},
                    {"name": "status", "type": "VARCHAR(32)", "nullable": True, "comment": "状态：A/B"},
                ],
            }
        ],
    )

    # 1. apply_changes: missing locator, missing material_id, missing line_end -> isError=False + field path.
    apply_cases = [
        (
            {"kind": "material", "material_id": mat["id"]},
            "evidence/0/locator",
        ),
        (
            {"kind": "material", "locator": {"line_start": 1, "line_end": 1}},
            "evidence/0/material_id",
        ),
        (
            {"kind": "material", "material_id": mat["id"], "locator": {"line_start": 1}},
            "evidence/0/locator/line_end",
        ),
    ]
    for bad_ev, expected_path_suffix in apply_cases:
        res = _call(
            mcp_client,
            "apply_changes",
            {
                "session_id": session["id"],
                "ops": [
                    {
                        "operation": "create",
                        "target_kind": "object_type",
                        "fields": {"name": "fiction_bad_ev", "evidence": [bad_ev]},
                    }
                ],
            },
        )
        assert res["isError"] is False, res
        sc = res["structuredContent"]
        assert sc["ok"] is False
        assert sc["errors"][0]["path"].endswith(expected_path_suffix)

    # 2. add_objects_from_tables: missing locator on object evidence and value_type evidence -> isError=False.
    obj_ev_res = _call(
        mcp_client,
        "add_objects_from_tables",
        {
            "session_id": session["id"],
            "objects": [
                {
                    "table": "dw_ev.dim_ev_case",
                    "name": "ev_case_obj",
                    "evidence": [{"kind": "material", "material_id": mat["id"]}],
                }
            ],
        },
    )
    assert obj_ev_res["isError"] is False
    assert obj_ev_res["structuredContent"]["ok"] is False
    assert obj_ev_res["structuredContent"]["errors"][0]["path"].endswith("evidence/0/locator")

    vt_ev_res = _call(
        mcp_client,
        "add_objects_from_tables",
        {
            "session_id": session["id"],
            "objects": [{"table": "dw_ev.dim_ev_case", "name": "ev_case_obj2"}],
            "value_types": [
                {
                    "name": "ev_case_status_vt",
                    "columns": ["ev_case_obj2.status"],
                    "evidence": [{"kind": "material", "material_id": mat["id"]}],
                }
            ],
        },
    )
    assert vt_ev_res["isError"] is False
    assert vt_ev_res["structuredContent"]["ok"] is False
    assert vt_ev_res["structuredContent"]["errors"][0]["path"].endswith("evidence/0/locator")


def test_add_objects_from_tables_boolean_value_domain_normalization(mcp_client):
    session = create_session(mcp_client)
    _seed_tables(
        mcp_client,
        "星港布尔值域仓",
        "doris",
        "dw_bool",
        [
            {
                "name": "dim_feature_flag",
                "kind": "table",
                "comment": "功能开关表",
                "primary_key": ["flag_id"],
                "columns": [
                    {"name": "flag_id", "type": "BIGINT", "nullable": False, "comment": "开关编号"},
                    {"name": "is_enabled", "type": "BOOLEAN", "nullable": False, "comment": "启用：是/否"},
                    {"name": "is_default", "type": "TINYINT", "nullable": False, "comment": "是否默认：1/0"},
                    {"name": "is_legacy", "type": "BOOLEAN", "nullable": False, "comment": "状态：开启/关闭"},
                ],
            }
        ],
    )

    # 1. Unrecognizable boolean enum in comment or explicit values -> rejected at /value_types/0/values.
    bad_comment = _call(
        mcp_client,
        "add_objects_from_tables",
        {
            "session_id": session["id"],
            "objects": [{"table": "dw_bool.dim_feature_flag", "name": "feature_flag_bad"}],
            "value_types": [
                {"name": "legacy_flag_vt", "columns": ["feature_flag_bad.is_legacy"]}
            ],
        },
    )
    assert bad_comment["isError"] is False
    assert bad_comment["structuredContent"]["ok"] is False
    assert bad_comment["structuredContent"]["code"] == "value_type_values_invalid"
    assert bad_comment["structuredContent"]["errors"][0]["path"] == "/value_types/0/values"

    bad_explicit = _call(
        mcp_client,
        "add_objects_from_tables",
        {
            "session_id": session["id"],
            "objects": [{"table": "dw_bool.dim_feature_flag", "name": "feature_flag_bad2"}],
            "value_types": [
                {
                    "name": "legacy_flag_vt2",
                    "columns": ["feature_flag_bad2.is_enabled"],
                    "values": ["开启", "关闭"],
                }
            ],
        },
    )
    assert bad_explicit["isError"] is False
    assert bad_explicit["structuredContent"]["ok"] is False
    assert bad_explicit["structuredContent"]["code"] == "value_type_values_invalid"
    assert bad_explicit["structuredContent"]["errors"][0]["path"] == "/value_types/0/values"

    # 2. Valid boolean comment ("启用：是/否") and boolean_columns with explicit [1, 0]
    # both normalize to [True, False], matching the persisted IN (TRUE, FALSE) rule.
    ok_res = _call(
        mcp_client,
        "add_objects_from_tables",
        {
            "session_id": session["id"],
            "objects": [
                {
                    "table": "dw_bool.dim_feature_flag",
                    "name": "feature_flag",
                    "boolean_columns": ["is_default"],
                }
            ],
            "value_types": [
                {"name": "enabled_bool_vt", "columns": ["feature_flag.is_enabled"]},
                {
                    "name": "default_bool_vt",
                    "columns": ["feature_flag.is_default"],
                    "values": [1, 0],
                },
            ],
        },
    )
    assert ok_res["isError"] is False
    sc = ok_res["structuredContent"]
    assert sc["ok"] is True
    vts = {v["name"]: v for v in sc["value_types"]}
    assert vts["enabled_bool_vt"]["value_kind"] == "boolean"
    assert vts["enabled_bool_vt"]["values"] == [True, False]
    assert vts["default_bool_vt"]["value_kind"] == "boolean"
    assert vts["default_bool_vt"]["values"] == [True, False]

    enabled_rule = _call(
        mcp_client,
        "get_element",
        {"session_id": session["id"], "id": vts["enabled_bool_vt"]["rule_id"]},
    )["structuredContent"]["definition"]
    assert enabled_rule["expression"] == "enabled_bool_vt IN (TRUE, FALSE)"

    default_rule = _call(
        mcp_client,
        "get_element",
        {"session_id": session["id"], "id": vts["default_bool_vt"]["rule_id"]},
    )["structuredContent"]["definition"]
    assert default_rule["expression"] == "default_bool_vt IN (TRUE, FALSE)"


def test_add_objects_from_tables_164_tables_scale(mcp_client):
    import time

    session = create_session(mcp_client)
    tables = []
    object_specs = []
    for i in range(164):
        table_name = f"fct_starport_biz_{i:03d}"
        columns = [
            {"name": "biz_id", "type": "BIGINT", "nullable": False, "comment": "业务编号"},
            {"name": "biz_name", "type": "VARCHAR(128)", "nullable": False, "comment": "业务名称"},
            {"name": "biz_amt", "type": "DECIMALV3(18,2)", "nullable": True, "comment": "业务金额"},
            {"name": "biz_dt", "type": "DATEV2", "nullable": False, "comment": "业务日期"},
            {"name": "created_ts", "type": "DATETIMEV2(0)", "nullable": False, "comment": "创建时间"},
            {"name": "is_active", "type": "BOOLEAN", "nullable": False, "comment": "是否有效"},
            {"name": "region_code", "type": "VARCHAR(32)", "nullable": True, "comment": "大区编码"},
            {"name": "channel_code", "type": "VARCHAR(32)", "nullable": True, "comment": "渠道编码"},
            {"name": "qty", "type": "INT", "nullable": True, "comment": "业务数量"},
            {"name": "remark", "type": "VARCHAR(255)", "nullable": True, "comment": "业务备注"},
        ]
        tables.append(
            {
                "name": table_name,
                "kind": "table",
                "comment": f"虚构星港业务宽表_{i:03d}",
                "primary_key": ["biz_id"],
                "columns": columns,
            }
        )
        object_specs.append(
            {
                "table": f"dw_starport.{table_name}",
                "name": f"starport_entity_{i:03d}",
                "display_name": f"星港实体_{i:03d}",
                "title_property": "biz_name",
            }
        )
    _seed_tables(mcp_client, "星港百表模拟仓", "doris", "dw_starport", tables)

    t0 = time.perf_counter()
    res = _call(
        mcp_client,
        "add_objects_from_tables",
        {"session_id": session["id"], "objects": object_specs},
    )
    elapsed = time.perf_counter() - t0

    assert res["isError"] is False
    sc = res["structuredContent"]
    assert sc["ok"] is True
    assert sc["issues"] == []
    assert sc["summary"] == {
        "object_types": 164,
        "properties": 1640,
        "value_types": 0,
        "rules": 0,
        "datasets": 164,
        "mappings": 164,
    }
    assert len(sc["objects"]) == 164
    expected_cols = {
        "biz_id",
        "biz_name",
        "biz_amt",
        "biz_dt",
        "created_ts",
        "is_active",
        "region_code",
        "channel_code",
        "qty",
        "remark",
    }
    for obj in sc["objects"]:
        assert obj["object_type_id"]
        assert obj["dataset_id"]
        assert obj["mapping_id"]
        assert set(obj["properties"]) == expected_cols
        assert obj["title_property_id"] == obj["properties"]["biz_name"]["property_id"]
    assert elapsed < 20.0, f"164x10 add_objects_from_tables took {elapsed:.2f}s (limit 20s)"
    print(f"\n[benchmark] add_objects_from_tables 164x10 tables (2132 ops): {elapsed:.2f}s")


def test_apply_changes_coupled_ratio_metric_migration_groups_atomically_and_undoes(mcp_client):
    session = create_session(mcp_client)
    conn_id = _seed_tables(
        mcp_client,
        "星港指标仓",
        "doris",
        "dw_metrics",
        [
            {
                "name": "fct_rev_v1",
                "kind": "table",
                "comment": "收入旧表",
                "primary_key": ["rec_id"],
                "columns": [
                    {"name": "rec_id", "type": "BIGINT", "nullable": False, "comment": "主键"},
                    {"name": "net_amt", "type": "DECIMAL(18,2)", "nullable": False, "comment": "净额"},
                    {"name": "gross_amt", "type": "DECIMAL(18,2)", "nullable": False, "comment": "总额"},
                ],
            },
            {
                "name": "fct_rev_v2",
                "kind": "table",
                "comment": "收入新表",
                "primary_key": ["rec_id"],
                "columns": [
                    {"name": "rec_id", "type": "BIGINT", "nullable": False, "comment": "主键"},
                    {"name": "net_amt", "type": "DECIMAL(18,2)", "nullable": False, "comment": "净额"},
                    {"name": "gross_amt", "type": "DECIMAL(18,2)", "nullable": False, "comment": "总额"},
                ],
            },
        ],
    )

    # Create ds1, ds2, numerator/denominator simple metrics on ds1, and ratio metric, then publish.
    setup = _call(
        mcp_client,
        "apply_changes",
        {
            "session_id": session["id"],
            "ops": [
                {
                    "operation": "create",
                    "target_kind": "dataset",
                    "client_ref": "ds_v1",
                    "fields": {
                        "name": "fct_rev_v1",
                        "display_name": "收入旧表",
                        "source_kind": "table",
                        "connection_id": conn_id,
                        "schema_name": "dw_metrics",
                        "table_name": "fct_rev_v1",
                        "dialect": "doris",
                    },
                },
                {
                    "operation": "create",
                    "target_kind": "dataset",
                    "client_ref": "ds_v2",
                    "fields": {
                        "name": "fct_rev_v2",
                        "display_name": "收入新表",
                        "source_kind": "table",
                        "connection_id": conn_id,
                        "schema_name": "dw_metrics",
                        "table_name": "fct_rev_v2",
                        "dialect": "doris",
                    },
                },
                {
                    "operation": "create",
                    "target_kind": "metric",
                    "client_ref": "m_net",
                    "fields": {
                        "kind": "simple",
                        "name": "net_revenue",
                        "display_name": "净收入",
                        "dataset_id": {"client_ref": "ds_v1"},
                        "aggregation": "sum",
                        "measure": {"dataset_id": {"client_ref": "ds_v1"}, "column": "net_amt"},
                    },
                },
                {
                    "operation": "create",
                    "target_kind": "metric",
                    "client_ref": "m_gross",
                    "fields": {
                        "kind": "simple",
                        "name": "gross_revenue",
                        "display_name": "总收入",
                        "dataset_id": {"client_ref": "ds_v1"},
                        "aggregation": "sum",
                        "measure": {"dataset_id": {"client_ref": "ds_v1"}, "column": "gross_amt"},
                    },
                },
                {
                    "operation": "create",
                    "target_kind": "metric",
                    "client_ref": "m_ratio",
                    "fields": {
                        "kind": "ratio",
                        "name": "net_margin_ratio",
                        "display_name": "净利率",
                        "numerator_id": {"client_ref": "m_net"},
                        "denominator_id": {"client_ref": "m_gross"},
                    },
                },
            ],
        },
    )
    assert setup["isError"] is False
    assert setup["structuredContent"]["ok"] is True
    by_ref = {w["client_ref"]: w["target_id"] for w in setup["structuredContent"]["written"]}
    ds1_id, ds2_id = by_ref["ds_v1"], by_ref["ds_v2"]
    num_id, den_id = by_ref["m_net"], by_ref["m_gross"]

    cur_session = mcp_client.get(ROOT + f"/sessions/{session['id']}").json()
    pub_resp = publish(mcp_client, cur_session)
    assert pub_resp.status_code == 200, pub_resp.text
    cur_session = pub_resp.json()["session"]
    unrelated_obj_id = cur_session["draft"]["object_types"][0]["id"]

    # Migrate numerator and denominator together to ds2 alongside an unrelated object patch.
    migrated = _call(
        mcp_client,
        "apply_changes",
        {
            "session_id": cur_session["id"],
            "ops": [
                {
                    "operation": "patch",
                    "target_kind": "metric",
                    "target_id": num_id,
                    "fields": {
                        "dataset_id": ds2_id,
                        "measure": {"dataset_id": ds2_id, "column": "net_amt"},
                    },
                },
                {
                    "operation": "patch",
                    "target_kind": "object_type",
                    "target_id": unrelated_obj_id,
                    "fields": {"description": "独立无关修改"},
                },
                {
                    "operation": "patch",
                    "target_kind": "metric",
                    "target_id": den_id,
                    "fields": {
                        "dataset_id": ds2_id,
                        "measure": {"dataset_id": ds2_id, "column": "gross_amt"},
                    },
                },
            ],
        },
    )
    assert migrated["isError"] is False
    msc = migrated["structuredContent"]
    assert msc["ok"] is True
    assert msc["issues"] == []

    written_by_tid = {w["target_id"]: w for w in msc["written"]}
    assert written_by_tid[num_id]["atomic_group_id"] is not None
    assert written_by_tid[num_id]["atomic_group_id"] == written_by_tid[den_id]["atomic_group_id"]
    assert written_by_tid[unrelated_obj_id]["atomic_group_id"] is None

    # Verify list_changes reports the shared atomic_group_id and mutual dependency.
    changes = _call(mcp_client, "list_changes", {"session_id": cur_session["id"]})[
        "structuredContent"
    ]
    by_tid = {item["target_id"]: item for item in changes["items"]}
    assert by_tid[num_id]["atomic_group_id"] == by_tid[den_id]["atomic_group_id"]
    assert by_tid[den_id]["undo_event_id"] in by_tid[num_id]["dependent_event_ids"]
    assert by_tid[num_id]["undo_event_id"] in by_tid[den_id]["dependent_event_ids"]

    # Undoing numerator cascades to denominator and succeeds; unrelated edit remains intact.
    undo_resp = mcp_client.post(
        ROOT
        + f"/sessions/{cur_session['id']}/unpublished-changes/{by_tid[num_id]['undo_event_id']}/undo"
    )
    assert undo_resp.status_code == 200, undo_resp.text
    undo_body = undo_resp.json()
    undone_ids = {t["target_id"] for t in undo_body["undone_targets"]}
    assert undone_ids == {num_id, den_id}

    num_after = _call(
        mcp_client, "get_element", {"session_id": cur_session["id"], "id": num_id}
    )["structuredContent"]["definition"]
    den_after = _call(
        mcp_client, "get_element", {"session_id": cur_session["id"], "id": den_id}
    )["structuredContent"]["definition"]
    obj_after = _call(
        mcp_client, "get_element", {"session_id": cur_session["id"], "id": unrelated_obj_id}
    )["structuredContent"]["definition"]
    assert num_after["dataset_id"] == ds1_id
    assert den_after["dataset_id"] == ds1_id
    assert obj_after["description"] == "独立无关修改"


def test_apply_changes_diagnostics_point_to_op_index_including_batch_snapshot_column(mcp_client):
    session = create_session(mcp_client)
    order_id = next(o["id"] for o in session["draft"]["object_types"] if o["name"] == "order")
    conn_id = _seed_tables(
        mcp_client,
        "星港快照仓",
        "doris",
        "dw_snap",
        [
            {
                "name": "dim_store_snap",
                "kind": "table",
                "comment": "门店快照表",
                "primary_key": ["store_id", "ds"],
                "columns": [
                    {"name": "store_id", "type": "VARCHAR(32)", "nullable": False, "comment": "门店号"},
                    {"name": "ds", "type": "DATE", "nullable": False, "comment": "快照日期"},
                    {"name": "amount", "type": "DECIMAL(12,2)", "nullable": True, "comment": "金额"},
                ],
            }
        ],
    )

    # 1. Per-op element validation error at op index 3 carries /ops/3/fields/expression.
    rule_res = _call(
        mcp_client,
        "apply_changes",
        {
            "session_id": session["id"],
            "ops": [
                {"operation": "create", "target_kind": "object_type", "fields": {"name": "fiction_ok_0"}},
                {"operation": "create", "target_kind": "object_type", "fields": {"name": "fiction_ok_1"}},
                {"operation": "create", "target_kind": "object_type", "fields": {"name": "fiction_ok_2"}},
                {
                    "operation": "create",
                    "target_kind": "rule",
                    "fields": {
                        "name": "fiction_bad_rule",
                        "owner_kind": "object_type",
                        "owner_id": order_id,
                        "rule_kind": "constraint",
                        "expression": "",
                    },
                },
            ],
        },
    )
    assert rule_res["isError"] is False
    assert rule_res["structuredContent"]["ok"] is False
    assert rule_res["structuredContent"]["errors"][0]["path"] == "/ops/3/fields/expression"

    # 2. Whole-batch synced-table snapshot column check locates failing op index 2.
    snap_res = _call(
        mcp_client,
        "apply_changes",
        {
            "session_id": session["id"],
            "ops": [
                {
                    "operation": "create",
                    "target_kind": "dataset",
                    "fields": {
                        "name": "ds_ok_snap_0",
                        "source_kind": "table",
                        "connection_id": conn_id,
                        "schema_name": "dw_snap",
                        "table_name": "dim_store_snap",
                        "snapshot_date_column": "ds",
                    },
                },
                {
                    "operation": "create",
                    "target_kind": "object_type",
                    "fields": {"name": "fiction_snap_obj"},
                },
                {
                    "operation": "create",
                    "target_kind": "dataset",
                    "fields": {
                        "name": "ds_bad_snap_2",
                        "source_kind": "table",
                        "connection_id": conn_id,
                        "schema_name": "dw_snap",
                        "table_name": "dim_store_snap",
                        "snapshot_date_column": "amount",
                    },
                },
            ],
        },
    )
    assert snap_res["isError"] is False
    ssc = snap_res["structuredContent"]
    assert ssc["ok"] is False
    assert ssc["code"] == "column_not_found"
    assert ssc["errors"][0]["path"] == "/ops/2/fields/snapshot_date_column"

    # 3. Nested container error uses JSON Pointer segments with op index (no bracket notation).
    filter_res = _call(
        mcp_client,
        "apply_changes",
        {
            "session_id": session["id"],
            "ops": [
                {"operation": "create", "target_kind": "object_type", "fields": {"name": "fiction_ok_first"}},
                {
                    "operation": "create",
                    "target_kind": "metric",
                    "fields": {
                        "name": "fiction_bad_filter",
                        "kind": "simple",
                        "dataset_id": session["draft"]["datasets"][0]["id"],
                        "aggregation": "count",
                        "filters": [{"column": None, "operator": "eq", "values": ["a"]}],
                    },
                },
            ],
        },
    )
    assert filter_res["isError"] is False
    assert filter_res["structuredContent"]["errors"][0]["path"] == "/ops/1/fields/filters/0/column"


def test_add_objects_from_tables_diagnostics_include_object_and_value_type_index(mcp_client):
    session = create_session(mcp_client)
    mat = mcp_client.post(
        ROOT + "/materials",
        params={"name": "星港多表材料.md"},
        content="第一行正文\n第二行正文\n第三行正文".encode(),
    ).json()
    _seed_tables(
        mcp_client,
        "星港多表仓",
        "doris",
        "dw_idx",
        [
            {
                "name": f"dim_item_{i}",
                "kind": "table",
                "comment": f"表{i}",
                "primary_key": ["id"],
                "columns": [
                    {"name": "id", "type": "BIGINT", "nullable": False, "comment": "主键"},
                    {"name": "status", "type": "VARCHAR(32)", "nullable": True, "comment": "状态：A/B"},
                ],
            }
            for i in range(3)
        ],
    )

    # Object index 2 missing evidence locator -> /objects/2/evidence/0/locator.
    bad_obj_ev = _call(
        mcp_client,
        "add_objects_from_tables",
        {
            "session_id": session["id"],
            "objects": [
                {"table": "dw_idx.dim_item_0", "name": "idx_obj_0"},
                {"table": "dw_idx.dim_item_1", "name": "idx_obj_1"},
                {
                    "table": "dw_idx.dim_item_2",
                    "name": "idx_obj_2",
                    "evidence": [{"kind": "material", "material_id": mat["id"]}],
                },
            ],
        },
    )
    assert bad_obj_ev["isError"] is False
    assert bad_obj_ev["structuredContent"]["errors"][0]["path"] == "/objects/2/evidence/0/locator"

    # Extra field inside material evidence locator omits pydantic union discriminator 'material'.
    bad_locator_field = _call(
        mcp_client,
        "add_objects_from_tables",
        {
            "session_id": session["id"],
            "objects": [
                {"table": "dw_idx.dim_item_0", "name": "idx_obj_a"},
                {
                    "table": "dw_idx.dim_item_1",
                    "name": "idx_obj_b",
                    "evidence": [
                        {
                            "kind": "material",
                            "material_id": mat["id"],
                            "locator": {"line_start": 1, "line_end": 1, "quote_text": "第一行正文"},
                        }
                    ],
                },
            ],
        },
    )
    assert bad_locator_field["isError"] is False
    bad_path = bad_locator_field["structuredContent"]["errors"][0]["path"]
    assert bad_path == "/objects/1/evidence/0/locator/quote_text"
    assert "/material/" not in bad_path

    # Existing object name collision at objects[2] points to /objects/2.
    existing_name = session["draft"]["object_types"][0]["name"]
    dup_obj = _call(
        mcp_client,
        "add_objects_from_tables",
        {
            "session_id": session["id"],
            "objects": [
                {"table": "dw_idx.dim_item_0", "name": "idx_dup_0"},
                {"table": "dw_idx.dim_item_1", "name": "idx_dup_1"},
                {"table": "dw_idx.dim_item_2", "name": existing_name},
            ],
        },
    )
    assert dup_obj["isError"] is False
    assert dup_obj["structuredContent"]["errors"][0]["path"] == "/objects/2"

    # Value type index 1 bad evidence -> /value_types/1/evidence/0/locator.
    bad_vt_ev = _call(
        mcp_client,
        "add_objects_from_tables",
        {
            "session_id": session["id"],
            "objects": [
                {"table": "dw_idx.dim_item_0", "name": "idx_vt_obj_0"},
                {"table": "dw_idx.dim_item_1", "name": "idx_vt_obj_1"},
            ],
            "value_types": [
                {"name": "idx_vt_0", "columns": ["idx_vt_obj_0.status"]},
                {
                    "name": "idx_vt_1",
                    "columns": ["idx_vt_obj_1.status"],
                    "evidence": [{"kind": "material", "material_id": mat["id"]}],
                },
            ],
        },
    )
    assert bad_vt_ev["isError"] is False
    assert bad_vt_ev["structuredContent"]["errors"][0]["path"] == "/value_types/1/evidence/0/locator"


def test_apply_changes_metric_errors_validate_only_declared_kind_without_pydantic_internals(
    mcp_client,
):
    session = create_session(mcp_client)
    ds_id = session["draft"]["datasets"][0]["id"]

    # 1. Missing or invalid kind -> single error listing all legal kinds.
    for fields in (
        {"name": "fiction_missing_kind", "dataset_id": ds_id},
        {"name": "fiction_illegal_kind", "kind": "derived", "dataset_id": ds_id},
    ):
        res = _call(
            mcp_client,
            "apply_changes",
            {
                "session_id": session["id"],
                "ops": [
                    {"operation": "create", "target_kind": "object_type", "fields": {"name": "fiction_pad"}},
                    {"operation": "create", "target_kind": "metric", "fields": fields},
                ],
            },
        )
        assert res["isError"] is False
        sc = res["structuredContent"]
        assert sc["ok"] is False
        assert len(sc["errors"]) == 1
        assert sc["errors"][0]["path"] == "/ops/1/fields/kind"
        for legal in ("simple", "ratio", "expression"):
            assert legal in sc["errors"][0]["message"]

    # 2. Declared kind validates only that branch; zero pydantic internal names in paths.
    per_kind_cases = [
        (
            {
                "name": "fiction_bad_simple",
                "kind": "simple",
                "dataset_id": ds_id,
                "aggregation": "sum",
                "measure_property_id": str(uuid4()),
            },
            {"/ops/1/fields/measure_property_id"},
            {"RatioMetric", "ExpressionMetric", "SimpleMetric", "function-after", "numerator_id"},
        ),
        (
            {
                "name": "fiction_bad_ratio",
                "kind": "ratio",
                "dataset_id": ds_id,
            },
            {"/ops/1/fields/numerator_id", "/ops/1/fields/denominator_id", "/ops/1/fields/dataset_id"},
            {"RatioMetric", "ExpressionMetric", "SimpleMetric", "function-after", "aggregation", "expression"},
        ),
        (
            {
                "name": "fiction_bad_expr",
                "kind": "expression",
                "dataset_id": ds_id,
            },
            {"/ops/1/fields/expression"},
            {"RatioMetric", "ExpressionMetric", "SimpleMetric", "function-after", "numerator_id", "aggregation"},
        ),
    ]
    for metric_fields, expected_paths, forbidden_tokens in per_kind_cases:
        res = _call(
            mcp_client,
            "apply_changes",
            {
                "session_id": session["id"],
                "ops": [
                    {"operation": "create", "target_kind": "object_type", "fields": {"name": "fiction_pad_m"}},
                    {"operation": "create", "target_kind": "metric", "fields": metric_fields},
                ],
            },
        )
        assert res["isError"] is False
        errors = res["structuredContent"]["errors"]
        paths = {err["path"] for err in errors}
        assert expected_paths <= paths, (metric_fields["kind"], paths)
        for path in paths:
            assert path.startswith("/ops/1/fields")
            for forbidden in forbidden_tokens:
                assert forbidden not in path, (forbidden, path)


def test_apply_changes_description_provides_valid_metric_and_evidence_examples(mcp_client):
    from ontofoundry_api.api.mcp_modeling import (
        LINK_DATA_JOIN_PATCH_EXAMPLE,
        MATERIAL_EVIDENCE_EXAMPLE,
        METRIC_CREATE_EXAMPLES,
    )
    from ontofoundry_api.domain.core import (
        ExpressionMetric,
        MappingTableJoin,
        MaterialEvidence,
        RatioMetric,
        SimpleMetric,
    )

    listed = {
        tool["name"]: tool
        for tool in _rpc(mcp_client, "tools/list").json()["result"]["tools"]
    }
    tool = listed["apply_changes"]
    description = tool["description"]
    validator = Draft202012Validator(tool["inputSchema"])

    assert json.dumps(LINK_DATA_JOIN_PATCH_EXAMPLE, ensure_ascii=False) in description
    validator.validate(LINK_DATA_JOIN_PATCH_EXAMPLE)
    join_op, = LINK_DATA_JOIN_PATCH_EXAMPLE["ops"]
    assert join_op["operation"] == "patch"
    assert join_op["target_kind"] == "link_type"
    assert set(join_op["fields"]["data_join"]) == {"dataset_id", "source_columns", "target_columns"}

    # Execute the documented minimal mapping_table patch shape against a live session where
    # the source object has no foreign-key property and reuses its own source table.
    session = create_session(mcp_client)
    conn_id = _seed_tables(
        mcp_client,
        "虚构订单库",
        "mysql",
        "fiction_join",
        [
            {
                "name": "fiction_orders",
                "primary_key": ["order_id"],
                "columns": [
                    {"name": "order_id", "type": "VARCHAR(32)", "nullable": False},
                    {"name": "customer_code", "type": "VARCHAR(32)", "nullable": True},
                ],
            },
            {
                "name": "fiction_customers",
                "primary_key": ["customer_code"],
                "columns": [
                    {"name": "customer_code", "type": "VARCHAR(32)", "nullable": False},
                    {"name": "customer_name", "type": "VARCHAR(64)", "nullable": False},
                ],
            },
        ],
    )
    setup_ops = [
        {"operation": "create", "target_kind": "object_type", "client_ref": "ord", "fields": {"name": "fiction_order_ex"}},
        {"operation": "create", "target_kind": "object_type", "client_ref": "cust", "fields": {"name": "fiction_customer_ex"}},
        {
            "operation": "create", "target_kind": "property", "client_ref": "ord_id",
            "fields": {"owner_type_id": {"client_ref": "ord"}, "name": "order_id", "value_kind": "string", "required": True, "identifier": True, "unique": True},
        },
        {
            "operation": "create", "target_kind": "property", "client_ref": "cust_code",
            "fields": {"owner_type_id": {"client_ref": "cust"}, "name": "customer_code", "value_kind": "string", "required": True, "identifier": True, "unique": True},
        },
        {
            "operation": "create", "target_kind": "dataset", "client_ref": "ord_ds",
            "fields": {
                "name": "fiction_orders_ds",
                "source_kind": "table",
                "connection_id": conn_id,
                "schema_name": "fiction_join",
                "table_name": "fiction_orders",
                "columns": [{"name": "order_id"}, {"name": "customer_code"}],
            },
        },
        {
            "operation": "create", "target_kind": "dataset", "client_ref": "cust_ds",
            "fields": {
                "name": "fiction_customers_ds",
                "source_kind": "table",
                "connection_id": conn_id,
                "schema_name": "fiction_join",
                "table_name": "fiction_customers",
                "columns": [{"name": "customer_code"}, {"name": "customer_name"}],
            },
        },
        {
            "operation": "create", "target_kind": "mapping",
            "fields": {
                "type_id": {"client_ref": "ord"},
                "binding_mode": "independent",
                "sources": [{"id": "main", "dataset_id": {"client_ref": "ord_ds"}, "key_columns": ["order_id"]}],
                "fields": {"order_id": {"kind": "column", "source_id": "main", "column": "order_id"}},
            },
        },
        {
            "operation": "create", "target_kind": "mapping",
            "fields": {
                "type_id": {"client_ref": "cust"},
                "binding_mode": "independent",
                "sources": [{"id": "main", "dataset_id": {"client_ref": "cust_ds"}, "key_columns": ["customer_code"]}],
                "fields": {"customer_code": {"kind": "column", "source_id": "main", "column": "customer_code"}},
            },
        },
        {
            "operation": "create", "target_kind": "link_type", "client_ref": "ord_cust",
            "fields": {
                "name": "belongs_to_customer",
                "source_type_id": {"client_ref": "ord"},
                "target_type_id": {"client_ref": "cust"},
                "multiplicity": "many_to_one",
            },
        },
    ]
    created = _call(mcp_client, "apply_changes", {"session_id": session["id"], "ops": setup_ops})["structuredContent"]
    assert created["ok"], created
    created_by_ref = {w["client_ref"]: w["target_id"] for w in created["written"] if w.get("client_ref")}
    live_patch = deepcopy(LINK_DATA_JOIN_PATCH_EXAMPLE)
    live_patch["session_id"] = session["id"]
    live_patch["ops"][0]["target_id"] = created_by_ref["ord_cust"]
    live_patch["ops"][0]["fields"]["data_join"]["dataset_id"] = created_by_ref["ord_ds"]
    patched = _call(mcp_client, "apply_changes", live_patch)["structuredContent"]
    assert patched["ok"], patched
    saved_link = _call(mcp_client, "get_element", {"session_id": session["id"], "id": created_by_ref["ord_cust"]})["structuredContent"]
    saved_join = saved_link["definition"]["data_join"]
    MappingTableJoin.model_validate(saved_join)
    assert saved_join == {
        "kind": "mapping_table",
        "dataset_id": created_by_ref["ord_ds"],
        "source_columns": ["order_id"],
        "target_columns": ["customer_code"],
        "source_key": {"kind": "mapping_key"},
        "target_key": {"kind": "mapping_key"},
    }

    metric_models = {
        "simple": SimpleMetric,
        "ratio": RatioMetric,
        "expression": ExpressionMetric,
    }
    for kind, model_cls in metric_models.items():
        example = METRIC_CREATE_EXAMPLES[kind]
        assert json.dumps(example, ensure_ascii=False) in description
        validator.validate(example)
        op, = example["ops"]
        assert op["operation"] == "create"
        assert op["target_kind"] == "metric"
        fields = deepcopy(op["fields"])
        if kind == "simple" and isinstance(fields.get("measure"), dict):
            fields["measure"].setdefault("dataset_id", fields["dataset_id"])
        model_cls.model_validate({"id": str(uuid4()), **fields})

    assert json.dumps(MATERIAL_EVIDENCE_EXAMPLE, ensure_ascii=False) in description
    MaterialEvidence.model_validate(
        {
            "id": str(uuid4()),
            "material_sha256": "0" * 64,
            **MATERIAL_EVIDENCE_EXAMPLE,
        }
    )
