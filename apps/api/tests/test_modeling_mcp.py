"""Tests for POST /api/v1/mcp/modeling, auth isolation, RPC transport, and 6 read tools."""

from __future__ import annotations

import json
from collections.abc import Iterator
from copy import deepcopy
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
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
    assert {t["name"] for t in listed} == {
        "list_changes",
        "list_tables",
        "describe_tables",
        "read_material",
        "search_elements",
        "get_element",
    }
    for tool in listed:
        assert "session_id" in tool["inputSchema"]["properties"]
        assert "session_id" in tool["inputSchema"]["required"]
        assert tool["annotations"] == {"readOnlyHint": True, "destructiveHint": False}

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

    # Make two unpublished edits after publish.
    d1 = deepcopy(s_cur["draft"])
    d1["object_types"][0]["description"] = "发布后人工修改一"
    s_cur = submit_element_save(mcp_client, d1, target_id=obj0["id"], session=s_cur).json()

    d2 = deepcopy(s_cur["draft"])
    d2["object_types"][1]["description"] = "发布后人工修改二"
    s_cur = submit_element_save(mcp_client, d2, target_id=obj1["id"], session=s_cur).json()

    all_changes = _call(mcp_client, "list_changes", {"session_id": s_cur["id"]})["structuredContent"]
    assert all_changes["total"] == 2
    assert [item["target_id"] for item in all_changes["items"]] == [obj1["id"], obj0["id"]]
    first = all_changes["items"][0]
    assert first["actor_kind"] == "human"
    assert first["action"] == "updated"
    assert first["before"]["description"] != first["after"]["description"]
    assert any(fc["path"] == "description" for fc in first["field_changes"])
    assert isinstance(first["dependent_ids"], list)
    assert len(first["dependent_ids"]) > 0  # object_type is referenced by its properties/links

    # Filter by element_id and actor_kind.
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
    assert by_agent["total"] == 0

    # Pagination with limit=1.
    p1 = _call(mcp_client, "list_changes", {"session_id": s_cur["id"], "limit": 1})["structuredContent"]
    assert len(p1["items"]) == 1 and p1["next_cursor"]
    p2 = _call(
        mcp_client,
        "list_changes",
        {"session_id": s_cur["id"], "limit": 1, "cursor": p1["next_cursor"]},
    )["structuredContent"]
    assert len(p2["items"]) == 1 and p2["next_cursor"] is None
    assert p1["items"][0]["id"] != p2["items"][0]["id"]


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
