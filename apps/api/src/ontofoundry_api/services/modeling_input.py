"""Table structure payload helpers retained for existing table-metadata callers.

Work-pack assembly and DataAgent file uploads were removed when modeling moved
to the session-scoped modeling MCP endpoint (design 2026-12-01).
"""

from __future__ import annotations

import json
from typing import Any

from ontofoundry_api.db_models import MaterialRecord, utc_now
from ontofoundry_api.services.material_store import store_text_material


def encode(value: Any) -> bytes:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode()


def linked_tables_payload(details: list[dict]) -> tuple[list[dict], bytes]:
    """Catalog entries and full table structure payload."""
    catalog, full = [], []
    ordered = sorted(
        details,
        key=lambda item: (item["connection"].id, item["schema_name"] or "", item["table"]["name"]),
    )
    for number, item in enumerate(ordered, 1):
        table, connection = item["table"], item["connection"]
        ref = f"{item['schema_name']}.{table['name']}" if item["schema_name"] else table["name"]
        key = f"t{number}"
        catalog.append(
            {
                "key": key,
                "table": ref,
                "connection": connection.name,
                "kind": table.get("kind", "table"),
                "comment": table.get("comment") or "",
                "column_count": len(table.get("columns", [])),
            }
        )
        full.append(
            {
                "key": key,
                "table": ref,
                "connection_id": connection.id,
                "connection": connection.name,
                "dialect": connection.kind,
                "schema_name": item["schema_name"],
                "table_name": table["name"],
                "kind": table.get("kind", "table"),
                "comment": table.get("comment") or "",
                "primary_key": table.get("primary_key")
                or [c["name"] for c in table.get("columns", []) if c.get("primary_key")],
                "foreign_keys": [
                    {
                        k: f.get(k)
                        for k in (
                            "constrained_columns",
                            "referred_schema",
                            "referred_table",
                            "referred_columns",
                        )
                    }
                    for f in sorted(
                        table.get("foreign_keys", []),
                        key=lambda f: encode(
                            {
                                k: f.get(k)
                                for k in (
                                    "constrained_columns",
                                    "referred_schema",
                                    "referred_table",
                                    "referred_columns",
                                )
                            }
                        ),
                    )
                ],
                "columns": [
                    {
                        "name": c["name"],
                        "type": c.get("type"),
                        "value_kind": _value_kind(c.get("type")),
                        "nullable": c.get("nullable"),
                        "comment": c.get("comment") or "",
                    }
                    for c in table.get("columns", [])
                ],
            }
        )
    return catalog, json.dumps({"tables": full}, indent=2, ensure_ascii=False).encode("utf-8")


def _value_kind(physical_type) -> str:
    """The property value kind a column maps to."""
    from ontofoundry_api.domain.validation import physical_value_kind

    kind = physical_value_kind(physical_type)
    return kind.value if kind is not None else "string"


def store_linked_tables_receipt(
    db,
    settings,
    workspace_id: str,
    linked_tables: list[dict],
) -> tuple[list[dict], MaterialRecord]:
    """Pin registered structure as ordinary material in the caller's transaction."""
    from ontofoundry_api.services.dataset_sources import linked_table_details

    details = linked_table_details(db, workspace_id, linked_tables)
    catalog, content = linked_tables_payload(details)
    connections = {item["connection"].id: item["connection"].name for item in details}
    label = (
        next(iter(connections.values()))
        if len(connections) == 1
        else f"多连接（{len(connections)}）"
    )
    label = label.replace("/", "／").replace("\\", "＼")[:200]
    name = f"表结构收据 · {label} · {utc_now().date().isoformat()}"
    material = store_text_material(
        db, settings, workspace_id, name, content.decode("utf-8"), origin="table_receipt",
    )
    return catalog, material
