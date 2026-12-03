"""Unit tests for the slimmed modeling write-tool contract, unified errors, and review link candidates."""

from __future__ import annotations

from uuid import uuid4

from test_modeling import create_session
from test_modeling_mcp import _call, _seed_tables, mcp_client  # noqa: F401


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

    # 4. Composite key exact order -> mapping_key; reversed order -> reordered PropertiesKey!
    comp_res = _call(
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
                {
                    "operation": "create",
                    "target_kind": "link_type",
                    "client_ref": "lnk_comp_rev",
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
    )["structuredContent"]
    assert comp_res["ok"] is True, comp_res
    cids = {w["client_ref"]: w["target_id"] for w in comp_res["written"]}
    main_join = _call(mcp_client, "get_element", {"session_id": session["id"], "id": cids["lnk_comp_main"]})["structuredContent"]["definition"]["data_join"]
    rev_join = _call(mcp_client, "get_element", {"session_id": session["id"], "id": cids["lnk_comp_rev"]})["structuredContent"]["definition"]["data_join"]
    assert main_join["target_key"] == {"kind": "mapping_key"}
    assert rev_join["target_key"] == {"kind": "properties", "property_ids": [ids["p_shop_no"], ids["p_tenant"]]}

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
                        "data_join": {"dataset_id": ids["ds_evt"], "source_columns": ["event_id"], "target_columns": ["tenant_id", "nonexistent_col"]},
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
    cursor = None
    while True:
        page = _call(
            mcp_client,
            "list_changes",
            {"session_id": session["id"], "view": "review", "limit": 2, "cursor": cursor},
        )["structuredContent"]
        collected.extend(page["review_items"])
        cursor = page["next_cursor"]
        if cursor is None:
            break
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
                        }
                    },
                }
            ],
        },
    )
    _assert_business_rejection(tampered, expected_code="column_not_found")
    assert str(uuid4()) not in by_target
