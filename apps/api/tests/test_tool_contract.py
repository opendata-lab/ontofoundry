"""Unit tests for the slimmed modeling write-tool contract, unified errors, and review link candidates."""

from __future__ import annotations

import json
from uuid import uuid4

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
from test_modeling_mcp import WID, _call, _seed_tables, mcp_client  # noqa: F401


def _assert_business_rejection(
    res: dict, *, expected_code: str | None = None, require_fix: bool = True
) -> dict:
    assert res["isError"] is False, res
    sc = res["structuredContent"]
    assert sc["ok"] is False, sc
    assert isinstance(sc.get("errors"), list) and sc["errors"], sc
    for err in sc["errors"]:
        assert isinstance(err.get("path"), str) and err["path"], err
        assert isinstance(err.get("code"), str) and err["code"], err
        assert isinstance(err.get("message"), str) and err["message"], err
        if require_fix:
            assert isinstance(err.get("fix"), str) and err["fix"], err
        if "candidates" in err:
            assert isinstance(err["candidates"], list)
            assert 1 <= len(err["candidates"]) <= 10, err
    if expected_code is not None:
        assert sc["errors"][0]["code"] == expected_code or sc["code"] == expected_code, sc
    return sc


def test_data_join_minimal_inference_same_batch_and_explicit_override(mcp_client):  # noqa: F811
    """Omitted kind/source_key/target_key infer cleanly in same-batch client_ref ops;
    different column name falls back to unique same-width key; mapping_key wins over equivalent unique property."""
    session = create_session(mcp_client)
    conn_id = _seed_tables(
        mcp_client,
        "星港订单库",
        "doris",
        "dw_sales",
        [
            {
                "name": "dwd_orders",
                "primary_key": ["order_id"],
                "foreign_keys": [],
                "columns": [
                    {"name": "order_id", "type": "VARCHAR(32)", "nullable": False},
                    {"name": "customer_code", "type": "VARCHAR(32)", "nullable": True},
                    {"name": "buyer_code", "type": "VARCHAR(32)", "nullable": True},
                ],
            },
            {
                "name": "dim_customers",
                "primary_key": ["customer_code"],
                "foreign_keys": [],
                "columns": [
                    {"name": "customer_code", "type": "VARCHAR(32)", "nullable": False},
                ],
            },
        ],
    )

    ops = [
        {
            "operation": "create",
            "target_kind": "link_type",
            "client_ref": "lnk_order_customer",
            "fields": {
                "name": "belongs_to_customer",
                "source_type_id": {"client_ref": "ord"},
                "target_type_id": {"client_ref": "cust"},
                "multiplicity": "many_to_one",
                "data_join": {
                    "dataset_id": {"client_ref": "ord_ds"},
                    "source_columns": ["order_id"],
                    "target_columns": ["customer_code"],
                },
            },
        },
        {
            "operation": "create",
            "target_kind": "link_type",
            "client_ref": "lnk_order_buyer",
            "fields": {
                "name": "ordered_by_buyer",
                "source_type_id": {"client_ref": "ord"},
                "target_type_id": {"client_ref": "cust"},
                "multiplicity": "many_to_one",
                "data_join": {
                    "dataset_id": {"client_ref": "ord_ds"},
                    "source_columns": ["order_id"],
                    "target_columns": ["buyer_code"],
                },
            },
        },
        {
            "operation": "create",
            "target_kind": "link_type",
            "client_ref": "lnk_direct_no_kind",
            "fields": {
                "name": "direct_customer_ref",
                "source_type_id": {"client_ref": "ord"},
                "target_type_id": {"client_ref": "cust"},
                "multiplicity": "many_to_one",
                "data_join": {
                    "source_property_ids": [{"client_ref": "ord_cust_prop"}],
                    "target_property_ids": [{"client_ref": "cust_code_prop"}],
                },
            },
        },
        {"operation": "create", "target_kind": "object_type", "client_ref": "ord", "fields": {"name": "fiction_order_t"}},
        {"operation": "create", "target_kind": "object_type", "client_ref": "cust", "fields": {"name": "fiction_customer_t"}},
        {
            "operation": "create",
            "target_kind": "property",
            "client_ref": "ord_id_prop",
            "fields": {"owner_type_id": {"client_ref": "ord"}, "name": "order_id", "value_kind": "string", "required": True, "identifier": True, "unique": True},
        },
        {
            "operation": "create",
            "target_kind": "property",
            "client_ref": "ord_cust_prop",
            "fields": {"owner_type_id": {"client_ref": "ord"}, "name": "customer_code_ref", "value_kind": "string"},
        },
        {
            "operation": "create",
            "target_kind": "property",
            "client_ref": "cust_code_prop",
            "fields": {"owner_type_id": {"client_ref": "cust"}, "name": "customer_code", "value_kind": "string", "required": True, "identifier": True, "unique": True},
        },
        {
            "operation": "create",
            "target_kind": "dataset",
            "client_ref": "ord_ds",
            "fields": {"name": "dwd_orders_ds", "source_kind": "table", "connection_id": conn_id, "schema_name": "dw_sales", "table_name": "dwd_orders"},
        },
        {
            "operation": "create",
            "target_kind": "dataset",
            "client_ref": "cust_ds",
            "fields": {"name": "dim_customers_ds", "source_kind": "table", "connection_id": conn_id, "schema_name": "dw_sales", "table_name": "dim_customers"},
        },
        {
            "operation": "create",
            "target_kind": "mapping",
            "fields": {
                "type_id": {"client_ref": "ord"},
                "binding_mode": "independent",
                "sources": [{"id": "main", "dataset_id": {"client_ref": "ord_ds"}, "key_columns": ["order_id"]}],
                "fields": {
                    "order_id": {"kind": "column", "source_id": "main", "column": "order_id"},
                    "customer_code_ref": {"kind": "column", "source_id": "main", "column": "customer_code"},
                },
            },
        },
        {
            "operation": "create",
            "target_kind": "mapping",
            "fields": {
                "type_id": {"client_ref": "cust"},
                "binding_mode": "independent",
                "sources": [{"id": "main", "dataset_id": {"client_ref": "cust_ds"}, "key_columns": ["customer_code"]}],
                "fields": {"customer_code": {"kind": "column", "source_id": "main", "column": "customer_code"}},
            },
        },
    ]

    res = _call(mcp_client, "apply_changes", {"session_id": session["id"], "ops": ops})
    assert res["isError"] is False
    sc = res["structuredContent"]
    assert sc["ok"] is True, sc
    by_ref = {w["client_ref"]: w["target_id"] for w in sc["written"] if w.get("client_ref")}

    lnk1 = _call(mcp_client, "get_element", {"session_id": session["id"], "id": by_ref["lnk_order_customer"]})["structuredContent"]["definition"]
    assert lnk1["data_join"] == {
        "kind": "mapping_table",
        "dataset_id": by_ref["ord_ds"],
        "source_columns": ["order_id"],
        "target_columns": ["customer_code"],
        "source_key": {"kind": "mapping_key"},
        "target_key": {"kind": "mapping_key"},
    }

    lnk2 = _call(mcp_client, "get_element", {"session_id": session["id"], "id": by_ref["lnk_order_buyer"]})["structuredContent"]["definition"]
    assert lnk2["data_join"]["target_key"] == {"kind": "mapping_key"}

    lnk3 = _call(mcp_client, "get_element", {"session_id": session["id"], "id": by_ref["lnk_direct_no_kind"]})["structuredContent"]["definition"]
    assert lnk3["data_join"] == {
        "kind": "direct",
        "source_property_ids": [by_ref["ord_cust_prop"]],
        "target_property_ids": [by_ref["cust_code_prop"]],
    }

    # Explicit properties key is preserved while omitted source_key is still inferred.
    explicit = _call(
        mcp_client,
        "apply_changes",
        {
            "session_id": session["id"],
            "ops": [
                {
                    "operation": "patch",
                    "target_kind": "link_type",
                    "target_id": by_ref["lnk_order_customer"],
                    "fields": {
                        "data_join": {
                            "dataset_id": by_ref["ord_ds"],
                            "source_columns": ["order_id"],
                            "target_columns": ["customer_code"],
                            "target_key": {"kind": "properties", "property_ids": [by_ref["cust_code_prop"]]},
                        }
                    },
                }
            ],
        },
    )["structuredContent"]
    assert explicit["ok"] is True, explicit
    lnk1_after = _call(mcp_client, "get_element", {"session_id": session["id"], "id": by_ref["lnk_order_customer"]})["structuredContent"]["definition"]
    assert lnk1_after["data_join"]["source_key"] == {"kind": "mapping_key"}
    assert lnk1_after["data_join"]["target_key"] == {"kind": "properties", "property_ids": [by_ref["cust_code_prop"]]}


def test_data_join_inference_ambiguity_composite_order_and_missing_column(mcp_client):  # noqa: F811
    """Verify exact bound-column match, ambiguity listing available keys, composite identifier
    column reordering, and missing column candidates."""
    session = create_session(mcp_client)
    conn_id = _seed_tables(
        mcp_client,
        "星港校验库",
        "mysql",
        "dw_chk",
        [
            {
                "name": "fact_event",
                "primary_key": ["event_id"],
                "foreign_keys": [],
                "columns": [
                    {"name": "event_id", "type": "VARCHAR(32)", "nullable": False},
                    {"name": "acct_code", "type": "VARCHAR(32)", "nullable": True},
                    {"name": "ambig_ref", "type": "VARCHAR(32)", "nullable": True},
                    {"name": "tenant_id", "type": "VARCHAR(32)", "nullable": True},
                    {"name": "shop_no", "type": "VARCHAR(32)", "nullable": True},
                ],
            },
            {
                "name": "dim_account",
                "primary_key": ["acct_id"],
                "foreign_keys": [],
                "columns": [
                    {"name": "acct_id", "type": "VARCHAR(32)", "nullable": False},
                    {"name": "acct_code", "type": "VARCHAR(32)", "nullable": False},
                ],
            },
            {
                "name": "dim_shop_comp",
                "primary_key": ["tenant_id", "shop_no"],
                "foreign_keys": [],
                "columns": [
                    {"name": "tenant_id", "type": "VARCHAR(32)", "nullable": False},
                    {"name": "shop_no", "type": "VARCHAR(32)", "nullable": False},
                ],
            },
        ],
    )

    setup = _call(
        mcp_client,
        "apply_changes",
        {
            "session_id": session["id"],
            "ops": [
                {"operation": "create", "target_kind": "object_type", "client_ref": "evt", "fields": {"name": "fiction_event"}},
                {"operation": "create", "target_kind": "object_type", "client_ref": "acct", "fields": {"name": "fiction_account"}},
                {"operation": "create", "target_kind": "object_type", "client_ref": "shop", "fields": {"name": "fiction_comp_shop"}},
                {"operation": "create", "target_kind": "property", "client_ref": "p_evt_id", "fields": {"owner_type_id": {"client_ref": "evt"}, "name": "event_id", "value_kind": "string", "required": True, "identifier": True, "unique": True}},
                {"operation": "create", "target_kind": "property", "client_ref": "p_acct_id", "fields": {"owner_type_id": {"client_ref": "acct"}, "name": "acct_id", "value_kind": "string", "required": True, "identifier": True, "unique": True}},
                {"operation": "create", "target_kind": "property", "client_ref": "p_acct_code", "fields": {"owner_type_id": {"client_ref": "acct"}, "name": "acct_code", "value_kind": "string", "unique": True}},
                {"operation": "create", "target_kind": "property", "client_ref": "p_tenant", "fields": {"owner_type_id": {"client_ref": "shop"}, "name": "tenant_id", "value_kind": "string", "required": True, "identifier": True}},
                {"operation": "create", "target_kind": "property", "client_ref": "p_shop_no", "fields": {"owner_type_id": {"client_ref": "shop"}, "name": "shop_no", "value_kind": "string", "required": True, "identifier": True}},
                {"operation": "create", "target_kind": "dataset", "client_ref": "ds_evt", "fields": {"name": "ds_fact_event", "source_kind": "table", "connection_id": conn_id, "schema_name": "dw_chk", "table_name": "fact_event"}},
                {"operation": "create", "target_kind": "dataset", "client_ref": "ds_acct", "fields": {"name": "ds_dim_account", "source_kind": "table", "connection_id": conn_id, "schema_name": "dw_chk", "table_name": "dim_account"}},
                {"operation": "create", "target_kind": "dataset", "client_ref": "ds_shop", "fields": {"name": "ds_dim_shop_comp", "source_kind": "table", "connection_id": conn_id, "schema_name": "dw_chk", "table_name": "dim_shop_comp"}},
                {"operation": "create", "target_kind": "mapping", "fields": {"type_id": {"client_ref": "evt"}, "binding_mode": "independent", "sources": [{"id": "main", "dataset_id": {"client_ref": "ds_evt"}, "key_columns": ["event_id"]}], "fields": {"event_id": {"kind": "column", "source_id": "main", "column": "event_id"}}}},
                {"operation": "create", "target_kind": "mapping", "fields": {"type_id": {"client_ref": "acct"}, "binding_mode": "independent", "sources": [{"id": "main", "dataset_id": {"client_ref": "ds_acct"}, "key_columns": ["acct_id"]}], "fields": {"acct_id": {"kind": "column", "source_id": "main", "column": "acct_id"}, "acct_code": {"kind": "column", "source_id": "main", "column": "acct_code"}}}},
                {"operation": "create", "target_kind": "mapping", "fields": {"type_id": {"client_ref": "shop"}, "binding_mode": "independent", "sources": [{"id": "main", "dataset_id": {"client_ref": "ds_shop"}, "key_columns": ["tenant_id", "shop_no"]}], "fields": {"tenant_id": {"kind": "column", "source_id": "main", "column": "tenant_id"}, "shop_no": {"kind": "column", "source_id": "main", "column": "shop_no"}}}},
            ],
        },
    )["structuredContent"]
    assert setup["ok"] is True, setup
    ids = {w["client_ref"]: w["target_id"] for w in setup["written"] if w.get("client_ref")}

    # 1. Exact bound-column match selects unique property acct_code even when acct_id is mapping_key.
    exact_res = _call(
        mcp_client,
        "apply_changes",
        {
            "session_id": session["id"],
            "ops": [
                {
                    "operation": "create",
                    "target_kind": "link_type",
                    "fields": {
                        "name": "event_account_code",
                        "source_type_id": ids["evt"],
                        "target_type_id": ids["acct"],
                        "multiplicity": "many_to_one",
                        "data_join": {"dataset_id": ids["ds_evt"], "source_columns": ["event_id"], "target_columns": ["acct_code"]},
                    },
                }
            ],
        },
    )["structuredContent"]
    assert exact_res["ok"] is True, exact_res
    lnk = _call(mcp_client, "get_element", {"session_id": session["id"], "id": exact_res["written"][0]["target_id"]})["structuredContent"]["definition"]
    assert lnk["data_join"]["target_key"] == {"kind": "properties", "property_ids": [ids["p_acct_code"]]}

    # 2. Ambiguous non-matching column name when target has 2 distinct width-1 unique keys.
    ambig_res = _call(
        mcp_client,
        "apply_changes",
        {
            "session_id": session["id"],
            "ops": [
                {
                    "operation": "create",
                    "target_kind": "link_type",
                    "fields": {
                        "name": "event_account_ambig",
                        "source_type_id": ids["evt"],
                        "target_type_id": ids["acct"],
                        "multiplicity": "many_to_one",
                        "data_join": {"dataset_id": ids["ds_evt"], "source_columns": ["event_id"], "target_columns": ["ambig_ref"]},
                    },
                }
            ],
        },
    )
    sc = _assert_business_rejection(ambig_res, expected_code="data_join_key_ambiguous")
    assert sc["errors"][0]["path"] == "/ops/0/fields/data_join/target_key"
    assert len(sc["errors"][0]["candidates"]) == 2

    # 3. Width mismatch (1 col against width-2 composite key) -> not found with available key candidate.
    width_fail = _call(
        mcp_client,
        "apply_changes",
        {
            "session_id": session["id"],
            "ops": [
                {
                    "operation": "create",
                    "target_kind": "link_type",
                    "fields": {
                        "name": "event_shop_partial",
                        "source_type_id": ids["evt"],
                        "target_type_id": ids["shop"],
                        "multiplicity": "many_to_one",
                        "data_join": {"dataset_id": ids["ds_evt"], "source_columns": ["event_id"], "target_columns": ["shop_no"]},
                    },
                }
            ],
        },
    )
    sc = _assert_business_rejection(width_fail, expected_code="data_join_key_not_found")
    assert sc["errors"][0]["path"] == "/ops/0/fields/data_join/target_key"
    assert sc["errors"][0]["candidates"]

    # 4. Composite key exact order -> mapping_key; reversed order -> rejected with expected order;
    #    different column name set -> rejected as ambiguous (no width fallback for composite keys).
    comp_ok = _call(
        mcp_client,
        "apply_changes",
        {
            "session_id": session["id"],
            "ops": [
                {
                    "operation": "create",
                    "target_kind": "link_type",
                    "client_ref": "lnk_comp_main",
                    "fields": {
                        "name": "event_shop_ordered",
                        "source_type_id": ids["evt"],
                        "target_type_id": ids["shop"],
                        "multiplicity": "many_to_one",
                        "data_join": {"dataset_id": ids["ds_evt"], "source_columns": ["event_id"], "target_columns": ["tenant_id", "shop_no"]},
                    },
                },
            ],
        },
    )["structuredContent"]
    assert comp_ok["ok"] is True, comp_ok
    main_join = _call(mcp_client, "get_element", {"session_id": session["id"], "id": comp_ok["written"][0]["target_id"]})["structuredContent"]["definition"]["data_join"]
    assert main_join["target_key"] == {"kind": "mapping_key"}

    comp_rev = _call(
        mcp_client,
        "apply_changes",
        {
            "session_id": session["id"],
            "ops": [
                {
                    "operation": "create",
                    "target_kind": "link_type",
                    "fields": {
                        "name": "event_shop_reversed",
                        "source_type_id": ids["evt"],
                        "target_type_id": ids["shop"],
                        "multiplicity": "many_to_one",
                        "data_join": {"dataset_id": ids["ds_evt"], "source_columns": ["event_id"], "target_columns": ["shop_no", "tenant_id"]},
                    },
                },
            ],
        },
    )
    sc = _assert_business_rejection(comp_rev, expected_code="data_join_key_order_mismatch")
    assert sc["errors"][0]["path"] == "/ops/0/fields/data_join/target_columns"
    assert "['tenant_id', 'shop_no']" in sc["errors"][0]["fix"]
    assert "显式" not in sc["errors"][0]["fix"]

    # Explicit mapping_key with reversed composite columns must ALSO be rejected by core _join.
    comp_rev_explicit = _call(
        mcp_client,
        "apply_changes",
        {
            "session_id": session["id"],
            "ops": [
                {
                    "operation": "create",
                    "target_kind": "link_type",
                    "fields": {
                        "name": "event_shop_reversed_explicit",
                        "source_type_id": ids["evt"],
                        "target_type_id": ids["shop"],
                        "multiplicity": "many_to_one",
                        "data_join": {
                            "kind": "mapping_table",
                            "dataset_id": ids["ds_evt"],
                            "source_columns": ["event_id"],
                            "target_columns": ["shop_no", "tenant_id"],
                            "source_key": {"kind": "mapping_key"},
                            "target_key": {"kind": "mapping_key"},
                        },
                    },
                },
            ],
        },
    )
    sc = _assert_business_rejection(comp_rev_explicit, expected_code="data_join_key_order_mismatch")
    assert sc["errors"][0]["path"] == "/ops/0/fields/data_join/target_columns"
    assert "['tenant_id', 'shop_no']" in sc["errors"][0]["fix"]

    comp_diff = _call(
        mcp_client,
        "apply_changes",
        {
            "session_id": session["id"],
            "ops": [
                {
                    "operation": "create",
                    "target_kind": "link_type",
                    "fields": {
                        "name": "event_shop_diff_names",
                        "source_type_id": ids["evt"],
                        "target_type_id": ids["shop"],
                        "multiplicity": "many_to_one",
                        "data_join": {"dataset_id": ids["ds_evt"], "source_columns": ["event_id"], "target_columns": ["acct_code", "ambig_ref"]},
                    },
                },
            ],
        },
    )
    sc = _assert_business_rejection(comp_diff, expected_code="data_join_key_ambiguous")
    assert sc["errors"][0]["path"] == "/ops/0/fields/data_join/target_key"
    assert sc["errors"][0]["candidates"]

    # 5. Non-existent column returns column_not_found + actual columns as candidates.
    missing_col = _call(
        mcp_client,
        "apply_changes",
        {
            "session_id": session["id"],
            "ops": [
                {
                    "operation": "create",
                    "target_kind": "link_type",
                    "fields": {
                        "name": "event_missing_col",
                        "source_type_id": ids["evt"],
                        "target_type_id": ids["shop"],
                        "multiplicity": "many_to_one",
                        "data_join": {
                            "dataset_id": ids["ds_evt"],
                            "source_columns": ["event_id"],
                            "target_columns": ["tenant_id", "nonexistent_col"],
                            "target_key": {"kind": "mapping_key"},
                        },
                    },
                }
            ],
        },
    )
    sc = _assert_business_rejection(missing_col, expected_code="column_not_found")
    assert sc["errors"][0]["path"] == "/ops/0/fields/data_join/target_columns/1"
    assert "shop_no" in sc["errors"][0]["candidates"]


def test_metric_ergonomics_column_ref_operator_count_and_candidates(mcp_client):  # noqa: F811
    """Metric ColumnReference inherits dataset_id; bare string, invalid operator (gte),
    count+measure, dataset mismatch, and missing column return actionable field errors."""
    session = create_session(mcp_client)
    conn_id = _seed_tables(
        mcp_client,
        "星港指标库",
        "doris",
        "dw_met",
        [
            {
                "name": "fact_sales",
                "primary_key": ["sale_id"],
                "columns": [
                    {"name": "sale_id", "type": "VARCHAR(32)", "nullable": False},
                    {"name": "pay_amount", "type": "DECIMAL(12,2)", "nullable": False},
                    {"name": "order_status", "type": "VARCHAR(32)", "nullable": False},
                    {"name": "order_date", "type": "DATE", "nullable": False},
                ],
            }
        ],
    )
    ds_res = _call(
        mcp_client,
        "apply_changes",
        {
            "session_id": session["id"],
            "ops": [
                {
                    "operation": "create",
                    "target_kind": "dataset",
                    "client_ref": "sales_ds",
                    "fields": {"name": "fact_sales_ds", "source_kind": "table", "connection_id": conn_id, "schema_name": "dw_met", "table_name": "fact_sales"},
                },
                {
                    "operation": "create",
                    "target_kind": "metric",
                    "client_ref": "m_paid",
                    "fields": {
                        "name": "paid_sales_sum",
                        "kind": "simple",
                        "dataset_id": {"client_ref": "sales_ds"},
                        "aggregation": "sum",
                        "measure": {"column": "pay_amount"},
                        "time_field": {"column": "order_date"},
                        "filters": [
                            {"column": {"column": "pay_amount"}, "operator": "ge", "values": [100]},
                            {"column": {"column": "order_status"}, "operator": "in", "values": ["paid", "completed"]},
                        ],
                    },
                },
            ],
        },
    )["structuredContent"]
    assert ds_res["ok"] is True, ds_res
    by_ref = {w["client_ref"]: w["target_id"] for w in ds_res["written"]}
    ds_id = by_ref["sales_ds"]
    metric = _call(mcp_client, "get_element", {"session_id": session["id"], "id": by_ref["m_paid"]})["structuredContent"]["definition"]
    assert metric["measure"] == {"dataset_id": ds_id, "column": "pay_amount"}
    assert metric["time_field"] == {"dataset_id": ds_id, "column": "order_date"}
    assert metric["filters"][0]["column"] == {"dataset_id": ds_id, "column": "pay_amount"}

    # 1. Bare string column in filters[].column -> minimal object fix.
    bare_res = _call(
        mcp_client,
        "apply_changes",
        {
            "session_id": session["id"],
            "ops": [
                {
                    "operation": "create",
                    "target_kind": "metric",
                    "fields": {
                        "name": "m_bare_col",
                        "kind": "simple",
                        "dataset_id": ds_id,
                        "aggregation": "count",
                        "filters": [{"column": "order_status", "operator": "eq", "values": ["paid"]}],
                    },
                }
            ],
        },
    )
    sc = _assert_business_rejection(bare_res, expected_code="invalid_column_reference")
    assert sc["errors"][0]["path"] == "/ops/0/fields/filters/0/column"
    assert '{"column": "order_status"}' in sc["errors"][0]["fix"]

    # 2. Invalid operator 'gte' -> rejected (no auto-mapping), lists legal operators + candidates (<= 10).
    op_res = _call(
        mcp_client,
        "apply_changes",
        {
            "session_id": session["id"],
            "ops": [
                {
                    "operation": "create",
                    "target_kind": "metric",
                    "fields": {
                        "name": "m_bad_op",
                        "kind": "simple",
                        "dataset_id": ds_id,
                        "aggregation": "count",
                        "filters": [{"column": {"column": "pay_amount"}, "operator": "gte", "values": [100]}],
                    },
                }
            ],
        },
    )
    sc = _assert_business_rejection(op_res, expected_code="invalid_operator")
    assert sc["errors"][0]["path"] == "/ops/0/fields/filters/0/operator"
    assert "ge" in sc["errors"][0]["fix"] and "not_null" in sc["errors"][0]["fix"]
    assert "ge" in sc["errors"][0]["candidates"]
    assert len(sc["errors"][0]["candidates"]) <= 10

    # 3. count + measure -> points to measure and explains row count / count_distinct / expression.
    cnt_res = _call(
        mcp_client,
        "apply_changes",
        {
            "session_id": session["id"],
            "ops": [
                {
                    "operation": "create",
                    "target_kind": "metric",
                    "fields": {
                        "name": "m_count_measure",
                        "kind": "simple",
                        "dataset_id": ds_id,
                        "aggregation": "count",
                        "measure": {"column": "sale_id"},
                    },
                }
            ],
        },
    )
    sc = _assert_business_rejection(cnt_res, expected_code="count_with_measure")
    assert sc["errors"][0]["path"] == "/ops/0/fields/measure"
    assert "count_distinct" in sc["errors"][0]["fix"] and "expression" in sc["errors"][0]["fix"]

    # 4. Explicit mismatched dataset_id in filter -> points to filters/0/column/dataset_id.
    other_ds_id = session["draft"]["datasets"][0]["id"]
    mismatch_res = _call(
        mcp_client,
        "apply_changes",
        {
            "session_id": session["id"],
            "ops": [
                {
                    "operation": "create",
                    "target_kind": "metric",
                    "fields": {
                        "name": "m_ds_mismatch",
                        "kind": "simple",
                        "dataset_id": ds_id,
                        "aggregation": "count",
                        "filters": [{"column": {"dataset_id": other_ds_id, "column": "order_status"}, "operator": "eq", "values": ["paid"]}],
                    },
                }
            ],
        },
    )
    sc = _assert_business_rejection(mismatch_res, expected_code="dataset_mismatch")
    assert sc["errors"][0]["path"] == "/ops/0/fields/filters/0/column/dataset_id"

    # 5. Non-existent column in filter -> returns column_not_found with actual columns as candidates.
    missing_res = _call(
        mcp_client,
        "apply_changes",
        {
            "session_id": session["id"],
            "ops": [
                {
                    "operation": "create",
                    "target_kind": "metric",
                    "fields": {
                        "name": "m_missing_col",
                        "kind": "simple",
                        "dataset_id": ds_id,
                        "aggregation": "count",
                        "filters": [{"column": {"column": "pay_amt"}, "operator": "ge", "values": [10]}],
                    },
                }
            ],
        },
    )
    sc = _assert_business_rejection(missing_res, expected_code="column_not_found")
    assert sc["errors"][0]["path"] == "/ops/0/fields/filters/0/column/column"
    assert "pay_amount" in sc["errors"][0]["candidates"]


def test_add_objects_from_tables_bare_column_resolution_ambiguity_and_values_hint(mcp_client):  # noqa: F811
    """Bare column name in value_types[].columns[] auto-qualifies when unique across expanded
    properties, returns qualified candidates when ambiguous, and rejects object-array values."""
    session = create_session(mcp_client)
    _seed_tables(
        mcp_client,
        "星港零售值域库",
        "doris",
        "dw_vt",
        [
            {
                "name": "dim_shop",
                "primary_key": ["shop_id"],
                "columns": [
                    {"name": "shop_id", "type": "VARCHAR(32)", "nullable": False},
                    {"name": "shop_status", "type": "VARCHAR(32)", "nullable": False, "comment": "状态：active/closed"},
                    {"name": "common_status", "type": "VARCHAR(32)", "nullable": False},
                ],
            },
            {
                "name": "fact_bill",
                "primary_key": ["bill_id"],
                "columns": [
                    {"name": "bill_id", "type": "VARCHAR(32)", "nullable": False},
                    {"name": "common_status", "type": "VARCHAR(32)", "nullable": False},
                ],
            },
        ],
    )

    bad_vals = _call(
        mcp_client,
        "add_objects_from_tables",
        {
            "session_id": session["id"],
            "objects": [{"table": "dw_vt.dim_shop", "name": "vt_shop"}],
            "value_types": [{"name": "shop_status_vt", "columns": ["shop_status"], "values": [{"value": "active", "display_name": "营业中"}]}],
        },
    )
    sc = _assert_business_rejection(bad_vals)
    assert "标量数组" in sc["errors"][0]["fix"]

    ambig_col = _call(
        mcp_client,
        "add_objects_from_tables",
        {
            "session_id": session["id"],
            "objects": [{"table": "dw_vt.dim_shop", "name": "vt_shop"}, {"table": "dw_vt.fact_bill", "name": "vt_bill"}],
            "value_types": [{"name": "common_status_vt", "columns": ["common_status"], "values": ["open", "closed"]}],
        },
    )
    sc = _assert_business_rejection(ambig_col, expected_code="value_type_column_ambiguous")
    assert sc["errors"][0]["path"] == "/value_types/0/columns/0"
    assert sc["errors"][0]["candidates"] == ["vt_shop.common_status", "vt_bill.common_status"]

    ok_res = _call(
        mcp_client,
        "add_objects_from_tables",
        {
            "session_id": session["id"],
            "objects": [{"table": "dw_vt.dim_shop", "name": "vt_shop"}, {"table": "dw_vt.fact_bill", "name": "vt_bill"}],
            "value_types": [{"name": "shop_status_vt", "columns": ["shop_status"], "values": ["active", "closed"]}],
        },
    )["structuredContent"]
    assert ok_res["ok"] is True, ok_res
    shop_obj = next(o for o in ok_res["objects"] if o["name"] == "vt_shop")
    assert shop_obj["properties"]["shop_status"]["value_type_id"] == ok_res["value_types"][0]["value_type_id"]


def test_multi_element_graph_errors_attribute_to_all_relevant_ops(mcp_client):  # noqa: F811
    """A graph validation error involving multiple ops in the same batch must report all matching op indices."""
    session = create_session(mcp_client)
    res = _call(
        mcp_client,
        "apply_changes",
        {
            "session_id": session["id"],
            "ops": [
                {"operation": "create", "target_kind": "object_type", "fields": {"name": "fiction_dup_pair"}},
                {"operation": "create", "target_kind": "object_type", "fields": {"name": "fiction_other"}},
                {"operation": "create", "target_kind": "object_type", "fields": {"name": "fiction_dup_pair"}},
            ],
        },
    )
    sc = _assert_business_rejection(res, require_fix=False)
    paths = [e["path"] for e in sc["errors"]]
    assert "/ops/0/fields" in paths
    assert "/ops/2/fields" in paths
    assert "/ops/1/fields" not in paths


def test_review_link_join_candidates_draft_binding_pagination_and_disappear(mcp_client):  # noqa: F811
    """list_changes(view=review) yields link_join_candidate from draft bindings when source dataset
    contains columns matching a target key's bound columns, lists missing when insufficient,
    paginates, disappears after apply_changes, and re-validates on write."""
    session = create_session(mcp_client)
    conn_id = _seed_tables(
        mcp_client,
        "星港候选库",
        "doris",
        "dw_cand",
        [
            {
                "name": "fact_orders",
                "primary_key": ["order_id"],
                "foreign_keys": [],
                "columns": [
                    {"name": "order_id", "type": "VARCHAR(32)", "nullable": False},
                    {"name": "buyer_id", "type": "VARCHAR(32)", "nullable": True},
                    {"name": "tenant_id", "type": "VARCHAR(32)", "nullable": True},
                    {"name": "sku_no", "type": "VARCHAR(32)", "nullable": True},
                ],
            },
            {
                "name": "dim_buyers",
                "primary_key": ["buyer_id"],
                "foreign_keys": [],
                "columns": [{"name": "buyer_id", "type": "VARCHAR(32)", "nullable": False}],
            },
            {
                "name": "dim_skus",
                "primary_key": ["tenant_id", "sku_no"],
                "foreign_keys": [],
                "columns": [
                    {"name": "tenant_id", "type": "VARCHAR(32)", "nullable": False},
                    {"name": "sku_no", "type": "VARCHAR(32)", "nullable": False},
                ],
            },
        ],
    )

    setup = _call(
        mcp_client,
        "apply_changes",
        {
            "session_id": session["id"],
            "ops": [
                {"operation": "create", "target_kind": "object_type", "client_ref": "ord", "fields": {"name": "cand_order", "display_name": "候选订单"}},
                {"operation": "create", "target_kind": "object_type", "client_ref": "buyer", "fields": {"name": "cand_buyer", "display_name": "买家"}},
                {"operation": "create", "target_kind": "object_type", "client_ref": "sku", "fields": {"name": "cand_sku", "display_name": "商品SKU"}},
                {"operation": "create", "target_kind": "object_type", "client_ref": "unmapped_obj", "fields": {"name": "cand_unmapped", "display_name": "无表对象"}},
                {"operation": "create", "target_kind": "dataset", "client_ref": "ds_ord", "fields": {"name": "ds_cand_orders", "source_kind": "table", "connection_id": conn_id, "schema_name": "dw_cand", "table_name": "fact_orders"}},
                {"operation": "create", "target_kind": "dataset", "client_ref": "ds_buyer", "fields": {"name": "ds_cand_buyers", "source_kind": "table", "connection_id": conn_id, "schema_name": "dw_cand", "table_name": "dim_buyers"}},
                {"operation": "create", "target_kind": "dataset", "client_ref": "ds_sku", "fields": {"name": "ds_cand_skus", "source_kind": "table", "connection_id": conn_id, "schema_name": "dw_cand", "table_name": "dim_skus"}},
                {"operation": "create", "target_kind": "mapping", "fields": {"type_id": {"client_ref": "ord"}, "binding_mode": "independent", "sources": [{"id": "main", "dataset_id": {"client_ref": "ds_ord"}, "key_columns": ["order_id"]}], "fields": {}}},
                {"operation": "create", "target_kind": "mapping", "fields": {"type_id": {"client_ref": "buyer"}, "binding_mode": "independent", "sources": [{"id": "main", "dataset_id": {"client_ref": "ds_buyer"}, "key_columns": ["buyer_id"]}], "fields": {}}},
                {"operation": "create", "target_kind": "mapping", "fields": {"type_id": {"client_ref": "sku"}, "binding_mode": "independent", "sources": [{"id": "main", "dataset_id": {"client_ref": "ds_sku"}, "key_columns": ["tenant_id", "sku_no"]}], "fields": {}}},
                {"operation": "create", "target_kind": "link_type", "client_ref": "lnk_buyer", "fields": {"name": "order_buyer", "source_type_id": {"client_ref": "ord"}, "target_type_id": {"client_ref": "buyer"}, "multiplicity": "many_to_one"}},
                {"operation": "create", "target_kind": "link_type", "client_ref": "lnk_sku", "fields": {"name": "order_sku", "source_type_id": {"client_ref": "ord"}, "target_type_id": {"client_ref": "sku"}, "multiplicity": "many_to_one"}},
                {"operation": "create", "target_kind": "link_type", "client_ref": "lnk_missing", "fields": {"name": "order_unmapped", "source_type_id": {"client_ref": "ord"}, "target_type_id": {"client_ref": "unmapped_obj"}, "multiplicity": "many_to_one"}},
            ],
        },
    )["structuredContent"]
    assert setup["ok"] is True, setup
    ids = {w["client_ref"]: w["target_id"] for w in setup["written"] if w.get("client_ref")}

    collected = []
    page_no = 1
    while True:
        page = _call(
            mcp_client,
            "list_changes",
            {"session_id": session["id"], "view": "review", "limit": 2, "page": page_no},
        )["structuredContent"]
        collected.extend(page["review_items"])
        if page["remaining"] == 0:
            break
        page_no += 1
    by_target = {item["target_id"]: item for item in collected if item["kind"] == "link_join_candidate"}

    buyer_cand = by_target[ids["lnk_buyer"]]["candidates"][0]
    assert buyer_cand["dataset_id"] == ids["ds_ord"]
    assert buyer_cand["source_columns"] == ["order_id"]
    assert buyer_cand["target_columns"] == ["buyer_id"]
    assert buyer_cand["source_key"] == {"kind": "mapping_key"}
    assert buyer_cand["target_key"] == {"kind": "mapping_key"}
    assert buyer_cand["basis"]["summary"] == "依据：列名与目标键绑定列相同"

    sku_cand = by_target[ids["lnk_sku"]]["candidates"][0]
    assert sku_cand["source_columns"] == ["order_id"]
    assert sku_cand["target_columns"] == ["tenant_id", "sku_no"]
    assert sku_cand["basis"]["summary"] == "依据：列名与目标键绑定列相同"

    missing_item = by_target[ids["lnk_missing"]]
    assert missing_item["candidates"] == []
    assert missing_item["missing"]

    # Submitting candidate succeeds and removes it from review.
    applied = _call(
        mcp_client,
        "apply_changes",
        {
            "session_id": session["id"],
            "ops": [
                {
                    "operation": "patch",
                    "target_kind": "link_type",
                    "target_id": ids["lnk_buyer"],
                    "fields": {
                        "data_join": {
                            "dataset_id": buyer_cand["dataset_id"],
                            "source_columns": buyer_cand["source_columns"],
                            "target_columns": buyer_cand["target_columns"],
                        }
                    },
                }
            ],
        },
    )["structuredContent"]
    assert applied["ok"] is True, applied
    after_review = _call(
        mcp_client,
        "list_changes",
        {"session_id": session["id"], "view": "review", "element_id": ids["lnk_buyer"]},
    )["structuredContent"]
    assert after_review["review_items"] == []

    # Write re-validates tampered candidate column.
    tampered = _call(
        mcp_client,
        "apply_changes",
        {
            "session_id": session["id"],
            "ops": [
                {
                    "operation": "patch",
                    "target_kind": "link_type",
                    "target_id": ids["lnk_sku"],
                    "fields": {
                        "data_join": {
                            "dataset_id": ids["ds_ord"],
                            "source_columns": ["order_id"],
                            "target_columns": ["tenant_id", "wrong_col"],
                            "target_key": {"kind": "mapping_key"},
                        }
                    },
                }
            ],
        },
    )
    _assert_business_rejection(tampered, expected_code="column_not_found")
    assert str(uuid4()) not in by_target


def test_review_import_candidate_uses_to_physical_columns_and_flags_conflict(mcp_client):  # noqa: F811
    """Regression #2 (P1): Ossie import declaring orders.customer_id -> customers.legacy_id must
    resolve target_key to legacy_id (not mapping_key customer_id), and report conflict with no
    submittable candidate when legacy_id is not a declared key on customer."""
    orders = ossie_dataset(
        "f_orders",
        source="f_imp.f_orders",
        primary_key=["order_id"],
        fields=[ossie_field("order_id"), ossie_field("customer_id")],
    )
    customers = ossie_dataset(
        "f_customers",
        source="f_imp.f_customers",
        primary_key=["customer_id"],
        fields=[ossie_field("customer_id"), ossie_field("legacy_id")],
    )
    mapping = ossie_ontology_map([orders, customers], concepts=[
        ossie_mapped_concept("f_customer", "f_customers.customer_id", [
            ossie_property_mapping("legacy_id", "f_customers.legacy_id"),
        ]),
        ossie_mapped_concept("f_order", "f_orders.order_id", [
            {
                "relationship": "customer",
                "object_mapping": {"concept": "f_customer", "expression": "f_orders.customer_id"},
            },
        ]),
    ])
    mapping["semantic_model"]["relationships"] = [{
        "name": "f_order_customer_legacy",
        "from": "f_orders",
        "to": "f_customers",
        "from_columns": ["customer_id"],
        "to_columns": ["legacy_id"],
    }]
    source = ossie_document(
        ossie_entity("f_customer", identify_by=["customer_id"], relationships=[
            ossie_rel("customer_id", "String"),
            ossie_rel("legacy_id", "String"),
        ]),
        ossie_entity("f_order", identify_by=["order_id"], relationships=[
            ossie_rel("order_id", "String"),
            ossie_rel("customer", "f_customer", source="f_order", multiplicity="ManyToOne"),
        ]),
        ontology_mappings=[mapping],
    )
    _seed_tables(mcp_client, "虚构导入核对源", "mysql", "f_imp", [
        {"name": "f_orders", "primary_key": ["order_id"], "columns": [{"name": "order_id", "type": "VARCHAR(32)"}, {"name": "customer_id", "type": "VARCHAR(32)"}]},
        {"name": "f_customers", "primary_key": ["customer_id"], "columns": [{"name": "customer_id", "type": "VARCHAR(32)"}, {"name": "legacy_id", "type": "VARCHAR(32)"}]},
    ])
    preview = preview_import(mcp_client, WID, json.dumps(source).encode(), "ossie", prepare=False)
    confirmed = confirm_import(mcp_client, WID, preview)
    assert confirmed.status_code == 200, confirmed.text
    sid = confirmed.json()["session_id"]
    draft = mcp_client.get(f"/api/v1/workspaces/{WID}/sessions/{sid}").json()["draft"]
    link = next(lk for lk in draft["link_types"] if lk["name"] == "customer")
    legacy_prop = next(p for p in draft["properties"] if p["name"] == "legacy_id")

    # 1. Before legacy_id is declared unique -> conflict with draft keys, NO false mapping_key candidate!
    rev_conflict = _call(mcp_client, "list_changes", {"session_id": sid, "view": "review", "element_id": link["id"]})["structuredContent"]
    cand_item = next(i for i in rev_conflict["review_items"] if i["kind"] == "link_join_candidate")
    assert cand_item["candidates"] == [], cand_item
    assert any("冲突" in m for m in cand_item["missing"]), cand_item

    # 2. Mark legacy_id unique -> candidate resolves target_key to legacy_id property (NOT mapping_key).
    patched = _call(mcp_client, "apply_changes", {
        "session_id": sid,
        "ops": [{"operation": "patch", "target_kind": "property", "target_id": legacy_prop["id"], "fields": {"unique": True}}],
    })["structuredContent"]
    assert patched["ok"] is True, patched
    rev_ok = _call(mcp_client, "list_changes", {"session_id": sid, "view": "review", "element_id": link["id"]})["structuredContent"]
    cand_item = next(i for i in rev_ok["review_items"] if i["kind"] == "link_join_candidate")
    assert len(cand_item["candidates"]) == 1, cand_item
    assert cand_item["candidates"][0]["target_columns"] == ["customer_id"]
    assert cand_item["candidates"][0]["target_key"] == {"kind": "properties", "property_ids": [legacy_prop["id"]]}


def test_review_draft_candidate_ignores_secondary_source_homonym_key(mcp_client):  # noqa: F811
    """Regression #3 (P2): Secondary source table sharing column name 'id' with main source key_columns
    must not be emitted as a draft-binding join candidate."""
    session = create_session(mcp_client)
    conn_id = _seed_tables(mcp_client, "星港附表库", "doris", "dw_sec", [
        {"name": "orders_main", "primary_key": ["id"], "columns": [{"name": "id", "type": "VARCHAR(32)"}]},
        {"name": "order_notes", "primary_key": ["id"], "columns": [
            {"name": "id", "type": "VARCHAR(32)"},
            {"name": "order_id", "type": "VARCHAR(32)"},
            {"name": "customer_id", "type": "VARCHAR(32)"},
        ]},
        {"name": "customers_dim", "primary_key": ["customer_id"], "columns": [{"name": "customer_id", "type": "VARCHAR(32)"}]},
    ])
    setup = _call(mcp_client, "apply_changes", {
        "session_id": session["id"],
        "ops": [
            {"operation": "create", "target_kind": "object_type", "client_ref": "ord", "fields": {"name": "sec_order"}},
            {"operation": "create", "target_kind": "object_type", "client_ref": "cust", "fields": {"name": "sec_customer"}},
            {"operation": "create", "target_kind": "dataset", "client_ref": "ds_ord", "fields": {"name": "ds_sec_orders", "source_kind": "table", "connection_id": conn_id, "schema_name": "dw_sec", "table_name": "orders_main"}},
            {"operation": "create", "target_kind": "dataset", "client_ref": "ds_notes", "fields": {"name": "ds_sec_notes", "source_kind": "table", "connection_id": conn_id, "schema_name": "dw_sec", "table_name": "order_notes"}},
            {"operation": "create", "target_kind": "dataset", "client_ref": "ds_cust", "fields": {"name": "ds_sec_cust", "source_kind": "table", "connection_id": conn_id, "schema_name": "dw_sec", "table_name": "customers_dim"}},
            {"operation": "create", "target_kind": "mapping", "fields": {
                "type_id": {"client_ref": "ord"},
                "binding_mode": "independent",
                "sources": [
                    {"id": "main", "dataset_id": {"client_ref": "ds_ord"}, "key_columns": ["id"]},
                    {"id": "notes", "dataset_id": {"client_ref": "ds_notes"}, "key_columns": ["order_id"]},
                ],
                "fields": {},
            }},
            {"operation": "create", "target_kind": "mapping", "fields": {
                "type_id": {"client_ref": "cust"},
                "binding_mode": "independent",
                "sources": [{"id": "main", "dataset_id": {"client_ref": "ds_cust"}, "key_columns": ["customer_id"]}],
                "fields": {},
            }},
            {"operation": "create", "target_kind": "link_type", "client_ref": "lnk", "fields": {
                "name": "sec_order_customer",
                "source_type_id": {"client_ref": "ord"},
                "target_type_id": {"client_ref": "cust"},
                "multiplicity": "many_to_one",
            }},
        ],
    })["structuredContent"]
    assert setup["ok"] is True, setup
    ids = {w["client_ref"]: w["target_id"] for w in setup["written"] if w.get("client_ref")}
    rev = _call(mcp_client, "list_changes", {"session_id": session["id"], "view": "review", "element_id": ids["lnk"]})["structuredContent"]
    cand_item = next(i for i in rev["review_items"] if i["kind"] == "link_join_candidate")
    assert cand_item["candidates"] == [], cand_item


def test_ratio_metric_cross_dataset_attributes_to_component_ops(mcp_client):  # noqa: F811
    """Regression #4 (P2): Patching two component metrics to different datasets must attribute the
    untouched ratio metric's cross-dataset graph error to both component ops."""
    session = create_session(mcp_client)
    conn_id = _seed_tables(mcp_client, "星港比率库", "doris", "dw_rat", [
        {"name": "t_a", "primary_key": ["id"], "columns": [{"name": "id", "type": "VARCHAR(32)"}]},
        {"name": "t_b", "primary_key": ["id"], "columns": [{"name": "id", "type": "VARCHAR(32)"}]},
        {"name": "t_c", "primary_key": ["id"], "columns": [{"name": "id", "type": "VARCHAR(32)"}]},
    ])
    setup = _call(mcp_client, "apply_changes", {
        "session_id": session["id"],
        "ops": [
            {"operation": "create", "target_kind": "dataset", "client_ref": "ds1", "fields": {"name": "ds_rat_a", "source_kind": "table", "connection_id": conn_id, "schema_name": "dw_rat", "table_name": "t_a"}},
            {"operation": "create", "target_kind": "dataset", "client_ref": "ds2", "fields": {"name": "ds_rat_b", "source_kind": "table", "connection_id": conn_id, "schema_name": "dw_rat", "table_name": "t_b"}},
            {"operation": "create", "target_kind": "dataset", "client_ref": "ds3", "fields": {"name": "ds_rat_c", "source_kind": "table", "connection_id": conn_id, "schema_name": "dw_rat", "table_name": "t_c"}},
            {"operation": "create", "target_kind": "metric", "client_ref": "m1", "fields": {"name": "rat_num", "kind": "simple", "dataset_id": {"client_ref": "ds1"}, "aggregation": "count"}},
            {"operation": "create", "target_kind": "metric", "client_ref": "m2", "fields": {"name": "rat_den", "kind": "simple", "dataset_id": {"client_ref": "ds1"}, "aggregation": "count"}},
            {"operation": "create", "target_kind": "metric", "client_ref": "r", "fields": {"name": "rat_ratio", "kind": "ratio", "numerator_id": {"client_ref": "m1"}, "denominator_id": {"client_ref": "m2"}}},
        ],
    })["structuredContent"]
    assert setup["ok"] is True, setup
    ids = {w["client_ref"]: w["target_id"] for w in setup["written"] if w.get("client_ref")}

    res = _call(mcp_client, "apply_changes", {
        "session_id": session["id"],
        "ops": [
            {"operation": "patch", "target_kind": "metric", "target_id": ids["m1"], "fields": {"dataset_id": ids["ds2"]}},
            {"operation": "patch", "target_kind": "metric", "target_id": ids["m2"], "fields": {"dataset_id": ids["ds3"]}},
        ],
    })
    sc = _assert_business_rejection(res, require_fix=False)
    paths = {e["path"] for e in sc["errors"]}
    assert "/ops/0/fields" in paths and "/ops/1/fields" in paths, sc


def test_minimal_data_join_missing_dataset_id_and_inherited_list_error_path(mcp_client):  # noqa: F811
    """Regression #5 & #6 (P3): Minimal data_join omitting dataset_id reports /data_join/dataset_id
    with fix; list-shaped inherited_link_bindings preserves /inherited_link_bindings/0/data_join/..."""
    session = create_session(mcp_client)
    conn_id = _seed_tables(mcp_client, "星港继承库", "doris", "dw_inh", [
        {"name": "child_tbl", "primary_key": ["cid"], "columns": [
            {"name": "cid", "type": "VARCHAR(32)"},
            {"name": "extra", "type": "VARCHAR(32)"},
            {"name": "target_id", "type": "VARCHAR(32)"},
        ]},
        {"name": "tgt_tbl", "primary_key": ["target_id"], "columns": [{"name": "target_id", "type": "VARCHAR(32)"}]},
    ])
    setup = _call(mcp_client, "apply_changes", {
        "session_id": session["id"],
        "ops": [
            {"operation": "create", "target_kind": "object_type", "client_ref": "vpar", "fields": {"name": "inh_vparent"}},
            {"operation": "create", "target_kind": "object_type", "client_ref": "child", "fields": {"name": "inh_child", "extends": {"client_ref": "vpar"}}},
            {"operation": "create", "target_kind": "object_type", "client_ref": "tgt", "fields": {"name": "inh_target"}},
            {"operation": "create", "target_kind": "dataset", "client_ref": "ds_c", "fields": {"name": "ds_inh_child", "source_kind": "table", "connection_id": conn_id, "schema_name": "dw_inh", "table_name": "child_tbl"}},
            {"operation": "create", "target_kind": "dataset", "client_ref": "ds_t", "fields": {"name": "ds_inh_tgt", "source_kind": "table", "connection_id": conn_id, "schema_name": "dw_inh", "table_name": "tgt_tbl"}},
            {"operation": "create", "target_kind": "mapping", "fields": {"type_id": {"client_ref": "tgt"}, "binding_mode": "independent", "sources": [{"id": "main", "dataset_id": {"client_ref": "ds_t"}, "key_columns": ["target_id"]}], "fields": {}}},
            {"operation": "create", "target_kind": "link_type", "client_ref": "vlnk", "fields": {"name": "vpar_to_tgt", "source_type_id": {"client_ref": "vpar"}, "target_type_id": {"client_ref": "tgt"}, "multiplicity": "many_to_one"}},
        ],
    })["structuredContent"]
    assert setup["ok"] is True, setup
    ids = {w["client_ref"]: w["target_id"] for w in setup["written"] if w.get("client_ref")}

    # Regression #5: minimal data_join missing dataset_id -> /ops/0/fields/data_join/dataset_id + fix.
    missing_ds = _call(mcp_client, "apply_changes", {
        "session_id": session["id"],
        "ops": [{
            "operation": "create",
            "target_kind": "link_type",
            "fields": {
                "name": "child_missing_ds",
                "source_type_id": ids["child"],
                "target_type_id": ids["tgt"],
                "multiplicity": "many_to_one",
                "data_join": {"source_columns": ["cid"], "target_columns": ["target_id"]},
            },
        }],
    })
    sc = _assert_business_rejection(missing_ds)
    assert sc["errors"][0]["path"] == "/ops/0/fields/data_join/dataset_id"
    assert "dataset_id" in sc["errors"][0]["fix"]

    # Regression #6: list-shaped inherited_link_bindings preserves /inherited_link_bindings/0/data_join/source_key.
    bad_inh = _call(mcp_client, "apply_changes", {
        "session_id": session["id"],
        "ops": [{
            "operation": "create",
            "target_kind": "mapping",
            "fields": {
                "type_id": ids["child"],
                "binding_mode": "independent",
                "sources": [{"id": "main", "dataset_id": ids["ds_c"], "key_columns": ["cid"]}],
                "fields": {},
                "inherited_link_bindings": [{
                    "link_type_id": ids["vlnk"],
                    "data_join": {
                        "dataset_id": ids["ds_c"],
                        "source_columns": ["cid", "extra"],
                        "target_columns": ["target_id"],
                    },
                }],
            },
        }],
    })
    sc = _assert_business_rejection(bad_inh, expected_code="data_join_key_not_found")
    assert sc["errors"][0]["path"] == "/ops/0/fields/inherited_link_bindings/0/data_join/source_key"


def test_review_import_conflicting_target_declarations_emit_no_candidates(mcp_client):  # noqa: F811
    """fix3 Regression #1 (P1): Conflicting import declarations for the same (link, source dataset,
    source columns) pointing to two valid target keys (customer_id and legacy_id) must emit NO
    submittable candidate from either relationship_binding or physical_relationship branches, and
    must name both conflicting target keys in missing."""
    orders = ossie_dataset(
        "c_orders",
        source="c_imp.c_orders",
        primary_key=["order_id"],
        fields=[ossie_field("order_id"), ossie_field("customer_ref")],
    )
    customers = ossie_dataset(
        "c_customers",
        source="c_imp.c_customers",
        primary_key=[],
        fields=[ossie_field("customer_id"), ossie_field("legacy_id")],
    )
    mapping = ossie_ontology_map([orders, customers], concepts=[
        ossie_mapped_concept("c_customer", "c_customers.customer_id", [
            ossie_property_mapping("legacy_id", "c_customers.legacy_id"),
        ]),
        ossie_mapped_concept("c_order", "c_orders.order_id", [
            {
                "relationship": "customer",
                "object_mapping": {"concept": "c_customer", "expression": "c_orders.customer_ref"},
            },
        ]),
    ])
    mapping["semantic_model"]["relationships"] = [
        {
            "name": "c_order_customer_pk",
            "from": "c_orders",
            "to": "c_customers",
            "from_columns": ["customer_ref"],
            "to_columns": ["customer_id"],
        },
        {
            "name": "c_order_customer_legacy",
            "from": "c_orders",
            "to": "c_customers",
            "from_columns": ["customer_ref"],
            "to_columns": ["legacy_id"],
        },
    ]
    source = ossie_document(
        ossie_entity("c_customer", identify_by=["customer_id"], relationships=[
            ossie_rel("customer_id", "String"),
            ossie_rel("legacy_id", "String"),
        ]),
        ossie_entity("c_order", identify_by=["order_id"], relationships=[
            ossie_rel("order_id", "String"),
            ossie_rel("customer", "c_customer", source="c_order", multiplicity="ManyToOne"),
        ]),
        ontology_mappings=[mapping],
    )
    _seed_tables(mcp_client, "虚构冲突导入源", "mysql", "c_imp", [
        {"name": "c_orders", "primary_key": ["order_id"], "columns": [{"name": "order_id", "type": "VARCHAR(32)"}, {"name": "customer_ref", "type": "VARCHAR(32)"}]},
        {"name": "c_customers", "primary_key": ["customer_id"], "columns": [{"name": "customer_id", "type": "VARCHAR(32)"}, {"name": "legacy_id", "type": "VARCHAR(32)"}]},
    ])
    preview = preview_import(mcp_client, WID, json.dumps(source).encode(), "ossie", prepare=False)
    confirmed = confirm_import(mcp_client, WID, preview)
    assert confirmed.status_code == 200, confirmed.text
    sid = confirmed.json()["session_id"]
    draft = mcp_client.get(f"/api/v1/workspaces/{WID}/sessions/{sid}").json()["draft"]
    link = next(lk for lk in draft["link_types"] if lk["name"] == "customer")
    assert link["data_join"] is None
    cust_obj = next(o for o in draft["object_types"] if o["name"] == "c_customer")
    cust_map = next(m for m in draft["mappings"] if m["type_id"] == cust_obj["id"])
    legacy_prop = next(p for p in draft["properties"] if p["name"] == "legacy_id")

    # Make BOTH target keys valid (customer_id mapping_key + legacy_id unique property).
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

    rev = _call(mcp_client, "list_changes", {"session_id": sid, "view": "review", "element_id": link["id"]})["structuredContent"]
    cand_item = next(i for i in rev["review_items"] if i["kind"] == "link_join_candidate")
    assert cand_item["candidates"] == [], cand_item
    missing_text = " ".join(cand_item["missing"])
    assert "customer_id" in missing_text and "legacy_id" in missing_text, cand_item


def test_self_link_explicit_reversed_composite_columns_allowed(mcp_client):  # noqa: F811
    """fix4 Regression (P2): A self-link ('return route') with explicit mapping_key pairing
    [origin_id, destination_id] -> [destination_id, origin_id] must pass core validation._join,
    while omitting keys still rejects reversed composite columns at inference time."""
    session = create_session(mcp_client)
    conn_id = _seed_tables(mcp_client, "星港航线库", "doris", "dw_rt", [
        {
            "name": "sample_routes",
            "primary_key": ["origin_id", "destination_id"],
            "columns": [
                {"name": "origin_id", "type": "VARCHAR(32)", "nullable": False},
                {"name": "destination_id", "type": "VARCHAR(32)", "nullable": False},
            ],
        },
    ])
    setup = _call(mcp_client, "apply_changes", {
        "session_id": session["id"],
        "ops": [
            {"operation": "create", "target_kind": "object_type", "client_ref": "rt", "fields": {"name": "sample_route"}},
            {"operation": "create", "target_kind": "dataset", "client_ref": "ds_rt", "fields": {"name": "ds_sample_routes", "source_kind": "table", "connection_id": conn_id, "schema_name": "dw_rt", "table_name": "sample_routes"}},
            {"operation": "create", "target_kind": "mapping", "fields": {"type_id": {"client_ref": "rt"}, "binding_mode": "independent", "sources": [{"id": "main", "dataset_id": {"client_ref": "ds_rt"}, "key_columns": ["origin_id", "destination_id"]}], "fields": {}}},
        ],
    })["structuredContent"]
    assert setup["ok"] is True, setup
    ids = {w["client_ref"]: w["target_id"] for w in setup["written"] if w.get("client_ref")}

    # 1. Explicit mapping_key with reversed composite columns on self-link -> allowed!
    ok_res = _call(mcp_client, "apply_changes", {
        "session_id": session["id"],
        "ops": [{
            "operation": "create",
            "target_kind": "link_type",
            "fields": {
                "name": "return_route",
                "source_type_id": ids["rt"],
                "target_type_id": ids["rt"],
                "multiplicity": "one_to_one",
                "data_join": {
                    "kind": "mapping_table",
                    "dataset_id": ids["ds_rt"],
                    "source_columns": ["origin_id", "destination_id"],
                    "target_columns": ["destination_id", "origin_id"],
                    "source_key": {"kind": "mapping_key"},
                    "target_key": {"kind": "mapping_key"},
                },
            },
        }],
    })["structuredContent"]
    assert ok_res["ok"] is True, ok_res

    # 2. Omitting target_key with reversed composite columns -> inference still rejects!
    inferred_rev = _call(mcp_client, "apply_changes", {
        "session_id": session["id"],
        "ops": [{
            "operation": "create",
            "target_kind": "link_type",
            "fields": {
                "name": "return_route_inferred",
                "source_type_id": ids["rt"],
                "target_type_id": ids["rt"],
                "multiplicity": "one_to_one",
                "data_join": {
                    "dataset_id": ids["ds_rt"],
                    "source_columns": ["origin_id", "destination_id"],
                    "target_columns": ["destination_id", "origin_id"],
                },
            },
        }],
    })
    _assert_business_rejection(inferred_rev, expected_code="data_join_key_order_mismatch")


def test_snapshot_candidates_include_key_and_comment_varchar_dates_but_not_plain_varchar(mcp_client):  # noqa: F811
    """round5 #1: VARCHAR/INT ds in primary key or with date comment becomes a snapshot candidate
    with explicit basis; plain VARCHAR columns (even in primary key) are excluded."""
    session = create_session(mcp_client)
    conn_id = _seed_tables(mcp_client, "星港快照源", "doris", "dw_snap", [
        {
            "name": "dws_cmp_redis_df",
            "primary_key": ["ds", "cmp_code"],
            "columns": [
                {"name": "ds", "type": "VARCHAR(255)", "comment": ""},
                {"name": "cmp_code", "type": "VARCHAR(64)", "comment": "组件编码"},
                {"name": "biz_ymd", "type": "INT", "comment": "统计日期 yyyymmdd"},
                {"name": "updated_at", "type": "DATETIME", "comment": "更新时间"},
                {"name": "status_text", "type": "VARCHAR(32)", "comment": "当前状态"},
            ],
        },
        {
            "name": "dim_plain_varchar",
            "primary_key": ["item_code"],
            "columns": [
                {"name": "item_code", "type": "VARCHAR(64)", "comment": "编码"},
                {"name": "item_name", "type": "VARCHAR(128)", "comment": "名称"},
            ],
        },
    ])
    setup = _call(mcp_client, "apply_changes", {
        "session_id": session["id"],
        "ops": [
            {"operation": "create", "target_kind": "dataset", "client_ref": "ds_snap", "fields": {"name": "ds_redis_df", "source_kind": "table", "connection_id": conn_id, "schema_name": "dw_snap", "table_name": "dws_cmp_redis_df"}},
            {"operation": "create", "target_kind": "dataset", "client_ref": "ds_plain", "fields": {"name": "ds_plain_tbl", "source_kind": "table", "connection_id": conn_id, "schema_name": "dw_snap", "table_name": "dim_plain_varchar"}},
        ],
    })["structuredContent"]
    assert setup["ok"] is True, setup
    ids = {w["client_ref"]: w["target_id"] for w in setup["written"] if w.get("client_ref")}

    rev = _call(mcp_client, "list_changes", {
        "session_id": session["id"], "view": "review", "review_kind": "snapshot_date_candidate",
    })["structuredContent"]
    by_target = {item["target_id"]: item for item in rev["review_items"]}
    assert ids["ds_plain"] not in by_target
    assert [{k: v for k, v in c.items() if k != "apply_op"} for c in by_target[ids["ds_snap"]]["basis"]["columns"]] == [
        {"name": "ds", "physical_type": "VARCHAR(255)", "comment": "", "basis": "键列中的文本日期"},
        {"name": "biz_ymd", "physical_type": "INT", "comment": "统计日期 yyyymmdd", "basis": "注释指明日期"},
        {"name": "updated_at", "physical_type": "DATETIME", "comment": "更新时间", "basis": "日期类型"},
    ]
    # Verbatim snapshot apply_op succeeds in apply_changes!
    snap_op = by_target[ids["ds_snap"]]["basis"]["columns"][0]["apply_op"]
    applied_snap = _call(mcp_client, "apply_changes", {"session_id": session["id"], "ops": [snap_op]})["structuredContent"]
    assert applied_snap["ok"] is True, applied_snap
    after_snap = _call(mcp_client, "list_changes", {
        "session_id": session["id"], "view": "review", "review_kind": "snapshot_date_candidate",
    })["structuredContent"]
    assert after_snap["review_items"] == []


def test_review_overview_counts_review_kind_filter_and_remaining(mcp_client):  # noqa: F811
    """round5 #2: list_changes(view=review) returns counts_by_kind on first page, exact remaining
    on every page, supports review_kind filtering, and rejects review_kind on view=changes."""
    session = create_session(mcp_client)
    conn_id = _seed_tables(mcp_client, "星港总览库", "doris", "dw_ov", [
        {"name": "t_ord", "primary_key": ["ds", "order_id"], "columns": [
            {"name": "ds", "type": "VARCHAR(16)", "comment": "日期"},
            {"name": "order_id", "type": "VARCHAR(32)"},
            {"name": "cust_id", "type": "VARCHAR(32)"},
        ]},
        {"name": "t_cust", "primary_key": ["cust_id"], "columns": [
            {"name": "cust_id", "type": "VARCHAR(32)"},
            {"name": "as_of", "type": "DATE"},
        ]},
    ])
    setup = _call(mcp_client, "apply_changes", {
        "session_id": session["id"],
        "ops": [
            {"operation": "create", "target_kind": "object_type", "client_ref": "ord", "fields": {"name": "ov_order"}},
            {"operation": "create", "target_kind": "object_type", "client_ref": "cust", "fields": {"name": "ov_cust"}},
            {"operation": "create", "target_kind": "dataset", "client_ref": "ds_ord", "fields": {"name": "ds_ov_ord", "source_kind": "table", "connection_id": conn_id, "schema_name": "dw_ov", "table_name": "t_ord"}},
            {"operation": "create", "target_kind": "dataset", "client_ref": "ds_cust", "fields": {"name": "ds_ov_cust", "source_kind": "table", "connection_id": conn_id, "schema_name": "dw_ov", "table_name": "t_cust"}},
            {"operation": "create", "target_kind": "mapping", "fields": {"type_id": {"client_ref": "ord"}, "binding_mode": "independent", "sources": [{"id": "main", "dataset_id": {"client_ref": "ds_ord"}, "key_columns": ["order_id"]}], "fields": {}}},
            {"operation": "create", "target_kind": "mapping", "fields": {"type_id": {"client_ref": "cust"}, "binding_mode": "independent", "sources": [{"id": "main", "dataset_id": {"client_ref": "ds_cust"}, "key_columns": ["cust_id"]}], "fields": {}}},
            {"operation": "create", "target_kind": "link_type", "fields": {"name": "ov_order_cust", "source_type_id": {"client_ref": "ord"}, "target_type_id": {"client_ref": "cust"}, "multiplicity": "many_to_one"}},
        ],
    })["structuredContent"]
    assert setup["ok"] is True, setup

    # Page 1 overview (limit=1): total=3, total_pages=3, remaining=2, counts_by_kind present.
    p1 = _call(mcp_client, "list_changes", {"session_id": session["id"], "view": "review", "limit": 1})["structuredContent"]
    assert p1["page"] == 1 and p1["total_pages"] == 3 and p1["total"] == 3 and p1["remaining"] == 2
    assert p1["counts_by_kind"] == {"link_join_candidate": 1, "snapshot_date_candidate": 2}
    assert "next_cursor" not in p1

    # Arbitrary page jump (page=3) and out-of-range page (page=9) never error, even with bogus cursor!
    p3 = _call(mcp_client, "list_changes", {"session_id": session["id"], "view": "review", "limit": 1, "page": 3, "cursor": "stale-token"})["structuredContent"]
    assert p3["page"] == 3 and p3["remaining"] == 0 and len(p3["review_items"]) == 1
    assert "counts_by_kind" not in p3
    p9 = _call(mcp_client, "list_changes", {"session_id": session["id"], "view": "review", "limit": 1, "page": 9})["structuredContent"]
    assert p9["page"] == 9 and p9["remaining"] == 0 and p9["review_items"] == []

    # Switching review_kind and paginating works cleanly without cursor errors.
    snaps = _call(mcp_client, "list_changes", {"session_id": session["id"], "view": "review", "review_kind": "snapshot_date_candidate", "limit": 1, "page": 1})["structuredContent"]
    assert snaps["total"] == 2 and snaps["total_pages"] == 2 and snaps["remaining"] == 1
    assert snaps["counts_by_kind"] == {"snapshot_date_candidate": 2}
    assert all(i["kind"] == "snapshot_date_candidate" for i in snaps["review_items"])
    snaps_p2 = _call(mcp_client, "list_changes", {"session_id": session["id"], "view": "review", "review_kind": "snapshot_date_candidate", "limit": 1, "page": 2})["structuredContent"]
    assert snaps_p2["page"] == 2 and snaps_p2["remaining"] == 0

    # Verbatim link_join_candidate apply_op + snapshot_date_candidate apply_op both succeed in one batch!
    lnk_op = p1["review_items"][0]["candidates"][0]["apply_op"]
    snap_op = snaps["review_items"][0]["basis"]["columns"][0]["apply_op"]
    applied = _call(mcp_client, "apply_changes", {"session_id": session["id"], "ops": [lnk_op, snap_op]})["structuredContent"]
    assert applied["ok"] is True, applied
    after = _call(mcp_client, "list_changes", {"session_id": session["id"], "view": "review"})["structuredContent"]
    assert after["total"] == 1 and after["counts_by_kind"] == {"snapshot_date_candidate": 1}

    # review_kind and page>1 on view=changes are rejected; view=changes cursor still works.
    bad = _call(mcp_client, "list_changes", {"session_id": session["id"], "view": "changes", "review_kind": "snapshot_date_candidate"})
    assert bad["structuredContent"]["ok"] is False and bad["structuredContent"]["errors"][0]["path"] == "/review_kind"
    bad_page = _call(mcp_client, "list_changes", {"session_id": session["id"], "view": "changes", "page": 2})
    assert bad_page["structuredContent"]["ok"] is False and bad_page["structuredContent"]["errors"][0]["path"] == "/page"


def test_link_verbalizes_multiplicity_cardinality_and_metric_time_field_fixes(mcp_client):  # noqa: F811
    """round5 #3: Link verbalizes/multiplicity/cardinality and metric time_field validation errors
    return actionable fix (and candidates where applicable) via the unified error structure."""
    session = create_session(mcp_client)
    conn_id = _seed_tables(mcp_client, "星港报错源", "doris", "dw_err", [
        {"name": "fact_roll", "primary_key": ["ds", "id"], "columns": [
            {"name": "ds", "type": "VARCHAR(16)", "comment": "日期"},
            {"name": "id", "type": "VARCHAR(32)"},
            {"name": "biz_date", "type": "DATE", "comment": "业务日期"},
        ]},
    ])
    setup = _call(mcp_client, "apply_changes", {
        "session_id": session["id"],
        "ops": [
            {"operation": "create", "target_kind": "object_type", "client_ref": "a", "fields": {"name": "err_ord"}},
            {"operation": "create", "target_kind": "object_type", "client_ref": "b", "fields": {"name": "err_store"}},
            {"operation": "create", "target_kind": "dataset", "client_ref": "ds", "fields": {"name": "ds_err_roll", "source_kind": "table", "connection_id": conn_id, "schema_name": "dw_err", "table_name": "fact_roll"}},
        ],
    })["structuredContent"]
    assert setup["ok"] is True, setup
    ids = {w["client_ref"]: w["target_id"] for w in setup["written"] if w.get("client_ref")}

    # 1. Link with bare-string verbalizes + missing multiplicity + extra cardinality.
    bad_link = _call(mcp_client, "apply_changes", {
        "session_id": session["id"],
        "ops": [{
            "operation": "create",
            "target_kind": "link_type",
            "fields": {
                "name": "ord_store",
                "source_type_id": ids["a"],
                "target_type_id": ids["b"],
                "verbalizes": "门店拥有订单",
                "cardinality": "many_to_one",
            },
        }],
    })
    sc = _assert_business_rejection(bad_link)
    by_path = {e["path"]: e for e in sc["errors"]}
    assert "{source}" in by_path["/ops/0/fields/verbalizes"]["fix"]
    assert "many_to_one" in by_path["/ops/0/fields/multiplicity"]["candidates"]
    assert "multiplicity" in by_path["/ops/0/fields/cardinality"]["fix"]
    assert "many_to_one" in by_path["/ops/0/fields/cardinality"]["candidates"]

    # 2. Link with verbalizes list missing placeholders -> still gives fix.
    bad_verb = _call(mcp_client, "apply_changes", {
        "session_id": session["id"],
        "ops": [{
            "operation": "create",
            "target_kind": "link_type",
            "fields": {
                "name": "ord_store",
                "source_type_id": ids["a"],
                "target_type_id": ids["b"],
                "multiplicity": "many_to_one",
                "verbalizes": ["门店拥有订单"],
            },
        }],
    })
    sc = _assert_business_rejection(bad_verb)
    assert sc["errors"][0]["path"] == "/ops/0/fields/verbalizes"
    assert "{source}" in sc["errors"][0]["fix"] and "{target}" in sc["errors"][0]["fix"]

    # 3. Metric time_field pointing to VARCHAR ds -> invalid_time_field with fix + date column candidates.
    bad_tf = _call(mcp_client, "apply_changes", {
        "session_id": session["id"],
        "ops": [{
            "operation": "create",
            "target_kind": "metric",
            "fields": {
                "name": "roll_cnt",
                "kind": "simple",
                "dataset_id": ids["ds"],
                "aggregation": "count",
                "time_field": {"column": "ds"},
            },
        }],
    })
    sc = _assert_business_rejection(bad_tf, expected_code="invalid_time_field")
    assert sc["errors"][0]["path"] == "/ops/0/fields/time_field/column"
    assert "snapshot_date_column" in sc["errors"][0]["fix"]
    assert sc["errors"][0]["candidates"] == ["biz_date"]


def test_evidence_placement_and_array_shape_fixes(mcp_client):  # noqa: F811
    """round6 #3: Verify actionable fix hints for evidence errors in apply_changes (dataset/mapping
    fields.evidence, op top-level evidence, non-array fields.evidence) and add_objects_from_tables
    (object instead of array)."""
    session = create_session(mcp_client)
    conn_id = _seed_tables(mcp_client, "星港证据库", "doris", "dw_ev", [
        {"name": "dim_ev", "primary_key": ["id"], "columns": [{"name": "id", "type": "VARCHAR(32)"}]},
    ])
    ev_obj = {"kind": "manual", "note": "口述说明"}

    # 1. add_objects_from_tables: evidence passed as dict instead of array -> fix.
    bad_batch = _call(mcp_client, "add_objects_from_tables", {
        "session_id": session["id"],
        "objects": [{"table": "dw_ev.dim_ev", "name": "ev_obj", "evidence": ev_obj}],
    })
    sc = _assert_business_rejection(bad_batch)
    assert sc["errors"][0]["path"] == "/objects/0/evidence"
    assert "数组" in sc["errors"][0]["fix"]

    # 2. apply_changes: dataset op putting evidence inside fields -> fix explaining dataset/mapping don't support it.
    bad_ds_ev = _call(mcp_client, "apply_changes", {
        "session_id": session["id"],
        "ops": [{
            "operation": "create",
            "target_kind": "dataset",
            "fields": {
                "name": "ds_ev_bad",
                "source_kind": "table",
                "connection_id": conn_id,
                "schema_name": "dw_ev",
                "table_name": "dim_ev",
                "evidence": [ev_obj],
            },
        }],
    })
    sc = _assert_business_rejection(bad_ds_ev)
    assert sc["errors"][0]["path"] == "/ops/0/fields/evidence"
    assert "dataset" in sc["errors"][0]["fix"] and "fields.evidence" in sc["errors"][0]["fix"]

    # 3. apply_changes: op putting evidence at top level (sibling to fields) -> fix to move into fields.evidence.
    bad_top_ev = _call(mcp_client, "apply_changes", {
        "session_id": session["id"],
        "ops": [{
            "operation": "create",
            "target_kind": "object_type",
            "fields": {"name": "ev_top_obj"},
            "evidence": [ev_obj],
        }],
    })
    sc = _assert_business_rejection(bad_top_ev)
    assert sc["errors"][0]["path"] == "/ops/0/evidence"
    assert "fields.evidence" in sc["errors"][0]["fix"]

    # 4. apply_changes: fields.evidence passed as dict instead of array -> fix.
    bad_fields_ev = _call(mcp_client, "apply_changes", {
        "session_id": session["id"],
        "ops": [{
            "operation": "create",
            "target_kind": "object_type",
            "fields": {"name": "ev_dict_obj", "evidence": ev_obj},
        }],
    })
    sc = _assert_business_rejection(bad_fields_ev)
    assert sc["errors"][0]["path"] == "/ops/0/fields/evidence"
    assert "数组" in sc["errors"][0]["fix"]
