"""Session-scoped modeling MCP read tools (MM-05, MM-07, MM-09, MM-14)."""

from __future__ import annotations

import bisect
import csv
import hashlib
import io
import json
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any, Literal
from uuid import UUID

from fastapi.encoders import jsonable_encoder
from pydantic import Field
from sqlalchemy import and_, or_, select
from sqlalchemy.orm import Session

from ontofoundry_api.api.auth import Principal
from ontofoundry_api.db_models import (
    ChangeEventRecord,
    ConnectionRecord,
    MaterialRecord,
    MetadataSnapshotRecord,
    ModelingSessionRecord,
    UserRecord,
    WorkspaceRecord,
)
from ontofoundry_api.domain.core import CoreDraft, Strict
from ontofoundry_api.domain.graph import read_only_index
from ontofoundry_api.domain.validation import physical_value_kind
from ontofoundry_api.services.access import (
    authorization_fingerprint,
    can_read_instances,
    can_read_mappings,
    require_edit,
)
from ontofoundry_api.services.cursors import decode_cursor, encode_cursor
from ontofoundry_api.services.element_diff import field_changes
from ontofoundry_api.services.errors import ForbiddenError, NotFoundError, ServiceError
from ontofoundry_api.services.instance_store import baseline as instance_baseline
from ontofoundry_api.services.instance_store import require_open_session
from ontofoundry_api.services.material_source import (
    MaterialLineTooLong,
    MaterialSourceMissing,
    iter_material_lines,
    line_start_offsets,
    material_source_path,
    split_material_lines,
)
from ontofoundry_api.services.mcp_ontology import (
    read_element_in_content,
    reverse_references_in_content,
)
from ontofoundry_api.services.metadata_catalog import schema_allowed
from ontofoundry_api.services.ontology_search import search_elements_in_content
from ontofoundry_api.services.sessions import session_draft

# Design §6: keep each read page within 12 KiB (under DataAgent's 16 KiB fold
# threshold) while always returning a single oversized item in full.
MODELING_PAGE_BYTES = 12 * 1024
# Structured material views (outline / json_pointer) load the full file into memory
# and are capped at 5 MiB; larger files must be read via streaming start_line/end_line.
MAX_STRUCTURED_MATERIAL_BYTES = 5 * 1024 * 1024
# Streaming line reads cap a single physical line at 64 KiB so minified huge lines
# cannot exhaust memory or stall pagination.
MAX_MATERIAL_LINE_BYTES = 64 * 1024
MODELING_SCOPES = frozenset({"ontology:read", "mappings:read", "instances:read"})

ModelingElementKind = Literal[
    "object_type",
    "property",
    "link_type",
    "rule",
    "metric",
    "dataset",
    "mapping",
    "value_type",
    "action",
    "material_object",
    "material_link",
]


class _SessionToolInput(Strict):
    session_id: str = Field(min_length=1, max_length=64)


class ListChangesInput(_SessionToolInput):
    element_id: UUID | None = None
    actor_kind: Literal["human", "agent", "import"] | None = None
    actor_id: str | None = Field(default=None, min_length=1, max_length=64)
    limit: int = Field(default=20, ge=1, le=100)
    cursor: str | None = None


class ListTablesInput(_SessionToolInput):
    query: str = Field(default="", max_length=240)
    names: list[str] | None = Field(default=None, max_length=200)
    connection_id: str | None = Field(default=None, min_length=1, max_length=64)
    schema_name: str | None = Field(default=None, max_length=240)
    kind: Literal["table", "view"] | None = None
    limit: int = Field(default=50, ge=1, le=200)
    cursor: str | None = None


class TableSelector(Strict):
    table_name: str = Field(min_length=1, max_length=240)
    schema_name: str | None = Field(default=None, max_length=240)
    connection_id: str | None = Field(default=None, min_length=1, max_length=64)


class DescribeTablesInput(_SessionToolInput):
    tables: list[str | TableSelector] = Field(min_length=1, max_length=50)
    column_query: str = Field(default="", max_length=240)
    limit: int = Field(default=20, ge=1, le=50)
    cursor: str | None = None


class ReadMaterialInput(_SessionToolInput):
    material_id: str | None = Field(default=None, min_length=1, max_length=64)
    query: str = Field(default="", max_length=240)
    include_archived: bool = False
    start_line: int | None = Field(default=None, ge=1)
    end_line: int | None = Field(default=None, ge=1)
    outline: bool = False
    json_pointer: str | None = Field(default=None, max_length=512)
    limit: int = Field(default=50, ge=1, le=200)
    cursor: str | None = None


class SearchElementsInput(_SessionToolInput):
    query: str = Field(default="", max_length=240)
    kinds: list[ModelingElementKind] | None = None
    expand: bool = True
    limit: int = Field(default=30, ge=1, le=100)
    cursor: str | None = None


class GetElementInput(_SessionToolInput):
    id: UUID
    include_evidence: bool = False
    cursor: str | None = None


INPUTS = {
    "list_changes": ListChangesInput,
    "list_tables": ListTablesInput,
    "describe_tables": DescribeTablesInput,
    "read_material": ReadMaterialInput,
    "search_elements": SearchElementsInput,
    "get_element": GetElementInput,
}


@dataclass(frozen=True)
class ModelingSessionContext:
    session: ModelingSessionRecord
    workspace_id: str
    principal: Principal
    mappings_readable: bool
    instances_readable: bool
    auth_fingerprint: str


def _field_error(
    message: str,
    *,
    code: str,
    path: str,
    status_code: int = 422,
    **extra: Any,
) -> ServiceError:
    error_code = "cursor_invalid" if code == "INVALID_CURSOR" else code.lower()
    return ServiceError(
        message,
        code=code,
        status_code=status_code,
        details={
            **extra,
            "errors": [{"path": path, "code": error_code, "message": message}],
        },
    )


def _args_digest(args: Strict) -> str:
    """Fixed-length digest of tool filter arguments so signed cursors stay compact."""
    payload = json.dumps(
        args.model_dump(mode="json", exclude={"cursor"}),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _decode_cursor(settings, cursor: str | None, context: list[Any]):
    try:
        return decode_cursor(settings, cursor, context)
    except ServiceError as exc:
        if exc.code == "INVALID_CURSOR":
            raise _field_error(
                str(exc),
                code="INVALID_CURSOR",
                path="/cursor",
                status_code=exc.status_code,
            ) from exc
        raise


def _pack_tail_list(
    base: dict[str, Any],
    tail: Sequence[Any],
    *,
    key: str,
    total_key: str,
    cursor_key: str = "next_cursor",
    settings,
    cursor_context: list[Any],
    section: dict[str, Any],
    budget: int = MODELING_PAGE_BYTES,
    min_items: int = 0,
    max_items: int | None = None,
) -> dict[str, Any]:
    """Fit as many leading entries of `tail` as stay within `budget`, with total + cursor."""
    total = len(tail)
    cap = total if max_items is None else min(total, max_items)

    def make(count: int) -> dict[str, Any]:
        nxt = (
            encode_cursor(settings, cursor_context, count, section)
            if count < total
            else None
        )
        return {
            **base,
            key: list(tail[:count]),
            total_key: total,
            cursor_key: nxt,
        }

    full = make(cap)
    if _json_bytes(full) <= budget:
        return full
    lo, hi = min(min_items, cap), cap - 1
    best = make(lo)
    if _json_bytes(best) > budget:
        return best
    while lo < hi:
        mid = (lo + hi + 1) // 2
        cand = make(mid)
        if _json_bytes(cand) <= budget:
            lo = mid
            best = cand
        else:
            hi = mid - 1
    return best


def _json_bytes(value: Any) -> int:
    encoded = jsonable_encoder(value)
    return len(json.dumps(encoded, ensure_ascii=False).encode("utf-8"))


def _paginate_items(
    items: Sequence[Any],
    *,
    offset: int,
    limit: int,
    settings,
    cursor_context: list[Any],
    build_envelope: Callable[[list[Any], str | None], dict[str, Any]],
    section: dict[str, Any] | None = None,
    budget: int = MODELING_PAGE_BYTES,
) -> dict[str, Any]:
    """Pack as many items as fit within `budget`, always returning >= 1 if any remain."""
    total = len(items)
    if offset >= total:
        return build_envelope([], None)
    end_limit = min(total, offset + limit)
    page: list[Any] = []
    for idx in range(offset, end_limit):
        page.append(items[idx])
        next_offset = offset + len(page)
        next_cursor = (
            encode_cursor(settings, cursor_context, next_offset, section)
            if next_offset < total
            else None
        )
        candidate = build_envelope(page, next_cursor)
        if _json_bytes(candidate) > budget:
            if len(page) == 1:
                # Single oversized item is returned in full without truncation (design §6).
                return candidate
            page.pop()
            break
    next_offset = offset + len(page)
    next_cursor = (
        encode_cursor(settings, cursor_context, next_offset, section)
        if next_offset < total
        else None
    )
    return build_envelope(page, next_cursor)


def resolve_modeling_session(
    db: Session,
    session_id: str,
    build_principal: Callable[[UserRecord, str], Principal],
) -> ModelingSessionContext:
    """Resolve session -> workspace -> creator edit permission -> open session (MM-05)."""
    record = db.get(ModelingSessionRecord, session_id)
    if record is None or record.draft_json.get("schema_version") != "core-1":
        raise _field_error(
            "建模会话不存在",
            code="SESSION_NOT_FOUND",
            path="/session_id",
            status_code=404,
        )
    workspace = db.get(WorkspaceRecord, record.workspace_id)
    if workspace is None:
        raise NotFoundError("工作空间不存在", code="WORKSPACE_NOT_FOUND")
    creator = db.get(UserRecord, record.created_by)
    if creator is None:
        raise ForbiddenError("会话创建人不存在", code="SESSION_CREATOR_NOT_FOUND")
    principal = build_principal(creator, record.workspace_id)
    require_edit(db, record.workspace_id, principal)
    try:
        require_open_session(record)
    except ServiceError as exc:
        if exc.code == "SESSION_ABANDONED":
            raise _field_error(
                str(exc),
                code="SESSION_ABANDONED",
                path="/session_id",
                status_code=exc.status_code,
            ) from exc
        raise
    return ModelingSessionContext(
        session=record,
        workspace_id=record.workspace_id,
        principal=principal,
        mappings_readable=can_read_mappings(db, record.workspace_id, principal),
        instances_readable=can_read_instances(db, record.workspace_id, principal),
        auth_fingerprint=authorization_fingerprint(db, record.workspace_id, principal),
    )


def _session_content(
    db: Session, ctx: ModelingSessionContext
) -> tuple[CoreDraft, list[dict], int]:
    draft = read_only_index(CoreDraft.model_validate(session_draft(ctx.session)))
    if ctx.instances_readable:
        base = instance_baseline(db, ctx.workspace_id, ctx.session.id)
        return draft, base["items"], base["change_sequence"]
    return draft, [], 0


# --- list_changes -----------------------------------------------------------


def _list_changes(
    db: Session,
    ctx: ModelingSessionContext,
    args: ListChangesInput,
    settings,
) -> dict[str, Any]:
    last_publish = db.scalar(
        select(ChangeEventRecord)
        .where(
            ChangeEventRecord.workspace_id == ctx.workspace_id,
            ChangeEventRecord.session_id == ctx.session.id,
            ChangeEventRecord.subject == "version",
            ChangeEventRecord.action == "published",
        )
        .order_by(
            ChangeEventRecord.at.desc(),
            ChangeEventRecord.seq.desc(),
            ChangeEventRecord.id.desc(),
        )
        .limit(1)
    )
    query = select(ChangeEventRecord).where(
        ChangeEventRecord.workspace_id == ctx.workspace_id,
        ChangeEventRecord.session_id == ctx.session.id,
        ChangeEventRecord.subject == "draft",
    )
    if last_publish is not None:
        query = query.where(
            or_(
                ChangeEventRecord.at > last_publish.at,
                and_(
                    ChangeEventRecord.at == last_publish.at,
                    ChangeEventRecord.seq > last_publish.seq,
                ),
                and_(
                    ChangeEventRecord.at == last_publish.at,
                    ChangeEventRecord.seq == last_publish.seq,
                    ChangeEventRecord.id > last_publish.id,
                ),
            )
        )
    if args.element_id is not None:
        query = query.where(ChangeEventRecord.target_id == str(args.element_id))
    if args.actor_kind is not None:
        query = query.where(ChangeEventRecord.actor_kind == args.actor_kind)
    if args.actor_id is not None:
        query = query.where(ChangeEventRecord.actor_id == args.actor_id)

    rows = list(
        db.scalars(
            query.order_by(
                ChangeEventRecord.at.desc(),
                ChangeEventRecord.seq.desc(),
                ChangeEventRecord.id.desc(),
            )
        ).all()
    )
    cursor_context = [
        ctx.session.id,
        ctx.workspace_id,
        "list_changes",
        _args_digest(args),
        ctx.auth_fingerprint,
        last_publish.id if last_publish is not None else None,
        rows[0].id if rows else None,
    ]
    offset, _ = _decode_cursor(settings, args.cursor, cursor_context)

    actor_ids = sorted({row.actor_id for row in rows})
    actor_names: dict[str, str] = {}
    if actor_ids:
        for user in db.scalars(select(UserRecord).where(UserRecord.id.in_(actor_ids))):
            actor_names[user.id] = user.display_name or user.username

    draft, instance_items, _ = _session_content(db, ctx)
    reverse_refs = reverse_references_in_content(
        draft,
        instance_items,
        include_mappings=ctx.mappings_readable,
        include_instances=ctx.instances_readable,
    )

    items = []
    for row in rows:
        diffs = (
            field_changes(row.before, row.after)
            if isinstance(row.before, dict) and isinstance(row.after, dict)
            else []
        )
        dependents = (
            [ref["id"] for ref in reverse_refs.get(row.target_id, [])]
            if row.target_id
            else []
        )
        items.append(
            {
                "id": row.id,
                "seq": row.seq,
                "at": row.at,
                "actor_id": row.actor_id,
                "actor_display_name": actor_names.get(row.actor_id),
                "actor_kind": row.actor_kind,
                "action": row.action,
                "target_kind": row.target_kind,
                "target_id": row.target_id,
                "before": row.before,
                "after": row.after,
                "field_changes": diffs,
                "cause_id": row.cause_id,
                "dependent_ids": dependents,
            }
        )

    return _paginate_items(
        items,
        offset=offset,
        limit=args.limit,
        settings=settings,
        cursor_context=cursor_context,
        build_envelope=lambda page, next_cursor: {
            "session_id": ctx.session.id,
            "workspace_id": ctx.workspace_id,
            "total": len(items),
            "items": page,
            "next_cursor": next_cursor,
        },
    )


# --- synced tables (list_tables, describe_tables) ---------------------------


def _workspace_synced_tables(db: Session, workspace_id: str) -> list[dict[str, Any]]:
    connections = {
        c.id: c
        for c in db.scalars(
            select(ConnectionRecord).where(ConnectionRecord.workspace_id == workspace_id)
        )
    }
    if not connections:
        return []
    snapshots = db.scalars(
        select(MetadataSnapshotRecord).where(
            MetadataSnapshotRecord.connection_id.in_(list(connections))
        )
    )
    entries: list[dict[str, Any]] = []
    for snapshot in snapshots:
        connection = connections[snapshot.connection_id]
        if not schema_allowed(connection, snapshot.schema_name):
            continue
        for table in snapshot.snapshot_json.get("tables", []):
            if table.get("missing"):
                continue
            columns = table.get("columns") or []
            primary_key = table.get("primary_key") or [
                c["name"] for c in columns if c.get("primary_key")
            ]
            observed_at = table.get("observed_at") or snapshot.observed_at
            if observed_at is not None and not isinstance(observed_at, str):
                observed_at = observed_at.isoformat()
            entries.append(
                {
                    "connection_id": connection.id,
                    "connection_name": connection.name,
                    "dialect": connection.kind,
                    "schema_name": snapshot.schema_name,
                    "table_name": table["name"],
                    "kind": table.get("kind", "table"),
                    "comment": table.get("comment") or "",
                    "primary_key": list(primary_key),
                    "foreign_keys": list(table.get("foreign_keys") or []),
                    "columns": columns,
                    "observed_at": observed_at,
                }
            )
    entries.sort(
        key=lambda e: (e["connection_name"], e["schema_name"], e["table_name"], e["connection_id"])
    )
    return entries


def _table_name_keys(entry: dict[str, Any]) -> set[str]:
    table_name = entry["table_name"]
    schema = entry["schema_name"]
    conn = entry["connection_name"]
    keys = {table_name.casefold()}
    if schema:
        keys.add(f"{schema}.{table_name}".casefold())
        keys.add(f"{conn}.{schema}.{table_name}".casefold())
    else:
        keys.add(f"{conn}.{table_name}".casefold())
    return keys


def _inferred_value_kind(physical_type: str | None) -> str:
    kind = physical_value_kind(physical_type)
    return kind.value if kind is not None else "string"


def _list_tables(
    db: Session,
    ctx: ModelingSessionContext,
    args: ListTablesInput,
    settings,
) -> dict[str, Any]:
    cursor_context = [
        ctx.session.id,
        ctx.workspace_id,
        "list_tables",
        _args_digest(args),
        ctx.auth_fingerprint,
    ]
    missing_section = {"kind": "missing_names"}
    offset, section = _decode_cursor(settings, args.cursor, cursor_context)
    if section is not None and section != missing_section:
        raise _field_error(
            "游标分段无效",
            code="INVALID_CURSOR",
            path="/cursor",
            status_code=422,
        )

    all_tables = _workspace_synced_tables(db, ctx.workspace_id)
    filtered = [
        t
        for t in all_tables
        if (args.connection_id is None or t["connection_id"] == args.connection_id)
        and (args.schema_name is None or t["schema_name"] == args.schema_name)
        and (args.kind is None or t["kind"] == args.kind)
    ]

    missing_names: list[str] = []
    if args.names is not None:
        requested = [n.strip() for n in args.names if n.strip()]
        requested_lower = {n.casefold() for n in requested}
        matched_requested: set[str] = set()
        by_names = []
        for entry in filtered:
            keys = _table_name_keys(entry)
            hits = keys & requested_lower
            if hits:
                matched_requested.update(hits)
                by_names.append(entry)
        missing_names = [n for n in requested if n.casefold() not in matched_requested]
        filtered = by_names

    tokens = list(dict.fromkeys(args.query.casefold().split()))
    ranked: list[tuple[int, int, int, dict[str, Any]]] = []
    for ordinal, entry in enumerate(filtered):
        columns = entry["columns"]
        table_header_text = " ".join(
            [
                entry["table_name"],
                f"{entry['schema_name']}.{entry['table_name']}" if entry["schema_name"] else "",
                entry["connection_name"],
                entry["comment"],
            ]
        ).casefold()
        full_body = " ".join(
            [
                table_header_text,
                *(f"{c['name']} {c.get('comment') or ''}".casefold() for c in columns),
            ]
        )
        token_hits = sum(1 for tok in tokens if tok in full_body)
        if tokens and token_hits == 0:
            continue
        header_hits = sum(1 for tok in tokens if tok in table_header_text)
        matched_columns = (
            [
                {"name": c["name"], "comment": c.get("comment") or ""}
                for c in columns
                if any(
                    tok in f"{c['name']} {c.get('comment') or ''}".casefold()
                    for tok in tokens
                )
            ]
            if tokens
            else []
        )
        item: dict[str, Any] = {
            "connection_id": entry["connection_id"],
            "connection_name": entry["connection_name"],
            "dialect": entry["dialect"],
            "schema_name": entry["schema_name"],
            "table_name": entry["table_name"],
            "kind": entry["kind"],
            "comment": entry["comment"],
            "column_count": len(columns),
            "primary_key": entry["primary_key"],
        }
        if matched_columns:
            item["matched_columns"] = matched_columns
        ranked.append((-token_hits, -header_hits, ordinal, item))

    ranked.sort(key=lambda pair: (pair[0], pair[1], pair[2]))
    items = [item for _, _, _, item in ranked]

    if section == missing_section:
        return _paginate_items(
            missing_names,
            offset=offset,
            limit=args.limit,
            settings=settings,
            cursor_context=cursor_context,
            section=missing_section,
            build_envelope=lambda page, next_cursor: {
                "session_id": ctx.session.id,
                "workspace_id": ctx.workspace_id,
                "total": len(items),
                "items": [],
                "missing_names": page,
                "missing_names_total": len(missing_names),
                "next_cursor": next_cursor,
            },
        )

    has_missing = args.names is not None and bool(missing_names)
    reserved_missing_cursor = (
        encode_cursor(settings, cursor_context, 0, missing_section) if has_missing else None
    )

    def envelope(page: list[Any], next_cursor: str | None) -> dict[str, Any]:
        result: dict[str, Any] = {
            "session_id": ctx.session.id,
            "workspace_id": ctx.workspace_id,
            "total": len(items),
            "items": page,
            "next_cursor": next_cursor if next_cursor is not None else reserved_missing_cursor,
        }
        if has_missing:
            result["missing_names"] = []
            result["missing_names_total"] = len(missing_names)
        return result

    page_result = _paginate_items(
        items,
        offset=offset,
        limit=args.limit,
        settings=settings,
        cursor_context=cursor_context,
        build_envelope=envelope,
    )
    items_complete = offset + len(page_result["items"]) >= len(items)
    if not has_missing or not items_complete:
        return page_result
    return _pack_tail_list(
        page_result,
        missing_names,
        key="missing_names",
        total_key="missing_names_total",
        cursor_key="next_cursor",
        settings=settings,
        cursor_context=cursor_context,
        section=missing_section,
        min_items=1 if not page_result["items"] else 0,
        max_items=args.limit,
    )


def _match_table_selector(
    selector: str | TableSelector, tables: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    if isinstance(selector, TableSelector):
        target_name = selector.table_name.casefold()
        return [
            t
            for t in tables
            if t["table_name"].casefold() == target_name
            and (selector.schema_name is None or t["schema_name"].casefold() == selector.schema_name.casefold())
            and (selector.connection_id is None or t["connection_id"] == selector.connection_id)
        ]
    raw = selector.strip()
    if not raw:
        return []
    folded = raw.casefold()
    exact = [t for t in tables if folded in _table_name_keys(t)]
    if exact:
        return exact
    if "." in raw:
        schema_part, _, table_part = raw.rpartition(".")
        return [
            t
            for t in tables
            if t["schema_name"].casefold() == schema_part.casefold()
            and t["table_name"].casefold() == table_part.casefold()
        ]
    return []


def _describe_tables(
    db: Session,
    ctx: ModelingSessionContext,
    args: DescribeTablesInput,
    settings,
) -> dict[str, Any]:
    cursor_context = [
        ctx.session.id,
        ctx.workspace_id,
        "describe_tables",
        _args_digest(args),
        ctx.auth_fingerprint,
    ]
    missing_section = {"kind": "missing"}
    offset, section = _decode_cursor(settings, args.cursor, cursor_context)
    if section is not None and section != missing_section:
        raise _field_error(
            "游标分段无效",
            code="INVALID_CURSOR",
            path="/cursor",
            status_code=422,
        )

    all_tables = _workspace_synced_tables(db, ctx.workspace_id)
    col_tokens = list(dict.fromkeys(args.column_query.casefold().split()))

    selected: list[dict[str, Any]] = []
    seen_keys: set[tuple[str, str, str]] = set()
    missing: list[Any] = []
    for selector in args.tables:
        matches = _match_table_selector(selector, all_tables)
        if not matches:
            missing.append(
                selector.model_dump(mode="json") if isinstance(selector, TableSelector) else selector
            )
            continue
        for entry in matches:
            key = (entry["connection_id"], entry["schema_name"], entry["table_name"])
            if key in seen_keys:
                continue
            seen_keys.add(key)
            pk_set = set(entry["primary_key"])
            columns = []
            for col in entry["columns"]:
                if col_tokens:
                    haystack = f"{col['name']} {col.get('comment') or ''}".casefold()
                    if not all(tok in haystack for tok in col_tokens):
                        continue
                physical_type = col.get("type") or ""
                columns.append(
                    {
                        "name": col["name"],
                        "physical_type": physical_type,
                        "value_kind": _inferred_value_kind(physical_type),
                        "primary_key": col["name"] in pk_set,
                        "nullable": col.get("nullable"),
                        "comment": col.get("comment") or "",
                    }
                )
            selected.append(
                {
                    "connection_id": entry["connection_id"],
                    "connection_name": entry["connection_name"],
                    "dialect": entry["dialect"],
                    "schema_name": entry["schema_name"],
                    "table_name": entry["table_name"],
                    "kind": entry["kind"],
                    "comment": entry["comment"],
                    "primary_key": entry["primary_key"],
                    "foreign_keys": entry["foreign_keys"],
                    "observed_at": entry["observed_at"],
                    "total_columns": len(entry["columns"]),
                    "columns": columns,
                }
            )

    if section == missing_section:
        return _paginate_items(
            missing,
            offset=offset,
            limit=args.limit,
            settings=settings,
            cursor_context=cursor_context,
            section=missing_section,
            build_envelope=lambda page, next_cursor: {
                "session_id": ctx.session.id,
                "workspace_id": ctx.workspace_id,
                "total": len(selected),
                "tables": [],
                "missing": page,
                "missing_total": len(missing),
                "next_cursor": next_cursor,
            },
        )

    reserved_missing_cursor = (
        encode_cursor(settings, cursor_context, 0, missing_section) if missing else None
    )

    def build_desc_envelope(page: list[Any], next_cursor: str | None) -> dict[str, Any]:
        result: dict[str, Any] = {
            "session_id": ctx.session.id,
            "workspace_id": ctx.workspace_id,
            "total": len(selected),
            "tables": page,
            "missing": [],
            "next_cursor": next_cursor if next_cursor is not None else reserved_missing_cursor,
        }
        if missing:
            result["missing_total"] = len(missing)
        return result

    page_result = _paginate_items(
        selected,
        offset=offset,
        limit=args.limit,
        settings=settings,
        cursor_context=cursor_context,
        build_envelope=build_desc_envelope,
    )
    tables_complete = offset + len(page_result["tables"]) >= len(selected)
    if not missing or not tables_complete:
        return page_result
    return _pack_tail_list(
        page_result,
        missing,
        key="missing",
        total_key="missing_total",
        cursor_key="next_cursor",
        settings=settings,
        cursor_context=cursor_context,
        section=missing_section,
        min_items=1 if not page_result["tables"] else 0,
        max_items=args.limit,
    )


# --- read_material ----------------------------------------------------------


_WS_RE = re.compile(r"\s*")
_COLON_RE = re.compile(r"\s*:\s*")
_COMMA_RE = re.compile(r"\s*,?\s*")
_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*$")
_YAML_TOP_KEY_RE = re.compile(r"^([A-Za-z0-9_.\-\u4e00-\u9fff]+)\s*:")


class _JsonSource:
    """JSON parser that records 1-based source line spans using shared line boundaries."""

    def __init__(self, text: str):
        self.text = text
        self.value = json.loads(text)
        self.nodes: dict[str, tuple[Any, int, int]] = {}
        self.line_starts = line_start_offsets(text)
        self._decoder = json.JSONDecoder()
        self._scan(0, "")

    def _scan(self, offset: int, pointer: str) -> int:
        offset = _WS_RE.match(self.text, offset).end()
        start = offset
        value, end = self._decoder.raw_decode(self.text, offset)
        self.nodes[pointer] = (value, start, end)
        if isinstance(value, (dict, list)):
            offset += 1
            index = 0
            while True:
                offset = _WS_RE.match(self.text, offset).end()
                if self.text[offset] in "}]":
                    break
                if isinstance(value, dict):
                    key, offset = self._decoder.raw_decode(self.text, offset)
                    offset = _COLON_RE.match(self.text, offset).end()
                else:
                    key = index
                escaped = str(key).replace("~", "~0").replace("/", "~1")
                offset = self._scan(offset, f"{pointer}/{escaped}")
                offset = _COMMA_RE.match(self.text, offset).end()
                index += 1
        return end

    def line_range(self, pointer: str) -> tuple[int, int]:
        _, start, end = self.nodes[pointer]
        line_start = bisect.bisect_right(self.line_starts, start)
        line_end = bisect.bisect_right(self.line_starts, max(start, end - 1))
        return line_start, line_end

    def select(self, pointer: str) -> list[str]:
        if pointer in self.nodes:
            return [pointer]
        parent, _, tail = pointer.rpartition("/")
        match = re.fullmatch(r"(\d+)-(\d+)", tail)
        node = self.nodes.get(parent, (None,))[0]
        if (
            match
            and isinstance(node, list)
            and 0 <= int(match[1]) <= int(match[2]) < len(node)
        ):
            return [f"{parent}/{i}" for i in range(int(match[1]), int(match[2]) + 1)]
        raise _field_error(
            f"JSON Pointer {pointer} 不存在",
            code="POINTER_NOT_FOUND",
            path="/json_pointer",
            status_code=422,
        )


def _json_kind(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, dict):
        return "object"
    if isinstance(value, list):
        return "array"
    return "number" if isinstance(value, (int, float)) else "string"


def _json_summary(value: Any) -> str:
    if isinstance(value, dict):
        keys = list(value)[:12]
        suffix = f" 等 {len(value)} 个键" if len(value) > 12 else ""
        return "对象；键：" + "、".join(keys) + suffix
    if isinstance(value, list):
        return f"数组 {len(value)} 项"
    text = str(value)
    return f"{_json_kind(value)}：{text[:80]}"


def _json_outline(source: _JsonSource) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []

    def visit(pointer: str, depth: int) -> None:
        value = source.nodes[pointer][0]
        line_start, line_end = source.line_range(pointer)
        entries.append(
            {
                "pointer": pointer,
                "line_start": line_start,
                "line_end": line_end,
                "kind": _json_kind(value),
                "summary": _json_summary(value),
            }
        )
        if depth >= 3:
            return
        if isinstance(value, dict):
            for key in value:
                escaped = str(key).replace("~", "~0").replace("/", "~1")
                visit(f"{pointer}/{escaped}", depth + 1)
        elif isinstance(value, list) and value and isinstance(value[0], (dict, list)):
            for i, item in enumerate(value):
                child_ptr = f"{pointer}/{i}"
                ls, le = source.line_range(child_ptr)
                label = ""
                if isinstance(item, dict):
                    for k in ("name", "display_name", "title", "id", "key"):
                        if isinstance(item.get(k), (str, int)) and str(item[k]).strip():
                            label = f"{k}={item[k]}"
                            break
                entries.append(
                    {
                        "pointer": child_ptr,
                        "line_start": ls,
                        "line_end": le,
                        "kind": _json_kind(item),
                        "summary": label or _json_summary(item),
                    }
                )

    visit("", 0)
    return entries


def _text_outline(name: str, text: str) -> list[dict[str, Any]]:
    lines = split_material_lines(text)
    if name.lower().endswith(".csv"):
        reader = csv.reader(io.StringIO(text, newline=""))
        header = next(reader, [])
        row_count = sum(1 for _ in reader)
        return [
            {
                "kind": "csv_header",
                "line_start": 1,
                "line_end": 1,
                "columns": header,
                "row_count": row_count,
            }
        ]
    headings = []
    for lineno, line in enumerate(lines, 1):
        m = _HEADING_RE.match(line)
        if m:
            headings.append(
                {
                    "kind": "heading",
                    "level": len(m.group(1)),
                    "line_start": lineno,
                    "line_end": lineno,
                    "heading": m.group(2),
                }
            )
    if headings:
        return headings
    yaml_keys = []
    for lineno, line in enumerate(lines, 1):
        m = _YAML_TOP_KEY_RE.match(line)
        if m:
            yaml_keys.append(
                {
                    "kind": "key",
                    "line_start": lineno,
                    "line_end": lineno,
                    "key": m.group(1),
                }
            )
    if yaml_keys:
        return yaml_keys
    return [
        {
            "kind": "line_preview",
            "line_start": i,
            "line_end": i,
            "text": lines[i - 1][:200],
        }
        for i in range(1, min(len(lines), 20) + 1)
    ]


def _read_material(
    db: Session,
    ctx: ModelingSessionContext,
    args: ReadMaterialInput,
    settings,
) -> dict[str, Any]:
    cursor_context = [
        ctx.session.id,
        ctx.workspace_id,
        "read_material",
        _args_digest(args),
        ctx.auth_fingerprint,
    ]
    offset, _ = _decode_cursor(settings, args.cursor, cursor_context)

    if args.material_id is None:
        query = select(MaterialRecord).where(
            MaterialRecord.workspace_id == ctx.workspace_id
        )
        if not args.include_archived:
            query = query.where(MaterialRecord.archived_at.is_(None))
        rows = list(
            db.scalars(
                query.order_by(MaterialRecord.created_at.desc(), MaterialRecord.id.desc())
            ).all()
        )
        tokens = list(dict.fromkeys(args.query.casefold().split()))
        matched = [
            {
                "id": m.id,
                "name": m.name,
                "origin": m.origin,
                "sha256": m.sha256,
                "byte_size": m.byte_size,
                "created_at": m.created_at,
                "archived_at": m.archived_at,
            }
            for m in rows
            if not tokens or all(tok in m.name.casefold() for tok in tokens)
        ]
        return _paginate_items(
            matched,
            offset=offset,
            limit=args.limit,
            settings=settings,
            cursor_context=cursor_context,
            build_envelope=lambda page, next_cursor: {
                "session_id": ctx.session.id,
                "workspace_id": ctx.workspace_id,
                "mode": "list",
                "total": len(matched),
                "materials": page,
                "next_cursor": next_cursor,
            },
        )

    record = db.get(MaterialRecord, args.material_id)
    if record is None or record.workspace_id != ctx.workspace_id:
        raise _field_error(
            "材料已删除或不存在",
            code="MATERIAL_NOT_FOUND",
            path="/material_id",
            status_code=404,
        )
    if (
        args.json_pointer is None
        and not args.outline
        and args.start_line is not None
        and args.end_line is not None
        and args.end_line < args.start_line
    ):
        raise _field_error(
            "结束行号不能小于起始行号",
            code="INVALID_LINE_RANGE",
            path="/end_line",
            status_code=422,
        )
    try:
        path = material_source_path(db, settings, record)
    except MaterialSourceMissing as exc:
        raise _field_error(
            "材料源文件缺失",
            code="MATERIAL_SOURCE_MISSING",
            path="/material_id",
            status_code=404,
        ) from exc

    file_size = path.stat().st_size
    material_meta: dict[str, Any] = {
        "id": record.id,
        "name": record.name,
        "origin": record.origin,
        "sha256": record.sha256,
        "byte_size": record.byte_size,
    }

    if args.json_pointer is not None or args.outline:
        if file_size > MAX_STRUCTURED_MATERIAL_BYTES:
            limit_mb = MAX_STRUCTURED_MATERIAL_BYTES // (1024 * 1024)
            raise _field_error(
                f"材料体积（{file_size} 字节）超过结构化读取上限（{limit_mb} MB），"
                "请去掉 outline / json_pointer 改用 start_line / end_line 按行读取",
                code="MATERIAL_TOO_LARGE_FOR_STRUCTURED_READ",
                path="/json_pointer" if args.json_pointer is not None else "/outline",
                status_code=422,
                max_bytes=MAX_STRUCTURED_MATERIAL_BYTES,
                byte_size=file_size,
            )
        text = path.read_text(encoding="utf-8-sig")
        material_meta["total_lines"] = len(split_material_lines(text))

        if args.json_pointer is not None:
            try:
                source = _JsonSource(text)
            except json.JSONDecodeError as exc:
                raise _field_error(
                    f"材料不是合法 JSON（第 {exc.lineno} 行第 {exc.colno} 列）",
                    code="INVALID_JSON",
                    path="/json_pointer",
                    status_code=422,
                ) from exc
            pointers = source.select(args.json_pointer)
            nodes: list[dict[str, Any]] = []
            if len(pointers) == 1:
                root_ptr = pointers[0]
                root_val = source.nodes[root_ptr][0]
                if isinstance(root_val, list):
                    for i in range(len(root_val)):
                        child_ptr = f"{root_ptr}/{i}"
                        ls, le = source.line_range(child_ptr)
                        nodes.append(
                            {
                                "pointer": child_ptr,
                                "line_start": ls,
                                "line_end": le,
                                "value": source.nodes[child_ptr][0],
                            }
                        )
                elif isinstance(root_val, dict):
                    ls, le = source.line_range(root_ptr)
                    single_node = {
                        "pointer": root_ptr,
                        "line_start": ls,
                        "line_end": le,
                        "value": root_val,
                    }
                    if _json_bytes(single_node) <= MODELING_PAGE_BYTES - 512:
                        nodes.append(single_node)
                    else:
                        for key in root_val:
                            escaped = str(key).replace("~", "~0").replace("/", "~1")
                            child_ptr = f"{root_ptr}/{escaped}"
                            cls, cle = source.line_range(child_ptr)
                            nodes.append(
                                {
                                    "key": key,
                                    "pointer": child_ptr,
                                    "line_start": cls,
                                    "line_end": cle,
                                    "value": source.nodes[child_ptr][0],
                                }
                            )
                else:
                    ls, le = source.line_range(root_ptr)
                    nodes.append(
                        {
                            "pointer": root_ptr,
                            "line_start": ls,
                            "line_end": le,
                            "value": root_val,
                        }
                    )
            else:
                for ptr in pointers:
                    ls, le = source.line_range(ptr)
                    nodes.append(
                        {
                            "pointer": ptr,
                            "line_start": ls,
                            "line_end": le,
                            "value": source.nodes[ptr][0],
                        }
                    )
            return _paginate_items(
                nodes,
                offset=offset,
                limit=args.limit,
                settings=settings,
                cursor_context=cursor_context,
                build_envelope=lambda page, next_cursor: {
                    "session_id": ctx.session.id,
                    "workspace_id": ctx.workspace_id,
                    "mode": "json_pointer",
                    "material": material_meta,
                    "pointer": args.json_pointer,
                    "total": len(nodes),
                    "items": page,
                    "next_cursor": next_cursor,
                },
            )

        outline_kind = "text"
        try:
            source = _JsonSource(text)
        except json.JSONDecodeError:
            entries = _text_outline(record.name, text)
        else:
            outline_kind = "json"
            entries = _json_outline(source)
        return _paginate_items(
            entries,
            offset=offset,
            limit=args.limit,
            settings=settings,
            cursor_context=cursor_context,
            build_envelope=lambda page, next_cursor: {
                "session_id": ctx.session.id,
                "workspace_id": ctx.workspace_id,
                "mode": "outline",
                "outline_kind": outline_kind,
                "material": material_meta,
                "total": len(entries),
                "items": page,
                "next_cursor": next_cursor,
            },
        )

    # Default mode: stream lines using shared line boundaries so large files never load in full.
    req_start = args.start_line or 1
    req_end = args.end_line
    window_start = req_start + offset

    def build_lines_envelope(
        chunk: list[str], start_no: int, end_no: int, next_cursor: str | None
    ) -> dict[str, Any]:
        return {
            "session_id": ctx.session.id,
            "workspace_id": ctx.workspace_id,
            "mode": "lines",
            "material": material_meta,
            "line_start": start_no,
            "line_end": end_no,
            "content": "\n".join(chunk),
            "next_cursor": next_cursor,
        }

    stream = iter_material_lines(
        path,
        start_line=window_start,
        max_line_bytes=MAX_MATERIAL_LINE_BYTES,
    )
    rendered: list[str] = []
    last_lineno = window_start - 1
    has_more = False
    oversized_single = False

    try:
        for lineno, line_text in stream:
            if req_end is not None and lineno > req_end:
                break
            if oversized_single:
                # Confirmed at least one more line exists after an oversized single line.
                has_more = True
                break
            rendered.append(f"{lineno}→{line_text}")
            next_offset = (lineno + 1) - req_start
            probe_cursor = (
                encode_cursor(settings, cursor_context, next_offset)
                if (req_end is None or lineno < req_end)
                else None
            )
            candidate = build_lines_envelope(rendered, window_start, lineno, probe_cursor)
            if _json_bytes(candidate) > MODELING_PAGE_BYTES:
                if len(rendered) == 1:
                    # Single line between 12 KiB and 64 KiB is returned in full; peek the next
                    # line with a 0-byte cap so a huge following line stops on its first chunk.
                    last_lineno = lineno
                    oversized_single = True
                    if req_end is not None and lineno >= req_end:
                        break
                    stream.max_line_bytes = 0
                    continue
                rendered.pop()
                has_more = True
                break
            last_lineno = lineno
            if req_end is not None and lineno >= req_end:
                break
            # Already have >= 1 line on this page: any subsequent line larger than the page
            # budget cannot fit alongside it, so stop scanning it early.
            stream.max_line_bytes = MODELING_PAGE_BYTES
    except MaterialLineTooLong as exc:
        if rendered:
            has_more = True
        else:
            limit_kb = MAX_MATERIAL_LINE_BYTES // 1024
            raise _field_error(
                f"第 {exc.lineno} 行超过单行读取上限（{limit_kb} KB），"
                "如为 5 MB 以内的 JSON/结构化材料请改用 outline 或 json_pointer 读取，"
                f"或传入 start_line={exc.lineno + 1} 跳过该行",
                code="LINE_TOO_LONG",
                path="/start_line",
                status_code=422,
                line=exc.lineno,
                max_line_bytes=MAX_MATERIAL_LINE_BYTES,
            ) from exc

    seen_lines = stream.seen_lines
    if stream.reached_eof:
        material_meta["total_lines"] = seen_lines

    if not rendered:
        if seen_lines == 0:
            material_meta["total_lines"] = 0
            return build_lines_envelope([], 0, 0, None)
        if offset == 0 and req_start > seen_lines:
            raise _field_error(
                f"起始行号超出材料范围（材料共 {seen_lines} 行）",
                code="INVALID_LINE_RANGE",
                path="/start_line",
                status_code=422,
            )
        end_marker = min(req_end, seen_lines) if req_end is not None else seen_lines
        return build_lines_envelope([], end_marker, end_marker, None)

    next_offset = (last_lineno + 1) - req_start
    next_cursor = (
        encode_cursor(settings, cursor_context, next_offset) if has_more else None
    )
    return build_lines_envelope(rendered, window_start, last_lineno, next_cursor)


# --- search_elements & get_element -----------------------------------------


def _search_elements(
    db: Session,
    ctx: ModelingSessionContext,
    args: SearchElementsInput,
    settings,
) -> dict[str, Any]:
    draft, instance_items, change_seq = _session_content(db, ctx)
    cursor_context = [
        ctx.session.id,
        ctx.workspace_id,
        ctx.session.draft_sha256,
        change_seq,
        "search_elements",
        _args_digest(args),
        ctx.auth_fingerprint,
    ]
    offset, _ = _decode_cursor(settings, args.cursor, cursor_context)
    items, retrieval, unmatched = search_elements_in_content(
        args.query,
        draft,
        instance_items=instance_items,
        mappings=ctx.mappings_readable,
        include_mapping_elements=ctx.mappings_readable,
        include_instances=ctx.instances_readable,
        kinds=args.kinds,
        expand=args.expand,
    )
    return _paginate_items(
        items,
        offset=offset,
        limit=args.limit,
        settings=settings,
        cursor_context=cursor_context,
        build_envelope=lambda page, next_cursor: {
            "session_id": ctx.session.id,
            "workspace_id": ctx.workspace_id,
            "total": len(items),
            "items": page,
            "next_cursor": next_cursor,
            "retrieval": retrieval,
            "unmatched_terms": unmatched,
        },
    )


def _get_element(
    db: Session,
    ctx: ModelingSessionContext,
    args: GetElementInput,
    settings,
) -> dict[str, Any]:
    draft, instance_items, change_seq = _session_content(db, ctx)
    ref_section = {"kind": "referenced_by"}
    cursor_context = [
        ctx.session.id,
        ctx.workspace_id,
        ctx.session.draft_sha256,
        change_seq,
        "get_element",
        str(args.id),
        ctx.auth_fingerprint,
    ]
    offset, section = _decode_cursor(settings, args.cursor, cursor_context)
    if section is not None and section != ref_section:
        raise _field_error(
            "游标分段无效",
            code="INVALID_CURSOR",
            path="/cursor",
            status_code=422,
        )
    found = read_element_in_content(
        draft,
        instance_items,
        args.id,
        include_evidence=args.include_evidence,
        include_mappings=ctx.mappings_readable,
        include_instances=ctx.instances_readable,
    )
    if found is None:
        raise _field_error(
            "元素不存在",
            code="ELEMENT_NOT_FOUND",
            path="/id",
            status_code=404,
        )
    all_refs = found["referenced_by"]
    if section == ref_section:
        return _paginate_items(
            all_refs,
            offset=offset,
            limit=max(len(all_refs), 1),
            settings=settings,
            cursor_context=cursor_context,
            section=ref_section,
            build_envelope=lambda page, next_cursor: {
                "session_id": ctx.session.id,
                "workspace_id": ctx.workspace_id,
                "id": found["id"],
                "kind": found["kind"],
                "referenced_by": page,
                "referenced_by_total": len(all_refs),
                "next_cursor": next_cursor,
            },
        )
    base = {
        "session_id": ctx.session.id,
        "workspace_id": ctx.workspace_id,
        **{k: v for k, v in found.items() if k != "referenced_by"},
    }
    return _pack_tail_list(
        base,
        all_refs,
        key="referenced_by",
        total_key="referenced_by_total",
        cursor_key="next_cursor",
        settings=settings,
        cursor_context=cursor_context,
        section=ref_section,
        min_items=0,
    )


def invoke(
    db: Session,
    name: str,
    arguments: dict[str, Any],
    settings,
    *,
    build_principal: Callable[[UserRecord, str], Principal],
) -> dict[str, Any]:
    """Validate tool arguments, verify session access, and execute a modeling read tool."""
    args = INPUTS[name].model_validate(arguments)
    ctx = resolve_modeling_session(db, args.session_id, build_principal)
    if name == "list_changes":
        return _list_changes(db, ctx, args, settings)
    if name == "list_tables":
        return _list_tables(db, ctx, args, settings)
    if name == "describe_tables":
        return _describe_tables(db, ctx, args, settings)
    if name == "read_material":
        return _read_material(db, ctx, args, settings)
    if name == "search_elements":
        return _search_elements(db, ctx, args, settings)
    if name == "get_element":
        return _get_element(db, ctx, args, settings)
    raise ServiceError(f"未知建模工具：{name}", code="UNKNOWN_TOOL", status_code=400)
