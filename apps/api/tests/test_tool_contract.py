"""Unit tests for the foolproof modeling write-tool contract, unified errors, and review link candidates."""

from __future__ import annotations

from uuid import uuid4

from test_modeling import create_session
from test_modeling_mcp import _call, _seed_tables, mcp_client  # noqa: F401


def _assert_business_rejection(res: dict, *, expected_code: str | None = None) -> dict:
    assert res["isError"] is False, res
    sc = res["structuredContent"]
    assert sc["ok"] is False, sc
    assert isinstance(sc.get("errors"), list) and sc["errors"], sc
    for err in sc["errors"]:
        assert isinstance(err.get("path"), str) and err["path"], err
        assert isinstance(err.get("code"), str) and err["code"], err
        assert isinstance(err.get("message"), str) and err["message"], err
        assert isinstance(err.get("fix"), str) and err["fix"], err
        if "candidates" in err:
            assert isinstance(err["candidates"], list)
            assert 1 <= len(err["candidates"]) <= 10, err
    if expected_code is not None:
        assert sc["errors"][0]["code"] == expected_code or sc["code"] == expected_code, sc
    return sc


def test_data_join_minimal_inference_same_batch_equivalence_and_many_to_one_repeats(mcp_client):  # noqa: F811
    """Omitted kind/source_key/target_key infer cleanly in same-batch client_ref ops;
    many-to-one source FK repeats are valid; mapping_key wins over equivalent unique property."""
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
                "foreign_keys": [],  # Doris snapshots have empty foreign_keys
                "columns": [
                    {"name": "order_id", "type": "VARCHAR(32)", "nullable": False},
                    {"name": "customer_code", "type": "VARCHAR(32)", "nullable": True},
                    {"name": "buyer_code", "type": "VARCHAR(32)", "nullable": True},
                    {"name": "city", "type": "VARCHAR(32)", "nullable": True},
                ],
            },
            {
                "name": "dim_customers",
                "primary_key": ["customer_code"],
                "foreign_keys": [],
                "columns": [
                    {"name": "customer_code", "type": "VARCHAR(32)", "nullable": False},
                    {"name": "city", "type": "VARCHAR(32)", "nullable": True},
                ],
            },
        ],
    )

    # Link appears BEFORE mappings in ops to verify batch-final resolution with client_ref.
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
                # Different column name (buyer_code -> customer_code) with no DDL FK (Doris).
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
                # Direct join omitting kind.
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
            "fields": {
                "owner_type_id": {"client_ref": "ord"},
                "name": "order_id",
                "value_kind": "string",
                "required": True,
                "identifier": True,
                "unique": True,
            },
        },
        {
            "operation": "create",
            "target_kind": "property",
            "client_ref": "ord_cust_prop",
            "fields": {
                "owner_type_id": {"client_ref": "ord"},
                "name": "customer_code_ref",
                "value_kind": "string",
            },
        },
        {
            "operation": "create",
            "target_kind": "property",
            "client_ref": "cust_code_prop",
            "fields": {
                "owner_type_id": {"client_ref": "cust"},
                "name": "customer_code",
                "value_kind": "string",
                "required": True,
                "identifier": True,
                "unique": True,
            },
        },
        {
            "operation": "create",
            "target_kind": "dataset",
            "client_ref": "ord_ds",
            "fields": {
                "name": "dwd_orders_ds",
                "source_kind": "table",
                "connection_id": conn_id,
                "schema_name": "dw_sales",
                "table_name": "dwd_orders",
            },
        },
        {
            "operation": "create",
            "target_kind": "dataset",
            "client_ref": "cust_ds",
            "fields": {
                "name": "dim_customers_ds",
                "source_kind": "table",
                "connection_id": conn_id,
                "schema_name": "dw_sales",
                "table_name": "dim_customers",
            },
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
                "fields": {
                    "customer_code": {"kind": "column", "source_id": "main", "column": "customer_code"},
                },
            },
        },
    ]

    res = _call(mcp_client, "apply_changes", {"session_id": session["id"], "ops": ops})
    assert res["isError"] is False
    sc = res["structuredContent"]
    assert sc["ok"] is True, sc
    by_ref = {w["client_ref"]: w["target_id"] for w in sc["written"] if w.get("client_ref")}

    # Verify canonical stored shape: mapping_key preferred over equivalent unique property on main.
    lnk1 = _call(mcp_client, "get_element", {"session_id": session["id"], "id": by_ref["lnk_order_customer"]})[
        "structuredContent"
    ]["definition"]
    assert lnk1["data_join"] == {
        "kind": "mapping_table",
        "dataset_id": by_ref["ord_ds"],
        "source_columns": ["order_id"],
        "target_columns": ["customer_code"],
        "source_key": {"kind": "mapping_key"},
        "target_key": {"kind": "mapping_key"},
    }

    lnk2 = _call(mcp_client, "get_element", {"session_id": session["id"], "id": by_ref["lnk_order_buyer"]})[
        "structuredContent"
    ]["definition"]
    assert lnk2["data_join"]["kind"] == "mapping_table"
    assert lnk2["data_join"]["target_key"] == {"kind": "mapping_key"}

    lnk3 = _call(mcp_client, "get_element", {"session_id": session["id"], "id": by_ref["lnk_direct_no_kind"]})[
        "structuredContent"
    ]["definition"]
    assert lnk3["data_join"] == {
        "kind": "direct",
        "source_property_ids": [by_ref["ord_cust_prop"]],
        "target_property_ids": [by_ref["cust_code_prop"]],
    }

    # Explicit properties key still allowed and preserved.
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
                            "target_key": {
                                "kind": "properties",
                                "property_ids": [by_ref["cust_code_prop"]],
                            },
                        }
                    },
                }
            ],
        },
    )["structuredContent"]
    assert explicit["ok"] is True, explicit
    lnk1_after = _call(mcp_client, "get_element", {"session_id": session["id"], "id": by_ref["lnk_order_customer"]})[
        "structuredContent"
    ]["definition"]
    assert lnk1_after["data_join"]["source_key"] == {"kind": "mapping_key"}
    assert lnk1_after["data_join"]["target_key"] == {
        "kind": "properties",
        "property_ids": [by_ref["cust_code_prop"]],
    }


def test_data_join_inference_ambiguity_non_unique_composite_order_and_snapshot_grain(mcp_client):  # noqa: F811
    """Verify ambiguity, non-unique target key, composite key ordering, snapshot grain,
    and missing column candidates."""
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
                "foreign_keys": [
                    {
                        "constrained_columns": ["fk_acct_code"],
                        "referred_schema": "dw_chk",
                        "referred_table": "dim_account",
                        "referred_columns": ["acct_code"],
                    }
                ],
                "columns": [
                    {"name": "event_id", "type": "VARCHAR(32)", "nullable": False},
                    {"name": "fk_acct_code", "type": "VARCHAR(32)", "nullable": True},
                    {"name": "ambig_ref", "type": "VARCHAR(32)", "nullable": True},
                    {"name": "region_label", "type": "VARCHAR(32)", "nullable": True},
                    {"name": "tenant_id", "type": "VARCHAR(32)", "nullable": True},
                    {"name": "shop_no", "type": "VARCHAR(32)", "nullable": True},
                    {"name": "snap_item_id", "type": "VARCHAR(32)", "nullable": True},
                ],
            },
            {
                "name": "dim_account",
                "primary_key": ["acct_id"],
                "foreign_keys": [],
                "columns": [
                    {"name": "acct_id", "type": "VARCHAR(32)", "nullable": False},
                    {"name": "acct_code", "type": "VARCHAR(32)", "nullable": False},
                    {"name": "region_label", "type": "VARCHAR(32)", "nullable": True},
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
            {
                "name": "dim_item_snap_no_col",
                "primary_key": ["ds", "snap_item_id"],
                "foreign_keys": [],
                "columns": [
                    {"name": "ds", "type": "DATE", "nullable": False},
                    {"name": "snap_item_id", "type": "VARCHAR(32)", "nullable": False},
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
                {"operation": "create", "target_kind": "object_type", "client_ref": "snap_item", "fields": {"name": "fiction_snap_item"}},
                {"operation": "create", "target_kind": "property", "client_ref": "p_evt_id", "fields": {"owner_type_id": {"client_ref": "evt"}, "name": "event_id", "value_kind": "string", "required": True, "identifier": True, "unique": True}},
                {"operation": "create", "target_kind": "property", "client_ref": "p_acct_id", "fields": {"owner_type_id": {"client_ref": "acct"}, "name": "acct_id", "value_kind": "string", "required": True, "identifier": True, "unique": True}},
                {"operation": "create", "target_kind": "property", "client_ref": "p_acct_code", "fields": {"owner_type_id": {"client_ref": "acct"}, "name": "acct_code", "value_kind": "string", "unique": True}},
                {"operation": "create", "target_kind": "property", "client_ref": "p_acct_region", "fields": {"owner_type_id": {"client_ref": "acct"}, "name": "region_label", "value_kind": "string"}},
                {"operation": "create", "target_kind": "property", "client_ref": "p_tenant", "fields": {"owner_type_id": {"client_ref": "shop"}, "name": "tenant_id", "value_kind": "string", "required": True, "identifier": True}},
                {"operation": "create", "target_kind": "property", "client_ref": "p_shop_no", "fields": {"owner_type_id": {"client_ref": "shop"}, "name": "shop_no", "value_kind": "string", "required": True, "identifier": True}},
                {"operation": "create", "target_kind": "dataset", "client_ref": "ds_evt", "fields": {"name": "ds_fact_event", "source_kind": "table", "connection_id": conn_id, "schema_name": "dw_chk", "table_name": "fact_event"}},
                {"operation": "create", "target_kind": "dataset", "client_ref": "ds_acct", "fields": {"name": "ds_dim_account", "source_kind": "table", "connection_id": conn_id, "schema_name": "dw_chk", "table_name": "dim_account"}},
                {"operation": "create", "target_kind": "dataset", "client_ref": "ds_shop", "fields": {"name": "ds_dim_shop_comp", "source_kind": "table", "connection_id": conn_id, "schema_name": "dw_chk", "table_name": "dim_shop_comp"}},
                {"operation": "create", "target_kind": "dataset", "client_ref": "ds_snap", "fields": {"name": "ds_dim_snap_no_col", "source_kind": "table", "connection_id": conn_id, "schema_name": "dw_chk", "table_name": "dim_item_snap_no_col"}},
                {"operation": "create", "target_kind": "mapping", "fields": {"type_id": {"client_ref": "evt"}, "binding_mode": "independent", "sources": [{"id": "main", "dataset_id": {"client_ref": "ds_evt"}, "key_columns": ["event_id"]}], "fields": {"event_id": {"kind": "column", "source_id": "main", "column": "event_id"}}}},
                {"operation": "create", "target_kind": "mapping", "fields": {"type_id": {"client_ref": "acct"}, "binding_mode": "independent", "sources": [{"id": "main", "dataset_id": {"client_ref": "ds_acct"}, "key_columns": ["acct_id"]}], "fields": {"acct_id": {"kind": "column", "source_id": "main", "column": "acct_id"}, "acct_code": {"kind": "column", "source_id": "main", "column": "acct_code"}, "region_label": {"kind": "column", "source_id": "main", "column": "region_label"}}}},
                {"operation": "create", "target_kind": "mapping", "fields": {"type_id": {"client_ref": "shop"}, "binding_mode": "independent", "sources": [{"id": "main", "dataset_id": {"client_ref": "ds_shop"}, "key_columns": ["tenant_id", "shop_no"]}], "fields": {"tenant_id": {"kind": "column", "source_id": "main", "column": "tenant_id"}, "shop_no": {"kind": "column", "source_id": "main", "column": "shop_no"}}}},
                # snap_item has main.key_columns=['snap_item_id'], but ds_snap has DDL PK=['ds','snap_item_id'] without snapshot_date_column!
                {"operation": "create", "target_kind": "mapping", "fields": {"type_id": {"client_ref": "snap_item"}, "binding_mode": "independent", "sources": [{"id": "main", "dataset_id": {"client_ref": "ds_snap"}, "key_columns": ["snap_item_id"]}], "fields": {}}},
            ],
        },
    )["structuredContent"]
    assert setup["ok"] is True, setup
    ids = {w["client_ref"]: w["target_id"] for w in setup["written"] if w.get("client_ref")}

    # 1. Synced FK disambiguates different column name (fk_acct_code -> acct_code unique property)!
    fk_res = _call(
        mcp_client,
        "apply_changes",
        {
            "session_id": session["id"],
            "ops": [
                {
                    "operation": "create",
                    "target_kind": "link_type",
                    "client_ref": "lnk_fk",
                    "fields": {
                        "name": "event_account_fk",
                        "source_type_id": ids["evt"],
                        "target_type_id": ids["acct"],
                        "multiplicity": "many_to_one",
                        "data_join": {
                            "dataset_id": ids["ds_evt"],
                            "source_columns": ["event_id"],
                            "target_columns": ["fk_acct_code"],
                        },
                    },
                }
            ],
        },
    )["structuredContent"]
    assert fk_res["ok"] is True, fk_res
    lnk_fk = _call(mcp_client, "get_element", {"session_id": session["id"], "id": fk_res["written"][0]["target_id"]})[
        "structuredContent"
    ]["definition"]
    assert lnk_fk["data_join"]["target_key"] == {
        "kind": "properties",
        "property_ids": [ids["p_acct_code"]],
    }

    # 2. Ambiguous non-matching column name when target has 2 distinct width-1 unique keys (acct_id & acct_code).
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
                        "data_join": {
                            "dataset_id": ids["ds_evt"],
                            "source_columns": ["event_id"],
                            "target_columns": ["ambig_ref"],
                        },
                    },
                }
            ],
        },
    )
    sc = _assert_business_rejection(ambig_res, expected_code="data_join_key_ambiguous")
    assert sc["errors"][0]["path"] == "/ops/0/fields/data_join/target_key"
    assert len(sc["errors"][0]["candidates"]) == 2

    # 3. Non-unique target column (region_label) rejected with available unique key candidates.
    non_uniq_res = _call(
        mcp_client,
        "apply_changes",
        {
            "session_id": session["id"],
            "ops": [
                {
                    "operation": "create",
                    "target_kind": "link_type",
                    "fields": {
                        "name": "event_account_region",
                        "source_type_id": ids["evt"],
                        "target_type_id": ids["acct"],
                        "multiplicity": "many_to_one",
                        "data_join": {
                            "dataset_id": ids["ds_evt"],
                            "source_columns": ["event_id"],
                            "target_columns": ["region_label"],
                        },
                    },
                }
            ],
        },
    )
    sc = _assert_business_rejection(non_uniq_res, expected_code="data_join_key_not_unique")
    assert sc["errors"][0]["path"] == "/ops/0/fields/data_join/target_columns"
    assert sc["errors"][0]["candidates"]

    # 4. Partial composite key (shop_no alone) rejected as non-unique.
    partial_res = _call(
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
                        "data_join": {
                            "dataset_id": ids["ds_evt"],
                            "source_columns": ["event_id"],
                            "target_columns": ["shop_no"],
                        },
                    },
                }
            ],
        },
    )
    _assert_business_rejection(partial_res, expected_code="data_join_key_not_unique")

    # 5. Composite key exact order ['tenant_id', 'shop_no'] -> mapping_key;
    #    reversed order ['shop_no', 'tenant_id'] -> PropertiesKey([p_shop_no, p_tenant]) preserving exact order!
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
                        "data_join": {
                            "dataset_id": ids["ds_evt"],
                            "source_columns": ["event_id"],
                            "target_columns": ["tenant_id", "shop_no"],
                        },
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
                        "data_join": {
                            "dataset_id": ids["ds_evt"],
                            "source_columns": ["event_id"],
                            "target_columns": ["shop_no", "tenant_id"],
                        },
                    },
                },
            ],
        },
    )["structuredContent"]
    assert comp_res["ok"] is True, comp_res
    cids = {w["client_ref"]: w["target_id"] for w in comp_res["written"]}
    main_join = _call(mcp_client, "get_element", {"session_id": session["id"], "id": cids["lnk_comp_main"]})[
        "structuredContent"
    ]["definition"]["data_join"]
    rev_join = _call(mcp_client, "get_element", {"session_id": session["id"], "id": cids["lnk_comp_rev"]})[
        "structuredContent"
    ]["definition"]["data_join"]
    assert main_join["target_key"] == {"kind": "mapping_key"}
    assert rev_join["target_key"] == {
        "kind": "properties",
        "property_ids": [ids["p_shop_no"], ids["p_tenant"]],
    }

    # 6. Snapshot grain check: omitting target_key when main.key_columns is a proper subset of synced DDL PK
    #    (missing snapshot_date_column='ds') rejects cleanly; setting snapshot_date_column='ds' fixes it!
    snap_fail = _call(
        mcp_client,
        "apply_changes",
        {
            "session_id": session["id"],
            "ops": [
                {
                    "operation": "create",
                    "target_kind": "link_type",
                    "fields": {
                        "name": "event_snap_item",
                        "source_type_id": ids["evt"],
                        "target_type_id": ids["snap_item"],
                        "multiplicity": "many_to_one",
                        "data_join": {
                            "dataset_id": ids["ds_evt"],
                            "source_columns": ["event_id"],
                            "target_columns": ["snap_item_id"],
                        },
                    },
                }
            ],
        },
    )
    sc = _assert_business_rejection(snap_fail, expected_code="data_join_key_not_unique")
    assert "snapshot_date_column" in sc["errors"][0]["fix"]

    snap_ok = _call(
        mcp_client,
        "apply_changes",
        {
            "session_id": session["id"],
            "ops": [
                {
                    "operation": "patch",
                    "target_kind": "dataset",
                    "target_id": ids["ds_snap"],
                    "fields": {"snapshot_date_column": "ds"},
                },
                {
                    "operation": "create",
                    "target_kind": "link_type",
                    "fields": {
                        "name": "event_snap_item",
                        "source_type_id": ids["evt"],
                        "target_type_id": ids["snap_item"],
                        "multiplicity": "many_to_one",
                        "data_join": {
                            "dataset_id": ids["ds_evt"],
                            "source_columns": ["event_id"],
                            "target_columns": ["snap_item_id"],
                        },
                    },
                },
            ],
        },
    )["structuredContent"]
    assert snap_ok["ok"] is True, snap_ok

    # 7. Non-existent column returns column_not_found + actual columns as candidates.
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
                        "target_type_id": ids["acct"],
                        "multiplicity": "many_to_one",
                        "data_join": {
                            "dataset_id": ids["ds_evt"],
                            "source_columns": ["event_id"],
                            "target_columns": ["nonexistent_col"],
                        },
                    },
                }
            ],
        },
    )
    sc = _assert_business_rejection(missing_col, expected_code="column_not_found")
    assert sc["errors"][0]["path"] == "/ops/0/fields/data_join/target_columns/0"
    assert "fk_acct_code" in sc["errors"][0]["candidates"]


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
                    "fields": {
                        "name": "fact_sales_ds",
                        "source_kind": "table",
                        "connection_id": conn_id,
                        "schema_name": "dw_met",
                        "table_name": "fact_sales",
                    },
                },
                # Metric in same batch omitting dataset_id inside measure, time_field, and filters[].column!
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
    metric = _call(mcp_client, "get_element", {"session_id": session["id"], "id": by_ref["m_paid"]})[
        "structuredContent"
    ]["definition"]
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

    # 2. Invalid operator 'gte' -> suggests 'ge' + value-count rules + candidates (<= 10).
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
    assert "ge" in sc["errors"][0]["fix"]
    assert sc["errors"][0]["candidates"][0] == "ge"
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
                        "filters": [
                            {
                                "column": {"dataset_id": other_ds_id, "column": "order_status"},
                                "operator": "eq",
                                "values": ["paid"],
                            }
                        ],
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
                        "filters": [
                            {"column": {"column": "pay_amt"}, "operator": "ge", "values": [10]}
                        ],
                    },
                }
            ],
        },
    )
    sc = _assert_business_rejection(missing_res, expected_code="column_not_found")
    assert sc["errors"][0]["path"] == "/ops/0/fields/filters/0/column/column"
    assert sc["errors"][0]["candidates"][0] == "pay_amount"


def test_add_objects_from_tables_bare_column_resolution_ambiguity_and_values_hint(mcp_client):  # noqa: F811
    """Bare column name in value_types[].columns[] auto-qualifies when unique across expanded
    properties, returns directly submittable qualified candidates when ambiguous, and rejects
    object-array values with a clear scalar-array fix."""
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

    # 1. Object array in values -> clear scalar-array fix.
    bad_vals = _call(
        mcp_client,
        "add_objects_from_tables",
        {
            "session_id": session["id"],
            "objects": [{"table": "dw_vt.dim_shop", "name": "vt_shop"}],
            "value_types": [
                {
                    "name": "shop_status_vt",
                    "columns": ["shop_status"],
                    "values": [{"value": "active", "display_name": "营业中"}],
                }
            ],
        },
    )
    sc = _assert_business_rejection(bad_vals)
    assert "标量数组" in sc["errors"][0]["fix"]

    # 2. Ambiguous bare column name 'common_status' -> returns directly submittable qualified refs.
    ambig_col = _call(
        mcp_client,
        "add_objects_from_tables",
        {
            "session_id": session["id"],
            "objects": [
                {"table": "dw_vt.dim_shop", "name": "vt_shop"},
                {"table": "dw_vt.fact_bill", "name": "vt_bill"},
            ],
            "value_types": [
                {
                    "name": "common_status_vt",
                    "columns": ["common_status"],
                    "values": ["open", "closed"],
                }
            ],
        },
    )
    sc = _assert_business_rejection(ambig_col, expected_code="value_type_column_ambiguous")
    assert sc["errors"][0]["path"] == "/value_types/0/columns/0"
    assert sc["errors"][0]["candidates"] == ["vt_shop.common_status", "vt_bill.common_status"]

    # 3. Unique bare column name 'shop_status' -> auto-qualifies and succeeds!
    ok_res = _call(
        mcp_client,
        "add_objects_from_tables",
        {
            "session_id": session["id"],
            "objects": [
                {"table": "dw_vt.dim_shop", "name": "vt_shop"},
                {"table": "dw_vt.fact_bill", "name": "vt_bill"},
            ],
            "value_types": [
                {
                    "name": "shop_status_vt",
                    "columns": ["shop_status"],
                    "values": ["active", "closed"],
                }
            ],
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
    sc = _assert_business_rejection(res)
    paths = [e["path"] for e in sc["errors"]]
    assert "/ops/0/fields" in paths
    assert "/ops/2/fields" in paths
    assert "/ops/1/fields" not in paths


def test_review_link_join_candidates_all_sessions_priority_disappear_and_missing(mcp_client):  # noqa: F811
    """list_changes(view=review) yields link_join_candidate for non-import sessions with
    priority synced_foreign_key > draft_binding > column_name_clue > comment_clue, lists missing
    when evidence is insufficient, paginates, and disappears after data_join is filled."""
    session = create_session(mcp_client)
    conn_id = _seed_tables(
        mcp_client,
        "星港候选库",
        "mysql",
        "dw_cand",
        [
            {
                "name": "fact_orders",
                "primary_key": ["order_id"],
                "foreign_keys": [
                    {
                        "constrained_columns": ["buyer_code"],
                        "referred_schema": "dw_cand",
                        "referred_table": "dim_buyers",
                        "referred_columns": ["buyer_id"],
                    }
                ],
                "columns": [
                    {"name": "order_id", "type": "VARCHAR(32)", "nullable": False},
                    {"name": "buyer_code", "type": "VARCHAR(32)", "nullable": True, "comment": "下单买家"},
                    {"name": "shop_ref", "type": "VARCHAR(32)", "nullable": True, "comment": "所属星港门店编号"},
                    {"name": "tenant_id", "type": "VARCHAR(32)", "nullable": True},
                    {"name": "sku_no", "type": "VARCHAR(32)", "nullable": True},
                ],
            },
            {
                "name": "dim_buyers",
                "primary_key": ["buyer_id"],
                "foreign_keys": [],
                "columns": [
                    {"name": "buyer_id", "type": "VARCHAR(32)", "nullable": False},
                ],
            },
            {
                "name": "dim_stores",
                "primary_key": ["store_code"],
                "foreign_keys": [],
                "columns": [
                    {"name": "store_code", "type": "VARCHAR(32)", "nullable": False},
                ],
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
                {"operation": "create", "target_kind": "object_type", "client_ref": "store", "fields": {"name": "cand_store", "display_name": "星港门店"}},
                {"operation": "create", "target_kind": "object_type", "client_ref": "sku", "fields": {"name": "cand_sku", "display_name": "商品SKU"}},
                {"operation": "create", "target_kind": "object_type", "client_ref": "unmapped_obj", "fields": {"name": "cand_unmapped", "display_name": "无表对象"}},
                {"operation": "create", "target_kind": "dataset", "client_ref": "ds_ord", "fields": {"name": "ds_cand_orders", "source_kind": "table", "connection_id": conn_id, "schema_name": "dw_cand", "table_name": "fact_orders"}},
                {"operation": "create", "target_kind": "dataset", "client_ref": "ds_buyer", "fields": {"name": "ds_cand_buyers", "source_kind": "table", "connection_id": conn_id, "schema_name": "dw_cand", "table_name": "dim_buyers"}},
                {"operation": "create", "target_kind": "dataset", "client_ref": "ds_store", "fields": {"name": "ds_cand_stores", "source_kind": "table", "connection_id": conn_id, "schema_name": "dw_cand", "table_name": "dim_stores"}},
                {"operation": "create", "target_kind": "dataset", "client_ref": "ds_sku", "fields": {"name": "ds_cand_skus", "source_kind": "table", "connection_id": conn_id, "schema_name": "dw_cand", "table_name": "dim_skus"}},
                {"operation": "create", "target_kind": "mapping", "fields": {"type_id": {"client_ref": "ord"}, "binding_mode": "independent", "sources": [{"id": "main", "dataset_id": {"client_ref": "ds_ord"}, "key_columns": ["order_id"]}], "fields": {}}},
                {"operation": "create", "target_kind": "mapping", "fields": {"type_id": {"client_ref": "buyer"}, "binding_mode": "independent", "sources": [{"id": "main", "dataset_id": {"client_ref": "ds_buyer"}, "key_columns": ["buyer_id"]}], "fields": {}}},
                {"operation": "create", "target_kind": "mapping", "fields": {"type_id": {"client_ref": "store"}, "binding_mode": "independent", "sources": [{"id": "main", "dataset_id": {"client_ref": "ds_store"}, "key_columns": ["store_code"]}], "fields": {}}},
                {"operation": "create", "target_kind": "mapping", "fields": {"type_id": {"client_ref": "sku"}, "binding_mode": "independent", "sources": [{"id": "main", "dataset_id": {"client_ref": "ds_sku"}, "key_columns": ["tenant_id", "sku_no"]}], "fields": {}}},
                # 4 unbound links covering FK, composite name clue, comment clue, and insufficient evidence.
                {"operation": "create", "target_kind": "link_type", "client_ref": "lnk_fk", "fields": {"name": "order_buyer", "source_type_id": {"client_ref": "ord"}, "target_type_id": {"client_ref": "buyer"}, "multiplicity": "many_to_one"}},
                {"operation": "create", "target_kind": "link_type", "client_ref": "lnk_comp", "fields": {"name": "order_sku", "source_type_id": {"client_ref": "ord"}, "target_type_id": {"client_ref": "sku"}, "multiplicity": "many_to_one"}},
                {"operation": "create", "target_kind": "link_type", "client_ref": "lnk_comment", "fields": {"name": "order_store", "source_type_id": {"client_ref": "ord"}, "target_type_id": {"client_ref": "store"}, "multiplicity": "many_to_one"}},
                {"operation": "create", "target_kind": "link_type", "client_ref": "lnk_missing", "fields": {"name": "order_unmapped", "source_type_id": {"client_ref": "ord"}, "target_type_id": {"client_ref": "unmapped_obj"}, "multiplicity": "many_to_one"}},
            ],
        },
    )["structuredContent"]
    assert setup["ok"] is True, setup
    ids = {w["client_ref"]: w["target_id"] for w in setup["written"] if w.get("client_ref")}

    # Paginate all review items (limit=2).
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

    # 1. Synced FK candidate (different column names buyer_code -> buyer_id).
    fk_item = by_target[ids["lnk_fk"]]
    assert len(fk_item["candidates"]) == 1
    fk_cand = fk_item["candidates"][0]
    assert fk_cand["dataset_id"] == ids["ds_ord"]
    assert fk_cand["source_columns"] == ["order_id"]
    assert fk_cand["target_columns"] == ["buyer_code"]
    assert fk_cand["source_key"] == {"kind": "mapping_key"}
    assert fk_cand["target_key"] == {"kind": "mapping_key"}
    assert fk_cand["basis"]["kind"] == "synced_foreign_key"
    assert fk_cand["basis"]["is_clue"] is False

    # 2. Composite column-name overlap clue (explicitly marked is_clue=True).
    comp_item = by_target[ids["lnk_comp"]]
    assert comp_item["candidates"]
    comp_cand = comp_item["candidates"][0]
    assert comp_cand["source_columns"] == ["order_id"]
    assert comp_cand["target_columns"] == ["tenant_id", "sku_no"]
    assert comp_cand["basis"]["kind"] == "column_name_clue"
    assert comp_cand["basis"]["is_clue"] is True

    # 3. Comment clue (explicitly marked is_clue=True).
    comment_item = by_target[ids["lnk_comment"]]
    assert comment_item["candidates"]
    assert comment_item["candidates"][0]["target_columns"] == ["shop_ref"]
    assert comment_item["candidates"][0]["basis"]["kind"] == "comment_clue"
    assert comment_item["candidates"][0]["basis"]["is_clue"] is True

    # 4. Insufficient evidence lists missing items.
    missing_item = by_target[ids["lnk_missing"]]
    assert missing_item["candidates"] == []
    assert missing_item["missing"]

    # 5. Submitting the FK candidate via apply_changes succeeds and makes it disappear from review!
    applied = _call(
        mcp_client,
        "apply_changes",
        {
            "session_id": session["id"],
            "ops": [
                {
                    "operation": "patch",
                    "target_kind": "link_type",
                    "target_id": ids["lnk_fk"],
                    "fields": {
                        "data_join": {
                            "dataset_id": fk_cand["dataset_id"],
                            "source_columns": fk_cand["source_columns"],
                            "target_columns": fk_cand["target_columns"],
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
        {"session_id": session["id"], "view": "review", "element_id": ids["lnk_fk"]},
    )["structuredContent"]
    assert after_review["review_items"] == []

    # 6. Write always re-validates (tampered candidate column is rejected even if dataset exists).
    tampered = _call(
        mcp_client,
        "apply_changes",
        {
            "session_id": session["id"],
            "ops": [
                {
                    "operation": "patch",
                    "target_kind": "link_type",
                    "target_id": ids["lnk_comp"],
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
    # Ensure a fresh unrelated UUID is not mistakenly matched.
    assert str(uuid4()) not in by_target


def test_one_to_one_both_sides_composite_order_mismatch_and_self_link_third_party(mcp_client):  # noqa: F811
    """Verify one_to_one checks both endpoints, composite order mismatch without identifier rejects,
    and third-party / self-link join candidates work end-to-end."""
    session = create_session(mcp_client)
    conn_id = _seed_tables(
        mcp_client,
        "星港拓扑库",
        "mysql",
        "dw_topo",
        [
            {
                "name": "dim_node",
                "primary_key": ["node_code"],
                "foreign_keys": [],
                "columns": [
                    {"name": "node_code", "type": "VARCHAR(32)", "nullable": False},
                    {"name": "region", "type": "VARCHAR(32)", "nullable": True},
                ],
            },
            {
                "name": "rel_node_dep",
                "primary_key": ["from_node", "to_node"],
                "foreign_keys": [
                    {
                        "constrained_columns": ["from_node"],
                        "referred_schema": "dw_topo",
                        "referred_table": "dim_node",
                        "referred_columns": ["node_code"],
                    },
                    {
                        "constrained_columns": ["to_node"],
                        "referred_schema": "dw_topo",
                        "referred_table": "dim_node",
                        "referred_columns": ["node_code"],
                    },
                ],
                "columns": [
                    {"name": "from_node", "type": "VARCHAR(32)", "nullable": False},
                    {"name": "to_node", "type": "VARCHAR(32)", "nullable": False},
                ],
            },
            {
                "name": "dim_pair_only_pk",
                "primary_key": ["k1", "k2"],
                "foreign_keys": [],
                "columns": [
                    {"name": "k1", "type": "VARCHAR(32)", "nullable": False},
                    {"name": "k2", "type": "VARCHAR(32)", "nullable": False},
                ],
            },
            {
                "name": "fact_pair_ref",
                "primary_key": ["ref_id"],
                "foreign_keys": [],
                "columns": [
                    {"name": "ref_id", "type": "VARCHAR(32)", "nullable": False},
                    {"name": "k1", "type": "VARCHAR(32)", "nullable": False},
                    {"name": "k2", "type": "VARCHAR(32)", "nullable": False},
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
                {"operation": "create", "target_kind": "object_type", "client_ref": "node", "fields": {"name": "topo_node"}},
                {"operation": "create", "target_kind": "property", "client_ref": "p_node_code", "fields": {"owner_type_id": {"client_ref": "node"}, "name": "node_code", "value_kind": "string", "required": True, "identifier": True, "unique": True}},
                {"operation": "create", "target_kind": "property", "client_ref": "p_region", "fields": {"owner_type_id": {"client_ref": "node"}, "name": "region", "value_kind": "string"}},
                {"operation": "create", "target_kind": "object_type", "client_ref": "pair", "fields": {"name": "topo_pair"}},
                {"operation": "create", "target_kind": "object_type", "client_ref": "ref_obj", "fields": {"name": "topo_ref"}},
                {"operation": "create", "target_kind": "dataset", "client_ref": "ds_node", "fields": {"name": "ds_dim_node", "source_kind": "table", "connection_id": conn_id, "schema_name": "dw_topo", "table_name": "dim_node"}},
                {"operation": "create", "target_kind": "dataset", "client_ref": "ds_dep", "fields": {"name": "ds_rel_node_dep", "source_kind": "table", "connection_id": conn_id, "schema_name": "dw_topo", "table_name": "rel_node_dep"}},
                {"operation": "create", "target_kind": "dataset", "client_ref": "ds_pair", "fields": {"name": "ds_dim_pair", "source_kind": "table", "connection_id": conn_id, "schema_name": "dw_topo", "table_name": "dim_pair_only_pk"}},
                {"operation": "create", "target_kind": "dataset", "client_ref": "ds_ref", "fields": {"name": "ds_fact_pair_ref", "source_kind": "table", "connection_id": conn_id, "schema_name": "dw_topo", "table_name": "fact_pair_ref"}},
                {"operation": "create", "target_kind": "mapping", "fields": {"type_id": {"client_ref": "node"}, "binding_mode": "independent", "sources": [{"id": "main", "dataset_id": {"client_ref": "ds_node"}, "key_columns": ["node_code"]}], "fields": {"node_code": {"kind": "column", "source_id": "main", "column": "node_code"}, "region": {"kind": "column", "source_id": "main", "column": "region"}}}},
                {"operation": "create", "target_kind": "mapping", "fields": {"type_id": {"client_ref": "pair"}, "binding_mode": "independent", "sources": [{"id": "main", "dataset_id": {"client_ref": "ds_pair"}, "key_columns": ["k1", "k2"]}], "fields": {}}},
                {"operation": "create", "target_kind": "mapping", "fields": {"type_id": {"client_ref": "ref_obj"}, "binding_mode": "independent", "sources": [{"id": "main", "dataset_id": {"client_ref": "ds_ref"}, "key_columns": ["ref_id"]}], "fields": {}}},
                {"operation": "create", "target_kind": "link_type", "client_ref": "lnk_self", "fields": {"name": "depends_on", "source_type_id": {"client_ref": "node"}, "target_type_id": {"client_ref": "node"}, "multiplicity": "many_to_many"}},
            ],
        },
    )["structuredContent"]
    assert setup["ok"] is True, setup
    ids = {w["client_ref"]: w["target_id"] for w in setup["written"] if w.get("client_ref")}

    # 1. Third-party self-link review candidate discovered via two synced FKs on rel_node_dep.
    rev = _call(
        mcp_client,
        "list_changes",
        {"session_id": session["id"], "view": "review", "element_id": ids["lnk_self"]},
    )["structuredContent"]
    assert len(rev["review_items"]) == 1
    cands = rev["review_items"][0]["candidates"]
    assert any(
        c["dataset_id"] == ids["ds_dep"]
        and c["source_columns"] == ["from_node"]
        and c["target_columns"] == ["to_node"]
        and c["basis"]["kind"] == "synced_foreign_key"
        for c in cands
    ), cands

    # 2. Submitting self-link with minimal data_join succeeds and removes review candidate.
    patched = _call(
        mcp_client,
        "apply_changes",
        {
            "session_id": session["id"],
            "ops": [
                {
                    "operation": "patch",
                    "target_kind": "link_type",
                    "target_id": ids["lnk_self"],
                    "fields": {
                        "data_join": {
                            "dataset_id": ids["ds_dep"],
                            "source_columns": ["from_node"],
                            "target_columns": ["to_node"],
                        }
                    },
                }
            ],
        },
    )["structuredContent"]
    assert patched["ok"] is True, patched
    assert (
        _call(
            mcp_client,
            "list_changes",
            {"session_id": session["id"], "view": "review", "element_id": ids["lnk_self"]},
        )["structuredContent"]["review_items"]
        == []
    )

    # 3. Composite key order mismatch when endpoint only has mapping_key ['k1', 'k2'] -> rejected!
    order_fail = _call(
        mcp_client,
        "apply_changes",
        {
            "session_id": session["id"],
            "ops": [
                {
                    "operation": "create",
                    "target_kind": "link_type",
                    "fields": {
                        "name": "ref_to_pair_wrong_order",
                        "source_type_id": ids["ref_obj"],
                        "target_type_id": ids["pair"],
                        "multiplicity": "many_to_one",
                        "data_join": {
                            "dataset_id": ids["ds_ref"],
                            "source_columns": ["ref_id"],
                            "target_columns": ["k2", "k1"],
                        },
                    },
                }
            ],
        },
    )
    sc = _assert_business_rejection(order_fail, expected_code="data_join_key_order_mismatch")
    assert "['k1', 'k2']" in sc["errors"][0]["fix"]

    # 4. One-to-one direct join requires BOTH source and target to be unique!
    o2o_fail = _call(
        mcp_client,
        "apply_changes",
        {
            "session_id": session["id"],
            "ops": [
                {
                    "operation": "create",
                    "target_kind": "link_type",
                    "fields": {
                        "name": "node_one_to_one_bad_src",
                        "source_type_id": ids["node"],
                        "target_type_id": ids["node"],
                        "multiplicity": "one_to_one",
                        "data_join": {
                            "source_property_ids": [ids["p_region"]],
                            "target_property_ids": [ids["p_node_code"]],
                        },
                    },
                }
            ],
        },
    )
    sc = _assert_business_rejection(o2o_fail, expected_code="source_key_not_unique")
    assert sc["errors"][0]["path"] == "/ops/0/fields/data_join/source_property_ids"
    assert sc["errors"][0]["candidates"]

