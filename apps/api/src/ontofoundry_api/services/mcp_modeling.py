"""Session-scoped modeling MCP read tools (MM-05, MM-07, MM-09, MM-14)."""

from __future__ import annotations

import bisect
import csv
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
    MaterialSourceMissing,
    material_source_path,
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
        raise NotFoundError("建模会话不存在", code="SESSION_NOT_FOUND")
    workspace = db.get(WorkspaceRecord, record.workspace_id)
    if workspace is None:
        raise NotFoundError("工作空间不存在", code="WORKSPACE_NOT_FOUND")
    creator = db.get(UserRecord, record.created_by)
    if creator is None:
        raise ForbiddenError("会话创建人不存在", code="SESSION_CREATOR_NOT_FOUND")
    principal = build_principal(creator, record.workspace_id)
    require_edit(db, record.workspace_id, principal)
    require_open_session(record)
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
        args.model_dump(mode="json", exclude={"cursor"}),
        ctx.auth_fingerprint,
        last_publish.id if last_publish is not None else None,
        rows[0].id if rows else None,
    ]
    offset, _ = decode_cursor(settings, args.cursor, cursor_context)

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
        args.model_dump(mode="json", exclude={"cursor"}),
        ctx.auth_fingerprint,
    ]
    offset, _ = decode_cursor(settings, args.cursor, cursor_context)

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

    def envelope(page: list[Any], next_cursor: str | None) -> dict[str, Any]:
        result: dict[str, Any] = {
            "session_id": ctx.session.id,
            "workspace_id": ctx.workspace_id,
            "total": len(items),
            "items": page,
            "next_cursor": next_cursor,
        }
        if args.names is not None and missing_names:
            result["missing_names"] = missing_names
        return result

    return _paginate_items(
        items,
        offset=offset,
        limit=args.limit,
        settings=settings,
        cursor_context=cursor_context,
        build_envelope=envelope,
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
        args.model_dump(mode="json", exclude={"cursor"}),
        ctx.auth_fingerprint,
    ]
    offset, _ = decode_cursor(settings, args.cursor, cursor_context)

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

    return _paginate_items(
        selected,
        offset=offset,
        limit=args.limit,
        settings=settings,
        cursor_context=cursor_context,
        build_envelope=lambda page, next_cursor: {
            "session_id": ctx.session.id,
            "workspace_id": ctx.workspace_id,
            "total": len(selected),
            "tables": page,
            "missing": missing,
            "next_cursor": next_cursor,
        },
    )


# --- read_material ----------------------------------------------------------


_WS_RE = re.compile(r"\s*")
_COLON_RE = re.compile(r"\s*:\s*")
_COMMA_RE = re.compile(r"\s*,?\s*")
_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*$")
_YAML_TOP_KEY_RE = re.compile(r"^([A-Za-z0-9_.\-\u4e00-\u9fff]+)\s*:")


class _JsonSource:
    """JSON parser that records 1-based source line spans for every JSON Pointer."""

    def __init__(self, text: str):
        self.text = text
        self.value = json.loads(text)
        self.nodes: dict[str, tuple[Any, int, int]] = {}
        self.newlines = [i for i, ch in enumerate(text) if ch == "\n"]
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
        line_start = bisect.bisect_left(self.newlines, start) + 1
        line_end = bisect.bisect_left(self.newlines, max(start, end - 1)) + 1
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
        raise ServiceError(
            f"JSON Pointer {pointer} 不存在",
            code="POINTER_NOT_FOUND",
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
    lines = text.splitlines()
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
        args.model_dump(mode="json", exclude={"cursor"}),
        ctx.auth_fingerprint,
    ]
    offset, _ = decode_cursor(settings, args.cursor, cursor_context)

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
        raise NotFoundError("材料不存在", code="MATERIAL_NOT_FOUND")
    try:
        path = material_source_path(db, settings, record)
        text = path.read_text(encoding="utf-8-sig")
    except MaterialSourceMissing as exc:
        raise NotFoundError("材料源文件缺失", code="MATERIAL_SOURCE_MISSING") from exc

    lines = text.splitlines()
    material_meta = {
        "id": record.id,
        "name": record.name,
        "origin": record.origin,
        "sha256": record.sha256,
        "byte_size": record.byte_size,
        "total_lines": len(lines),
    }

    if args.json_pointer is not None:
        try:
            source = _JsonSource(text)
        except json.JSONDecodeError as exc:
            raise ServiceError(
                f"材料不是合法 JSON（第 {exc.lineno} 行第 {exc.colno} 列）",
                code="INVALID_JSON",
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

    if args.outline:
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

    # Default mode: read text lines with real 1-based line numbers for citations.
    total_lines = len(lines)
    if total_lines == 0:
        return {
            "session_id": ctx.session.id,
            "workspace_id": ctx.workspace_id,
            "mode": "lines",
            "material": material_meta,
            "line_start": 0,
            "line_end": 0,
            "content": "",
            "next_cursor": None,
        }
    req_start = args.start_line or 1
    req_end = min(args.end_line, total_lines) if args.end_line is not None else total_lines
    if req_start > total_lines or req_end < req_start:
        raise ServiceError(
            f"行号范围无效（材料共 {total_lines} 行）",
            code="INVALID_LINE_RANGE",
            status_code=422,
        )
    window_start = req_start + offset
    if window_start > req_end:
        return {
            "session_id": ctx.session.id,
            "workspace_id": ctx.workspace_id,
            "mode": "lines",
            "material": material_meta,
            "line_start": req_end,
            "line_end": req_end,
            "content": "",
            "next_cursor": None,
        }

    rendered: list[str] = []
    last_lineno = window_start - 1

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

    for lineno in range(window_start, req_end + 1):
        rendered.append(f"{lineno}→{lines[lineno - 1]}")
        next_offset = (lineno + 1) - req_start
        next_cursor = (
            encode_cursor(settings, cursor_context, next_offset)
            if lineno < req_end
            else None
        )
        candidate = build_lines_envelope(rendered, window_start, lineno, next_cursor)
        if _json_bytes(candidate) > MODELING_PAGE_BYTES:
            if len(rendered) == 1:
                # Single oversized line is returned in full without truncation.
                return candidate
            rendered.pop()
            break
        last_lineno = lineno

    next_offset = (last_lineno + 1) - req_start
    next_cursor = (
        encode_cursor(settings, cursor_context, next_offset)
        if last_lineno < req_end
        else None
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
        args.model_dump(mode="json", exclude={"cursor"}),
        ctx.auth_fingerprint,
    ]
    offset, _ = decode_cursor(settings, args.cursor, cursor_context)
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
) -> dict[str, Any]:
    draft, instance_items, _ = _session_content(db, ctx)
    found = read_element_in_content(
        draft,
        instance_items,
        args.id,
        include_evidence=args.include_evidence,
        include_mappings=ctx.mappings_readable,
        include_instances=ctx.instances_readable,
    )
    if found is None:
        raise NotFoundError("元素不存在", code="ELEMENT_NOT_FOUND")
    return {
        "session_id": ctx.session.id,
        "workspace_id": ctx.workspace_id,
        **found,
    }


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
        return _get_element(db, ctx, args)
    raise ServiceError(f"未知建模工具：{name}", code="UNKNOWN_TOOL", status_code=400)
