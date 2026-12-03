"""Modeling review items derived from a session's import and synced metadata."""

from collections import defaultdict

from sqlalchemy.orm import Session

from ontofoundry_api.domain.core import CoreDraft, ValueKind
from ontofoundry_api.domain.validation import physical_value_kind
from ontofoundry_api.services.imports import session_import_review_items


def _snapshot_candidates(draft: CoreDraft, tables: list[dict]):
    tables_by_name = defaultdict(list)
    for table in tables:
        tables_by_name[table["table_name"]].append(table)

    for dataset in draft.datasets:
        if dataset.snapshot_date_column or dataset.source_kind != "table":
            continue
        matches = tables_by_name[dataset.table_name]
        if dataset.connection_id:
            matches = [
                table
                for table in matches
                if table["connection_id"] == dataset.connection_id
                and table["schema_name"] == (dataset.schema_name or table["default_schema"])
            ]
        elif dataset.schema_name:
            matches = [
                table for table in matches if table["schema_name"] == dataset.schema_name
            ]
        if len(matches) != 1:
            continue
        table = matches[0]
        columns = [
            {
                "name": column["name"],
                "physical_type": column["type"],
                "comment": column.get("comment") or "",
            }
            for column in table["columns"]
            if physical_value_kind(column.get("type"))
            in (ValueKind.DATE, ValueKind.DATETIME)
        ]
        if columns:
            yield {
                "kind": "snapshot_date_candidate",
                "target_kind": "dataset",
                "target_id": dataset.id,
                "message": "数据集未声明快照日期列；同步表结构提供日期候选，需核对行语义",
                "basis": {
                    "connection_id": table["connection_id"],
                    "schema_name": table["schema_name"],
                    "table_name": table["table_name"],
                    "observed_at": table["observed_at"],
                    "columns": columns,
                },
            }


def review_items(
    db: Session,
    workspace_id: str,
    session_id: str,
    draft: CoreDraft,
    tables: list[dict],
) -> list[dict]:
    return [
        *session_import_review_items(db, workspace_id, session_id, draft),
        *_snapshot_candidates(draft, tables),
    ]
