"""Contract and hardening tests for H1 (shared rules & contracts), H2 (import handoff), and H6 (duplicate object notices)."""

from __future__ import annotations

import json
import re
from uuid import uuid4

import pytest
from test_core1_import_flow import confirm as confirm_import
from test_core1_import_flow import preview as preview_import
from test_core1_ossie_import import (
    dataset as ossie_dataset,
)
from test_core1_ossie_import import (
    document as ossie_document,
)
from test_core1_ossie_import import (
    entity as ossie_entity,
)
from test_core1_ossie_import import (
    field as ossie_field,
)
from test_core1_ossie_import import (
    mapped_concept as ossie_mapped_concept,
)
from test_core1_ossie_import import (
    ontology_map as ossie_ontology_map,
)
from test_core1_ossie_import import (
    property_mapping as ossie_property_mapping,
)
from test_core1_ossie_import import (
    rel as ossie_rel,
)
from test_modeling import create_session
from test_modeling_mcp import WID, _call, _rpc, _seed_tables, mcp_client  # noqa: F401

from ontofoundry_api.db_models import ConnectionRecord, MetadataSnapshotRecord
from ontofoundry_api.domain.core import Dataset, DatasetColumn, empty_draft
from ontofoundry_api.domain.validation import (
    is_valid_snapshot_column_type,
    validate_core_graph,
)
from ontofoundry_api.services.modeling_review import _snapshot_column_basis

_OP_PATH_RE = re.compile(r"^/ops/\d+(?:/|$)")


def _clear_workspace_connections(client) -> None:
    with client.app.state.session_factory() as db:
        db.query(MetadataSnapshotRecord).delete()
        db.query(ConnectionRecord).filter(ConnectionRecord.workspace_id == WID).delete()
        db.commit()


def _collect_apply_ops(review_items: list[dict]) -> list[dict]:
    ops: list[dict] = []
    for item in review_items:
        if isinstance(item.get("apply_op"), dict):
            ops.append(item["apply_op"])
        for cand in item.get("candidates") or []:
            if isinstance(cand.get("apply_op"), dict):
                ops.append(cand["apply_op"])
        for col in (item.get("basis") or {}).get("columns") or []:
            if isinstance(col.get("apply_op"), dict):
                ops.append(col["apply_op"])
    return ops


def _assert_op_error_with_fix(res: dict, *, expected_op_index: int) -> dict:
    assert res["isError"] is False, res
    sc = res["structuredContent"]
    assert sc["ok"] is False, sc
    assert sc.get("errors"), sc
    prefix = f"/ops/{expected_op_index}"
    for err in sc["errors"]:
        assert _OP_PATH_RE.match(err["path"]), err
        assert err["path"].startswith(prefix), (prefix, err)
        assert isinstance(err.get("fix"), str) and err["fix"].strip(), err
    return sc


# --- H1: review apply_op verbatim contract -----------------------------------


def test_h1_every_review_apply_op_succeeds_verbatim_in_apply_changes(mcp_client):  # noqa: F811
    """Contract: every apply_op emitted by list_changes(view=review) across dataset_connection_candidate,
    snapshot_date_candidate, and link_join_candidate (import + draft binding) must succeed verbatim."""
    _clear_workspace_connections(mcp_client)
    orders = ossie_dataset(
        "h1_orders",
        source="dw_h1.h1_orders",
        fields=[ossie_field("order_id"), ossie_field("shop_ref", "shop_code")],
    )
    shops = ossie_dataset("h1_shops", source="dw_h1.h1_shops", primary_key=[])
    mapping = ossie_ontology_map([orders, shops], concepts=[
        ossie_mapped_concept("h1_shop", "h1_shops.code"),
        ossie_mapped_concept("h1_order", "h1_orders.order_id", [
            {
                "relationship": "shop",
                "object_mapping": {"concept": "h1_shop", "expression": "h1_orders.shop_ref"},
            },
        ]),
    ])
    mapping["semantic_model"]["relationships"] = [{
        "name": "h1_order_shop",
        "from": "h1_orders",
        "to": "h1_shops",
        "from_columns": ["shop_ref"],
        "to_columns": ["code"],
    }]
    source = ossie_document(
        ossie_entity("h1_shop", identify_by=["code"], relationships=[ossie_rel("code", "String")]),
        ossie_entity("h1_order", identify_by=["order_id"], relationships=[
            ossie_rel("order_id", "String"),
            ossie_rel("shop", "h1_shop", source="h1_order", multiplicity="ManyToOne"),
        ]),
        ontology_mappings=[mapping],
    )
    _seed_tables(mcp_client, "虚构契约库", "doris", "dw_h1", [
        {
            "name": "h1_orders",
            "primary_key": ["ds", "order_id"],
            "columns": [
                {"name": "ds", "type": "VARCHAR(16)", "comment": ""},
                {"name": "order_id", "type": "VARCHAR(32)"},
                {"name": "shop_code", "type": "VARCHAR(32)"},
                {"name": "biz_ymd", "type": "INT", "comment": "统计日期 yyyymmdd"},
                {"name": "created_date", "type": "DATE", "comment": "创建日期"},
                {"name": "amount", "type": "DECIMAL(18,2)", "comment": "金额"},
            ],
        },
        {
            "name": "h1_shops",
            "primary_key": ["code"],
            "columns": [
                {"name": "code", "type": "VARCHAR(32)"},
                {"name": "updated_at", "type": "DATETIME", "comment": "更新时间"},
            ],
        },
    ])
    preview = preview_import(mcp_client, WID, json.dumps(source).encode(), "ossie", prepare=False)
    confirmed = confirm_import(mcp_client, WID, preview)
    assert confirmed.status_code == 200, confirmed.text
    sid = confirmed.json()["session_id"]

    all_items: list[dict] = []
    page_no = 1
    while True:
        page = _call(mcp_client, "list_changes", {
            "session_id": sid, "view": "review", "limit": 5, "page": page_no,
        })["structuredContent"]
        all_items.extend(page["review_items"])
        if page["remaining"] == 0:
            break
        page_no += 1

    kinds = {item["kind"] for item in all_items}
    assert {"link_join_candidate", "dataset_connection_candidate", "snapshot_date_candidate"} <= kinds
    apply_ops = _collect_apply_ops(all_items)
    assert len(apply_ops) >= 5, apply_ops

    for op in apply_ops:
        res = _call(mcp_client, "apply_changes", {"session_id": sid, "ops": [op]})
        assert res["isError"] is False, (op, res)
        assert res["structuredContent"]["ok"] is True, (op, res["structuredContent"])


# --- H1: common bad params return /ops/i/... + fix ---------------------------


def test_h1_common_bad_params_return_op_index_path_and_fix(mcp_client):  # noqa: F811
    """Contract: missing required fields, invalid enums, wrong evidence placement, reversed composite
    keys, and target key conflicts must all return /ops/i/... paths and actionable fix."""
    session = create_session(mcp_client)
    conn_id = _seed_tables(mcp_client, "虚构错参库", "doris", "dw_bad", [
        {
            "name": "fact_line",
            "primary_key": ["tenant_id", "line_id"],
            "columns": [
                {"name": "tenant_id", "type": "VARCHAR(32)"},
                {"name": "line_id", "type": "VARCHAR(32)"},
                {"name": "sku_code", "type": "VARCHAR(32)"},
            ],
        },
        {
            "name": "dim_sku",
            "primary_key": ["tenant_id", "sku_code"],
            "columns": [
                {"name": "tenant_id", "type": "VARCHAR(32)"},
                {"name": "sku_code", "type": "VARCHAR(32)"},
                {"name": "alt_code", "type": "VARCHAR(32)"},
                {"name": "label", "type": "VARCHAR(64)"},
            ],
        },
    ])
    setup = _call(mcp_client, "apply_changes", {
        "session_id": session["id"],
        "ops": [
            {"operation": "create", "target_kind": "object_type", "client_ref": "line", "fields": {"name": "bad_line"}},
            {"operation": "create", "target_kind": "object_type", "client_ref": "sku", "fields": {"name": "bad_sku"}},
            {"operation": "create", "target_kind": "property", "client_ref": "sku_alt", "fields": {"owner_type_id": {"client_ref": "sku"}, "name": "alt_code", "value_kind": "string", "unique": True}},
            {"operation": "create", "target_kind": "property", "client_ref": "sku_lbl", "fields": {"owner_type_id": {"client_ref": "sku"}, "name": "label", "value_kind": "string"}},
            {"operation": "create", "target_kind": "dataset", "client_ref": "ds_line", "fields": {"name": "ds_bad_line", "source_kind": "table", "connection_id": conn_id, "schema_name": "dw_bad", "table_name": "fact_line"}},
            {"operation": "create", "target_kind": "dataset", "client_ref": "ds_sku", "fields": {"name": "ds_bad_sku", "source_kind": "table", "connection_id": conn_id, "schema_name": "dw_bad", "table_name": "dim_sku"}},
            {"operation": "create", "target_kind": "mapping", "fields": {
                "type_id": {"client_ref": "line"},
                "binding_mode": "independent",
                "sources": [{"id": "main", "dataset_id": {"client_ref": "ds_line"}, "key_columns": ["tenant_id", "line_id"]}],
                "fields": {},
            }},
            {"operation": "create", "target_kind": "mapping", "fields": {
                "type_id": {"client_ref": "sku"},
                "binding_mode": "independent",
                "sources": [{"id": "main", "dataset_id": {"client_ref": "ds_sku"}, "key_columns": ["tenant_id", "sku_code"]}],
                "fields": {
                    "alt_code": {"kind": "column", "source_id": "main", "column": "alt_code"},
                    "label": {"kind": "column", "source_id": "main", "column": "label"},
                },
            }},
        ],
    })["structuredContent"]
    assert setup["ok"] is True, setup
    ids = {w["client_ref"]: w["target_id"] for w in setup["written"] if w.get("client_ref")}
    valid_op = {"operation": "create", "target_kind": "object_type", "fields": {"name": "ok_filler"}}

    # 1. Missing required fields (top-level op + inside fields) at op index 1.
    _assert_op_error_with_fix(
        _call(mcp_client, "apply_changes", {"session_id": session["id"], "ops": [
            valid_op,
            {"operation": "create", "target_kind": "object_type"},
        ]}),
        expected_op_index=1,
    )
    _assert_op_error_with_fix(
        _call(mcp_client, "apply_changes", {"session_id": session["id"], "ops": [
            valid_op,
            {"operation": "create", "target_kind": "object_type", "fields": {"display_name": "缺英文标识"}},
        ]}),
        expected_op_index=1,
    )

    # 2. Invalid enums (operation, value_kind, metric kind, multiplicity) at op index 1.
    _assert_op_error_with_fix(
        _call(mcp_client, "apply_changes", {"session_id": session["id"], "ops": [
            valid_op,
            {"operation": "upsert", "target_kind": "object_type", "fields": {"name": "x"}},
        ]}),
        expected_op_index=1,
    )
    sc_vk = _assert_op_error_with_fix(
        _call(mcp_client, "apply_changes", {"session_id": session["id"], "ops": [
            valid_op,
            {"operation": "create", "target_kind": "property", "fields": {"owner_type_id": ids["line"], "name": "p", "value_kind": "varchar"}},
        ]}),
        expected_op_index=1,
    )
    assert sc_vk["errors"][0]["path"] == "/ops/1/fields/value_kind"
    assert "string" in sc_vk["errors"][0].get("candidates", [])
    _assert_op_error_with_fix(
        _call(mcp_client, "apply_changes", {"session_id": session["id"], "ops": [
            valid_op,
            {"operation": "create", "target_kind": "metric", "fields": {"name": "bad_m", "kind": "unknown"}},
        ]}),
        expected_op_index=1,
    )

    # 3. Wrong evidence placement (top-level, inside dataset, quote inside locator).
    _assert_op_error_with_fix(
        _call(mcp_client, "apply_changes", {"session_id": session["id"], "ops": [
            valid_op,
            {"operation": "create", "target_kind": "object_type", "fields": {"name": "e1"}, "evidence": [{"kind": "manual", "note": "x"}]},
        ]}),
        expected_op_index=1,
    )
    _assert_op_error_with_fix(
        _call(mcp_client, "apply_changes", {"session_id": session["id"], "ops": [
            valid_op,
            {"operation": "create", "target_kind": "object_type", "fields": {
                "name": "e2",
                "evidence": [{"kind": "material", "locator": {"line_start": 1, "line_end": 1, "quote": "错位置"}}],
            }},
        ]}),
        expected_op_index=1,
    )

    # 4. Reversed composite key (both omitted-key inference and explicit-key validation).
    _assert_op_error_with_fix(
        _call(mcp_client, "apply_changes", {"session_id": session["id"], "ops": [
            valid_op,
            {"operation": "create", "target_kind": "link_type", "fields": {
                "name": "rev_inferred",
                "source_type_id": ids["line"],
                "target_type_id": ids["sku"],
                "multiplicity": "many_to_one",
                "data_join": {
                    "dataset_id": ids["ds_line"],
                    "source_columns": ["tenant_id", "line_id"],
                    "target_columns": ["sku_code", "tenant_id"],
                },
            }},
        ]}),
        expected_op_index=1,
    )
    _assert_op_error_with_fix(
        _call(mcp_client, "apply_changes", {"session_id": session["id"], "ops": [
            valid_op,
            {"operation": "create", "target_kind": "link_type", "fields": {
                "name": "rev_explicit",
                "source_type_id": ids["line"],
                "target_type_id": ids["sku"],
                "multiplicity": "many_to_one",
                "data_join": {
                    "kind": "mapping_table",
                    "dataset_id": ids["ds_line"],
                    "source_columns": ["tenant_id", "line_id"],
                    "target_columns": ["sku_code", "tenant_id"],
                    "source_key": {"kind": "mapping_key"},
                    "target_key": {"kind": "mapping_key"},
                },
            }},
        ]}),
        expected_op_index=1,
    )

    # 5. Target key conflicts (explicit non-unique target_key, mapping_key width mismatch, duplicate target_id).
    _assert_op_error_with_fix(
        _call(mcp_client, "apply_changes", {"session_id": session["id"], "ops": [
            valid_op,
            {"operation": "create", "target_kind": "link_type", "fields": {
                "name": "non_unique_tk",
                "source_type_id": ids["line"],
                "target_type_id": ids["sku"],
                "multiplicity": "many_to_one",
                "data_join": {
                    "kind": "mapping_table",
                    "dataset_id": ids["ds_line"],
                    "source_columns": ["tenant_id", "line_id"],
                    "target_columns": ["sku_code"],
                    "source_key": {"kind": "mapping_key"},
                    "target_key": {"kind": "properties", "property_ids": [ids["sku_lbl"]]},
                },
            }},
        ]}),
        expected_op_index=1,
    )
    _assert_op_error_with_fix(
        _call(mcp_client, "apply_changes", {"session_id": session["id"], "ops": [
            valid_op,
            {"operation": "create", "target_kind": "link_type", "fields": {
                "name": "width_conflict_tk",
                "source_type_id": ids["line"],
                "target_type_id": ids["sku"],
                "multiplicity": "many_to_one",
                "data_join": {
                    "kind": "mapping_table",
                    "dataset_id": ids["ds_line"],
                    "source_columns": ["tenant_id", "line_id"],
                    "target_columns": ["sku_code"],
                    "source_key": {"kind": "mapping_key"},
                    "target_key": {"kind": "mapping_key"},
                },
            }},
        ]}),
        expected_op_index=1,
    )
    _assert_op_error_with_fix(
        _call(mcp_client, "apply_changes", {"session_id": session["id"], "ops": [
            valid_op,
            {"operation": "create", "target_kind": "object_type", "target_id": ids["line"], "fields": {"name": "dup_tid"}},
        ]}),
        expected_op_index=1,
    )


# --- H1: candidate set subset of write-valid set across all physical types ---


ALL_PHYSICAL_TYPES = [
    ("boolean", False),
    ("bool", False),
    ("tinyint", True),
    ("smallint", True),
    ("mediumint", True),
    ("int", True),
    ("integer", True),
    ("bigint", True),
    ("int2", True),
    ("int4", True),
    ("int8", True),
    ("largeint", True),
    ("year", True),
    ("decimal(18,2)", False),
    ("decimalv2(10,2)", False),
    ("decimalv3(12,4)", False),
    ("numeric(10,2)", False),
    ("number", False),
    ("money", False),
    ("float", False),
    ("double", False),
    ("real", False),
    ("float4", False),
    ("float8", False),
    ("date", True),
    ("datev2", True),
    ("datetime", True),
    ("datetime2", True),
    ("datetimev2(3)", True),
    ("timestamp", True),
    ("timestamptz", True),
    ("char(10)", True),
    ("varchar(32)", True),
    ("nvarchar(32)", True),
    ("nchar(8)", True),
    ("text", True),
    ("tinytext", True),
    ("mediumtext", True),
    ("longtext", True),
    ("enum('A','B')", True),
    ("set('a','b')", True),
    ("string", True),
    ("uuid", True),
    ("character(8)", True),
    ("blob", True),  # unknown type: write-valid (allow_unknown=True), never a candidate
    ("json", True),
    ("array<string>", True),
    (None, True),
    ("", True),
]


@pytest.mark.parametrize("physical_type,write_valid", ALL_PHYSICAL_TYPES)
def test_h1_snapshot_candidates_are_subset_of_write_valid_across_physical_types(
    physical_type, write_valid
):
    """Contract: for every physical type, snapshot candidate set is a strict subset of write-valid set."""
    assert is_valid_snapshot_column_type(physical_type) is write_valid

    for in_pk, comment in ((False, ""), (True, ""), (False, "统计日期"), (True, "快照日期")):
        col = {"name": "ds", "type": physical_type, "comment": comment, "primary_key": in_pk}
        basis = _snapshot_column_basis(col, {"ds"} if in_pk else set())
        if basis is not None:
            assert write_valid is True, f"Candidate emitted for write-invalid type {physical_type!r}"
            draft = empty_draft(uuid4())
            draft.datasets = [
                Dataset(
                    id=uuid4(),
                    name="ds_phys_check",
                    source_kind="table",
                    table_name="tbl_phys_check",
                    snapshot_date_column="ds",
                    columns=[DatasetColumn(name="ds", physical_type=physical_type)],
                )
            ]
            assert validate_core_graph(draft) is draft
        if not write_valid:
            assert basis is None


# --- H2: import conflict side-by-side comparison -----------------------------


def test_h2_import_conflict_lists_declared_pairs_and_draft_keys_without_apply_op(mcp_client):  # noqa: F811
    orders = ossie_dataset(
        "h2_orders",
        source="h2_imp.h2_orders",
        primary_key=["order_id"],
        fields=[ossie_field("order_id"), ossie_field("customer_ref")],
    )
    customers = ossie_dataset(
        "h2_customers",
        source="h2_imp.h2_customers",
        primary_key=[],
        fields=[ossie_field("customer_id"), ossie_field("legacy_id")],
    )
    mapping = ossie_ontology_map([orders, customers], concepts=[
        ossie_mapped_concept("h2_customer", "h2_customers.customer_id", [
            ossie_property_mapping("legacy_id", "h2_customers.legacy_id"),
        ]),
        ossie_mapped_concept("h2_order", "h2_orders.order_id", [
            {
                "relationship": "customer",
                "object_mapping": {"concept": "h2_customer", "expression": "h2_orders.customer_ref"},
            },
        ]),
    ])
    mapping["semantic_model"]["relationships"] = [
        {
            "name": "h2_order_customer_pk",
            "from": "h2_orders",
            "to": "h2_customers",
            "from_columns": ["customer_ref"],
            "to_columns": ["customer_id"],
        },
        {
            "name": "h2_order_customer_legacy",
            "from": "h2_orders",
            "to": "h2_customers",
            "from_columns": ["customer_ref"],
            "to_columns": ["legacy_id"],
        },
    ]
    source = ossie_document(
        ossie_entity("h2_customer", identify_by=["customer_id"], relationships=[
            ossie_rel("customer_id", "String"),
            ossie_rel("legacy_id", "String"),
        ]),
        ossie_entity("h2_order", identify_by=["order_id"], relationships=[
            ossie_rel("order_id", "String"),
            ossie_rel("customer", "h2_customer", source="h2_order", multiplicity="ManyToOne"),
        ]),
        ontology_mappings=[mapping],
    )
    _seed_tables(mcp_client, "虚构冲突对照源", "mysql", "h2_imp", [
        {"name": "h2_orders", "primary_key": ["order_id"], "columns": [{"name": "order_id", "type": "VARCHAR(32)"}, {"name": "customer_ref", "type": "VARCHAR(32)"}]},
        {"name": "h2_customers", "primary_key": ["customer_id"], "columns": [{"name": "customer_id", "type": "VARCHAR(32)"}, {"name": "legacy_id", "type": "VARCHAR(32)"}]},
    ])
    preview = preview_import(mcp_client, WID, json.dumps(source).encode(), "ossie", prepare=False)
    confirmed = confirm_import(mcp_client, WID, preview)
    assert confirmed.status_code == 200, confirmed.text
    sid = confirmed.json()["session_id"]
    draft = mcp_client.get(f"/api/v1/workspaces/{WID}/sessions/{sid}").json()["draft"]
    link = next(lk for lk in draft["link_types"] if lk["name"] == "customer")
    cust_obj = next(o for o in draft["object_types"] if o["name"] == "h2_customer")
    cust_map = next(m for m in draft["mappings"] if m["type_id"] == cust_obj["id"])
    legacy_prop = next(p for p in draft["properties"] if p["name"] == "legacy_id")
    patched = _call(mcp_client, "apply_changes", {
        "session_id": sid,
        "ops": [
            {"operation": "patch", "target_kind": "property", "target_id": legacy_prop["id"], "fields": {"unique": True}},
            {
                "operation": "patch",
                "target_kind": "mapping",
                "target_id": cust_map["id"],
                "fields": {"sources": [{**cust_map["sources"][0], "key_columns": ["customer_id"]}]},
            },
        ],
    })["structuredContent"]
    assert patched["ok"] is True, patched

    rev = _call(mcp_client, "list_changes", {
        "session_id": sid, "view": "review", "review_kind": "link_join_candidate", "element_id": link["id"],
    })["structuredContent"]
    [item] = rev["review_items"]
    assert item["candidates"] == []
    assert "apply_op" not in item
    conflict = item["basis"]["conflict"]
    declared_to_cols = [pair["to_columns"] for pair in conflict["declared_column_pairs"]]
    assert ["customer_id"] in declared_to_cols and ["legacy_id"] in declared_to_cols, conflict
    assert conflict["draft_endpoint_keys"]["source_keys"] == item["basis"]["source_keys"]
    assert conflict["draft_endpoint_keys"]["target_keys"] == item["basis"]["target_keys"]
    assert conflict["draft_endpoint_keys"]["target_keys"], conflict


# --- H2: unbound dataset connection_id review items --------------------------


def test_h2_unbound_dataset_connection_single_and_multiple_connections(mcp_client):  # noqa: F811
    _clear_workspace_connections(mcp_client)
    session = create_session(mcp_client)
    conn_a = _seed_tables(mcp_client, "星港连接A", "doris", "dw_a", [
        {"name": "t_unbound", "primary_key": ["id"], "columns": [{"name": "id", "type": "VARCHAR(32)"}]},
    ])
    created = _call(mcp_client, "apply_changes", {
        "session_id": session["id"],
        "ops": [{
            "operation": "create",
            "target_kind": "dataset",
            "client_ref": "ds_u",
            "fields": {"name": "ds_unbound_demo", "source_kind": "table", "table_name": "t_unbound"},
        }],
    })["structuredContent"]
    assert created["ok"] is True, created
    ds_id = created["written"][0]["target_id"]

    # 1. Single available connection -> top-level apply_op provided directly.
    rev_single = _call(mcp_client, "list_changes", {
        "session_id": session["id"], "view": "review", "review_kind": "dataset_connection_candidate",
    })["structuredContent"]
    assert rev_single["total"] == 1
    [single_item] = rev_single["review_items"]
    assert single_item["target_id"] == ds_id
    assert single_item["apply_op"] == {
        "operation": "patch",
        "target_kind": "dataset",
        "target_id": ds_id,
        "fields": {"connection_id": conn_a, "schema_name": "dw_a"},
    }

    # 2. Add a second connection -> top-level apply_op omitted, both candidates listed.
    conn_b = _seed_tables(mcp_client, "星港连接B", "doris", "dw_b", [
        {"name": "t_other", "primary_key": ["id"], "columns": [{"name": "id", "type": "VARCHAR(32)"}]},
    ])
    rev_multi = _call(mcp_client, "list_changes", {
        "session_id": session["id"], "view": "review", "review_kind": "dataset_connection_candidate",
    })["structuredContent"]
    [multi_item] = rev_multi["review_items"]
    assert "apply_op" not in multi_item
    by_conn = {c["connection_id"]: c for c in multi_item["candidates"]}
    assert set(by_conn) == {conn_a, conn_b}
    assert by_conn[conn_a]["table_synced"] is True
    assert by_conn[conn_b]["table_synced"] is False

    # 3. Submitting chosen candidate apply_op succeeds and clears review item.
    applied = _call(mcp_client, "apply_changes", {
        "session_id": session["id"], "ops": [by_conn[conn_a]["apply_op"]],
    })["structuredContent"]
    assert applied["ok"] is True, applied
    after = _call(mcp_client, "list_changes", {
        "session_id": session["id"], "view": "review", "review_kind": "dataset_connection_candidate",
    })["structuredContent"]
    assert after["review_items"] == []


# --- H2: read_material tool description --------------------------------------


def test_h2_read_material_description_clarifies_attachment_id_not_file_path(mcp_client):  # noqa: F811
    tools = _rpc(mcp_client, "tools/list").json()["result"]["tools"]
    rm = next(t for t in tools if t["name"] == "read_material")
    assert "附件 ID" in rm["description"] and "不是本地文件路径" in rm["description"]
    mat_desc = rm["inputSchema"]["properties"]["material_id"]["description"]
    assert "附件" in mat_desc and "不是本地文件路径" in mat_desc


# --- H6: possible duplicate object notices (non-blocking) --------------------


def test_h6_create_object_type_warns_possible_duplicate_without_blocking(mcp_client):  # noqa: F811
    session = create_session(mcp_client)
    _seed_tables(mcp_client, "虚构查重库", "doris", "dw_dup", [
        {"name": "dim_bay", "primary_key": ["id"], "comment": "货舱", "columns": [{"name": "id", "type": "VARCHAR(32)"}]},
    ])
    base = _call(mcp_client, "apply_changes", {
        "session_id": session["id"],
        "ops": [{
            "operation": "create",
            "target_kind": "object_type",
            "fields": {
                "name": "fiction_cargo_bay",
                "display_name": "星港舱位",
                "synonyms": ["货舱", "舱段"],
            },
        }],
    })["structuredContent"]
    assert base["ok"] is True and base["notices"] == []
    existing_id = base["written"][0]["target_id"]

    # 1. Matching display_name -> non-blocking notice with existing object & UUID.
    dup_display = _call(mcp_client, "apply_changes", {
        "session_id": session["id"],
        "ops": [{
            "operation": "create",
            "target_kind": "object_type",
            "fields": {"name": "fiction_berth_slot", "display_name": "星港舱位"},
        }],
    })["structuredContent"]
    assert dup_display["ok"] is True, dup_display
    assert any("可能重复：已有" in n and existing_id in n for n in dup_display["notices"]), dup_display

    # 2. Matching synonym -> non-blocking notice with existing UUID.
    dup_syn = _call(mcp_client, "apply_changes", {
        "session_id": session["id"],
        "ops": [{
            "operation": "create",
            "target_kind": "object_type",
            "fields": {"name": "fiction_hold_unit", "display_name": "存储舱", "synonyms": ["舱段"]},
        }],
    })["structuredContent"]
    assert dup_syn["ok"] is True, dup_syn
    assert any("可能重复：已有" in n and existing_id in n for n in dup_syn["notices"]), dup_syn

    # 3. Matching English identifier via synonym -> non-blocking notice with existing UUID.
    dup_eng = _call(mcp_client, "apply_changes", {
        "session_id": session["id"],
        "ops": [{
            "operation": "create",
            "target_kind": "object_type",
            "fields": {"name": "fiction_deck_space", "display_name": "甲板区", "synonyms": ["Fiction Cargo Bay"]},
        }],
    })["structuredContent"]
    assert dup_eng["ok"] is True, dup_eng
    assert any("可能重复：已有" in n and existing_id in n for n in dup_eng["notices"]), dup_eng

    # 4. Distinct object -> no notice.
    distinct = _call(mcp_client, "apply_changes", {
        "session_id": session["id"],
        "ops": [{
            "operation": "create",
            "target_kind": "object_type",
            "fields": {"name": "fiction_beacon_tower", "display_name": "星港灯塔"},
        }],
    })["structuredContent"]
    assert distinct["ok"] is True and distinct["notices"] == []

    # 5. Exact duplicate English identifier -> still rejected by existing validation.
    dup_name = _call(mcp_client, "apply_changes", {
        "session_id": session["id"],
        "ops": [{
            "operation": "create",
            "target_kind": "object_type",
            "fields": {"name": "fiction_cargo_bay", "display_name": "重复英文标识"},
        }],
    })["structuredContent"]
    assert dup_name["ok"] is False

    # 6. add_objects_from_tables also propagates duplicate notice (comment "货舱" hits existing synonym).
    batch = _call(mcp_client, "add_objects_from_tables", {
        "session_id": session["id"],
        "objects": [{"table": "dw_dup.dim_bay", "name": "fiction_bay_tbl"}],
    })["structuredContent"]
    assert batch["ok"] is True, batch
    assert any("可能重复：已有" in n and existing_id in n for n in batch["notices"]), batch


# --- fix1 regressions (P1/P2/P3) ---------------------------------------------


def test_fix1_declared_connection_missing_never_binds_other_connection(mcp_client):  # noqa: F811
    """P1: Ossie extension package declares connection '原始账务库'; workspace only has '演练沙盘'
    with same schema/table. Review must NOT emit apply_op binding '演练沙盘'."""
    from io import BytesIO
    from zipfile import ZipFile

    _clear_workspace_connections(mcp_client)
    _seed_tables(mcp_client, "演练沙盘", "mysql", "demo", [
        {
            "name": "t_demo",
            "primary_key": ["id"],
            "columns": [
                {"name": "id", "type": "VARCHAR(32)"},
                {"name": "as_of", "type": "DATE", "comment": "业务日期"},
            ],
        },
    ])
    ds_raw = ossie_dataset("t_demo", source="demo.t_demo", primary_key=["id"], fields=[ossie_field("id")])
    mapping = ossie_ontology_map([ds_raw], concepts=[ossie_mapped_concept("f_demo", "t_demo.id")])
    mapping["name"] = "m_demo"
    source = ossie_document(
        ossie_entity("f_demo", identify_by=["id"], relationships=[ossie_rel("id", "String")]),
        ontology_mappings=[mapping],
    )
    from ontofoundry_api.adapters.ossie.extension import metadata_key

    ext = {
        "version": "core-1",
        "dataset_metadata": {metadata_key("m_demo", "t_demo"): {"connection_name": "原始账务库"}},
    }
    buf = BytesIO()
    with ZipFile(buf, "w") as zf:
        zf.writestr("model.ossie.json", json.dumps(source, ensure_ascii=False))
        zf.writestr("ontofoundry-extension.json", json.dumps(ext, ensure_ascii=False))
    resp = mcp_client.post(f"/api/v1/workspaces/{WID}/imports/ossie?name=pkg.zip", content=buf.getvalue())
    assert resp.status_code == 201, resp.text
    preview = resp.json()
    confirmed = confirm_import(mcp_client, WID, preview)
    assert confirmed.status_code == 200, confirmed.text
    sid = confirmed.json()["session_id"]

    rev = _call(mcp_client, "list_changes", {"session_id": sid, "view": "review"})["structuredContent"]
    conn_items = [i for i in rev["review_items"] if i["kind"] == "dataset_connection_candidate"]
    assert len(conn_items) == 1
    assert conn_items[0]["candidates"] == []
    assert "apply_op" not in conn_items[0]
    assert conn_items[0]["basis"]["declared_connection_name"] == "原始账务库"
    assert any("原始账务库" in m for m in conn_items[0]["missing"])
    assert not any(i["kind"] == "snapshot_date_candidate" for i in rev["review_items"])

    # Once '原始账务库' is added to the workspace, only it is offered as apply_op (never '演练沙盘').
    real_conn_id = _seed_tables(mcp_client, "原始账务库", "mysql", "demo", [
        {"name": "t_demo", "primary_key": ["id"], "columns": [{"name": "id", "type": "VARCHAR(32)"}]},
    ])
    rev2 = _call(mcp_client, "list_changes", {
        "session_id": sid, "view": "review", "review_kind": "dataset_connection_candidate",
    })["structuredContent"]
    [item2] = rev2["review_items"]
    assert item2["apply_op"]["fields"]["connection_id"] == real_conn_id
    applied = _call(mcp_client, "apply_changes", {"session_id": sid, "ops": [item2["apply_op"]]})["structuredContent"]
    assert applied["ok"] is True, applied


def test_fix2_preflight_blocks_dialect_mismatch_and_missing_mapped_column_apply_ops(mcp_client):  # noqa: F811
    """P2: Review preflight must withhold apply_op (and report reason) when binding a connection
    would fail DIALECT_MISMATCH or JOIN_COLUMN_NOT_FOUND."""
    _clear_workspace_connections(mcp_client)
    session = create_session(mcp_client)
    _seed_tables(mcp_client, "星港Doris库", "doris", "dw_pf", [
        {
            "name": "t_pg_declared",
            "primary_key": ["id"],
            "columns": [
                {"name": "id", "type": "VARCHAR(32)"},
                {"name": "as_of", "type": "DATE"},
            ],
        },
        {
            "name": "t_missing_id",
            "primary_key": ["other_col"],
            "columns": [
                {"name": "other_col", "type": "VARCHAR(32)"},
                {"name": "as_of", "type": "DATE"},
            ],
        },
    ])
    setup = _call(mcp_client, "apply_changes", {
        "session_id": session["id"],
        "ops": [
            {
                "operation": "create", "target_kind": "dataset", "client_ref": "ds_pg",
                "fields": {"name": "ds_pf_pg", "source_kind": "table", "dialect": "postgresql", "schema_name": "dw_pf", "table_name": "t_pg_declared"},
            },
            {"operation": "create", "target_kind": "object_type", "client_ref": "obj_m", "fields": {"name": "pf_mapped_obj"}},
            {
                "operation": "create", "target_kind": "dataset", "client_ref": "ds_miss",
                "fields": {"name": "ds_pf_miss", "source_kind": "table", "schema_name": "dw_pf", "table_name": "t_missing_id"},
            },
            {
                "operation": "create", "target_kind": "mapping",
                "fields": {
                    "type_id": {"client_ref": "obj_m"},
                    "binding_mode": "independent",
                    "sources": [{"id": "main", "dataset_id": {"client_ref": "ds_miss"}, "key_columns": ["id"]}],
                    "fields": {},
                },
            },
        ],
    })["structuredContent"]
    assert setup["ok"] is True, setup
    ids = {w["client_ref"]: w["target_id"] for w in setup["written"] if w.get("client_ref")}

    rev = _call(mcp_client, "list_changes", {"session_id": session["id"], "view": "review"})["structuredContent"]
    assert _collect_apply_ops(rev["review_items"]) == [], rev["review_items"]

    by_key = {(i["kind"], i["target_id"]): i for i in rev["review_items"]}
    # 1. Dialect mismatch: neither snapshot nor connection candidate emits apply_op, both explain why.
    pg_snap = by_key[("snapshot_date_candidate", ids["ds_pg"])]
    assert all("apply_op" not in c for c in pg_snap["basis"]["columns"])
    assert any("方言" in m for m in pg_snap["missing"])
    pg_conn = by_key[("dataset_connection_candidate", ids["ds_pg"])]
    assert pg_conn["candidates"] == [] and any("方言" in m for m in pg_conn["missing"])

    # 2. Missing mapped column 'id': neither connection nor snapshot candidate emits apply_op, both explain why.
    miss_conn = by_key[("dataset_connection_candidate", ids["ds_miss"])]
    assert miss_conn["candidates"] == [] and any("id" in m for m in miss_conn["missing"])
    miss_snap = by_key[("snapshot_date_candidate", ids["ds_miss"])]
    assert all("apply_op" not in c for c in miss_snap["basis"]["columns"])
    assert any("id" in m for m in miss_snap["missing"])


def test_fix3_import_conflict_listed_even_when_endpoint_has_no_keys(mcp_client):  # noqa: F811
    """P2: Conflicting import target declarations must still populate basis.conflict even when the
    target object has no declared endpoint keys yet."""
    orders = ossie_dataset(
        "f3_orders", source="f3_imp.f3_orders", primary_key=["order_id"],
        fields=[ossie_field("order_id"), ossie_field("customer_ref")],
    )
    customers = ossie_dataset(
        "f3_customers", source="f3_imp.f3_customers", primary_key=[],
        fields=[ossie_field("customer_id"), ossie_field("legacy_id")],
    )
    mapping = ossie_ontology_map([orders, customers], concepts=[
        ossie_mapped_concept("f3_customer", "f3_customers.customer_id", [
            ossie_property_mapping("legacy_id", "f3_customers.legacy_id"),
        ]),
        ossie_mapped_concept("f3_order", "f3_orders.order_id", [{
            "relationship": "customer",
            "object_mapping": {"concept": "f3_customer", "expression": "f3_orders.customer_ref"},
        }]),
    ])
    mapping["semantic_model"]["relationships"] = [
        {"name": "f3_rel_pk", "from": "f3_orders", "to": "f3_customers", "from_columns": ["customer_ref"], "to_columns": ["customer_id"]},
        {"name": "f3_rel_legacy", "from": "f3_orders", "to": "f3_customers", "from_columns": ["customer_ref"], "to_columns": ["legacy_id"]},
    ]
    source = ossie_document(
        ossie_entity("f3_customer", relationships=[ossie_rel("customer_id", "String"), ossie_rel("legacy_id", "String")]),
        ossie_entity("f3_order", identify_by=["order_id"], relationships=[
            ossie_rel("order_id", "String"),
            ossie_rel("customer", "f3_customer", source="f3_order", multiplicity="ManyToOne"),
        ]),
        ontology_mappings=[mapping],
    )
    _seed_tables(mcp_client, "虚构无键冲突源", "mysql", "f3_imp", [
        {"name": "f3_orders", "primary_key": ["order_id"], "columns": [{"name": "order_id", "type": "VARCHAR(32)"}, {"name": "customer_ref", "type": "VARCHAR(32)"}]},
        {"name": "f3_customers", "primary_key": ["customer_id"], "columns": [{"name": "customer_id", "type": "VARCHAR(32)"}, {"name": "legacy_id", "type": "VARCHAR(32)"}]},
    ])
    preview = preview_import(mcp_client, WID, json.dumps(source).encode(), "ossie", prepare=False)
    confirmed = confirm_import(mcp_client, WID, preview)
    assert confirmed.status_code == 200, confirmed.text
    sid = confirmed.json()["session_id"]
    draft = mcp_client.get(f"/api/v1/workspaces/{WID}/sessions/{sid}").json()["draft"]
    link = next(lk for lk in draft["link_types"] if lk["name"] == "customer")

    rev = _call(mcp_client, "list_changes", {
        "session_id": sid, "view": "review", "review_kind": "link_join_candidate", "element_id": link["id"],
    })["structuredContent"]
    [item] = rev["review_items"]
    assert item["candidates"] == [] and "apply_op" not in item
    assert item["basis"]["target_keys"] == []
    conflict = item["basis"]["conflict"]
    declared_to_cols = [p["to_columns"] for p in conflict["declared_column_pairs"]]
    assert ["customer_id"] in declared_to_cols and ["legacy_id"] in declared_to_cols, conflict
    assert conflict["draft_endpoint_keys"]["target_keys"] == []
    missing_text = " ".join(item["missing"])
    assert "缺少可用键" in missing_text and "customer_id" in missing_text and "legacy_id" in missing_text


def test_fix5_duplicate_notice_preserves_separator_boundary(mcp_client):  # noqa: F811
    """P3: Unify whitespace/hyphen/underscore into one separator without deleting it, so
    re_sign vs resign are NOT flagged as duplicates while Fiction-Cargo Bay still matches."""
    session = create_session(mcp_client)
    res = _call(mcp_client, "apply_changes", {
        "session_id": session["id"],
        "ops": [
            {"operation": "create", "target_kind": "object_type", "fields": {"name": "re_sign", "display_name": "续签"}},
            {"operation": "create", "target_kind": "object_type", "fields": {"name": "resign", "display_name": "离职"}},
        ],
    })["structuredContent"]
    assert res["ok"] is True, res
    assert res["notices"] == [], res

    sep_match = _call(mcp_client, "apply_changes", {
        "session_id": session["id"],
        "ops": [
            {"operation": "create", "target_kind": "object_type", "fields": {"name": "re_sign_copy", "display_name": "续签副本", "synonyms": ["Re-Sign"]}},
        ],
    })["structuredContent"]
    assert sep_match["ok"] is True, sep_match
    assert any("可能重复：已有" in n and res["written"][0]["target_id"] in n for n in sep_match["notices"]), sep_match


# --- fix2 regressions (P2 perf + P3 native element_sources) ------------------


def test_fix2_review_200_datasets_constant_snapshot_selects(mcp_client):  # noqa: F811
    """P2: With 200 unbound datasets x 3 date columns on 1 connection/schema, list_changes(view=review)
    filters/paginates before preflight and shares one metadata snapshot cache so SELECT count is O(1)."""
    from sqlalchemy import event

    _clear_workspace_connections(mcp_client)
    session = create_session(mcp_client)
    tables = [
        {
            "name": f"t_perf_{i:03d}",
            "primary_key": ["id"],
            "columns": [
                {"name": "id", "type": "VARCHAR(32)"},
                {"name": "d1", "type": "DATE"},
                {"name": "d2", "type": "DATE"},
                {"name": "d3", "type": "DATE"},
            ],
        }
        for i in range(200)
    ]
    _seed_tables(mcp_client, "星港性能库", "doris", "dw_perf", tables)
    created = _call(mcp_client, "apply_changes", {
        "session_id": session["id"],
        "ops": [
            {
                "operation": "create",
                "target_kind": "dataset",
                "fields": {
                    "name": f"ds_perf_{i:03d}",
                    "source_kind": "table",
                    "schema_name": "dw_perf",
                    "table_name": f"t_perf_{i:03d}",
                },
            }
            for i in range(200)
        ],
    })["structuredContent"]
    assert created["ok"] is True, created
    first_ds_id = created["written"][0]["target_id"]

    selects: list[str] = []

    def _track(_conn, _cursor, statement, _params, _ctx, _many):
        if statement.lstrip().upper().startswith("SELECT"):
            selects.append(statement)

    engine = mcp_client.app.state.engine
    event.listen(engine, "before_cursor_execute", _track)
    try:
        # 1. Page 1 of 400 review items (200 connection + 200 snapshot candidates).
        page1 = _call(mcp_client, "list_changes", {
            "session_id": session["id"], "view": "review", "page": 1, "limit": 10,
        })["structuredContent"]
        page1_selects = list(selects)
        selects.clear()

        # 2. Single-element snapshot review query.
        scoped = _call(mcp_client, "list_changes", {
            "session_id": session["id"],
            "view": "review",
            "review_kind": "snapshot_date_candidate",
            "element_id": first_ds_id,
        })["structuredContent"]
        scoped_selects = list(selects)
    finally:
        event.remove(engine, "before_cursor_execute", _track)

    assert page1["total"] == 400
    assert page1["counts_by_kind"] == {"dataset_connection_candidate": 200, "snapshot_date_candidate": 200}
    assert len(page1["review_items"]) == 10
    assert all("apply_op" in item for item in page1["review_items"])
    snap_reads_p1 = [s for s in page1_selects if "metadata_snapshots" in s.lower()]
    assert len(snap_reads_p1) <= 2, f"Expected O(1) snapshot SELECTs, got {len(snap_reads_p1)}"
    assert len(page1_selects) <= 15, f"Expected bounded SELECTs on page 1, got {len(page1_selects)}"

    assert scoped["total"] == 1
    assert all("apply_op" in col for col in scoped["review_items"][0]["basis"]["columns"])
    snap_reads_scoped = [s for s in scoped_selects if "metadata_snapshots" in s.lower()]
    assert len(snap_reads_scoped) <= 2, f"Expected O(1) snapshot SELECTs, got {len(snap_reads_scoped)}"
    assert len(scoped_selects) <= 15, f"Expected bounded SELECTs on scoped query, got {len(scoped_selects)}"


def test_fix2_native_import_missing_connection_keeps_dataset_source_locator(mcp_client):  # noqa: F811
    """P3: Native import DatasetConnection warning must not hijack element_sources away from /draft/datasets/0."""
    _clear_workspace_connections(mcp_client)
    _seed_tables(mcp_client, "演练沙盘", "mysql", "demo", [
        {"name": "fiction_orders", "primary_key": ["id"], "columns": [{"name": "id", "type": "VARCHAR(32)"}]},
    ])
    ds_id = str(uuid4())
    native_doc = {
        "format": "ontofoundry",
        "schema_version": "core-1",
        "exported_at": "2026-12-03T00:00:00Z",
        "connection_names": {ds_id: "原始账务库"},
        "draft": {
            "schema_version": "core-1",
            "workspace_id": WID,
            "object_types": [],
            "properties": [],
            "link_types": [],
            "rules": [],
            "metrics": [],
            "datasets": [{
                "id": ds_id,
                "name": "fiction_orders",
                "source_kind": "table",
                "schema_name": "demo",
                "table_name": "fiction_orders",
            }],
            "mappings": [],
            "value_types": [],
            "actions": [],
        },
    }
    raw = json.dumps(native_doc, ensure_ascii=False, indent=2).encode()
    preview = preview_import(mcp_client, WID, raw, "ontofoundry-core-1", prepare=False)
    src = preview["element_sources"][ds_id]
    assert src["source_path"] == "/draft/datasets/0", src
    assert "fiction_orders" in src["quote"], src

    # Confirmed session still preserves declared connection '原始账务库' and never suggests '演练沙盘'.
    confirmed = confirm_import(mcp_client, WID, preview)
    assert confirmed.status_code == 200, confirmed.text
    sid = confirmed.json()["session_id"]
    rev = _call(mcp_client, "list_changes", {
        "session_id": sid, "view": "review", "review_kind": "dataset_connection_candidate",
    })["structuredContent"]
    [item] = rev["review_items"]
    assert item["candidates"] == [] and "apply_op" not in item
    assert item["basis"]["declared_connection_name"] == "原始账务库"
