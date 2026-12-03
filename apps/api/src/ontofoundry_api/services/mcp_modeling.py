"""Session-scoped modeling MCP read & write tools (MM-01, MM-02, MM-05, MM-07, MM-08, MM-09, MM-14)."""

from __future__ import annotations

import bisect
import csv
import hashlib
import io
import json
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi.encoders import jsonable_encoder
from pydantic import Field, ValidationError, WrapValidator, model_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from ontofoundry_api.api.auth import Principal
from ontofoundry_api.db_models import (
    ConnectionRecord,
    MaterialRecord,
    MetadataSnapshotRecord,
    ModelingSessionRecord,
    UserRecord,
    WorkspaceRecord,
)
from ontofoundry_api.domain.core import IDENTIFIER_RE, CoreDraft, Strict, ValueKind
from ontofoundry_api.domain.graph import read_only_index
from ontofoundry_api.domain.validation import physical_value_kind
from ontofoundry_api.services import draft_writes
from ontofoundry_api.services.access import (
    authorization_fingerprint,
    can_read_instances,
    can_read_mappings,
    require_edit,
)
from ontofoundry_api.services.cursors import decode_cursor, encode_cursor
from ontofoundry_api.services.data_join_inference import (
    MAX_ERROR_CANDIDATES,
    rank_candidates,
)
from ontofoundry_api.services.draft_writes import DraftChangeOp, DraftChangeTarget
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
from ontofoundry_api.services.mcp_ontology import read_element_in_content
from ontofoundry_api.services.metadata_catalog import schema_allowed
from ontofoundry_api.services.metadata_sync import normalize_schema
from ontofoundry_api.services.modeling_review import review_items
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
    view: Literal["changes", "review"] = Field(
        default="changes", description="changes 查看未发布修改，review 查看本会话待核对项"
    )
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


class CreateDraftChange(DraftChangeTarget):
    operation: Literal["create"]
    target_id: str | None = Field(default=None, description="可选目标 UUID，省略时自动生成")
    fields: dict[str, Any] = Field(description="新增元素的定义字段")


class PatchDraftChange(DraftChangeTarget):
    operation: Literal["patch"]
    target_id: str = Field(min_length=1, description="要更新的元素 UUID")
    fields: dict[str, Any] = Field(description="只填写要更新的字段")


class DeleteDraftChange(DraftChangeTarget):
    operation: Literal["delete"]
    target_id: str = Field(min_length=1, description="要删除的元素 UUID")


def _validate_draft_change(value, handler):
    if not isinstance(value, dict):
        return handler(value)
    operation = value.get("operation", value.get("op"))
    models = {"create": CreateDraftChange, "patch": PatchDraftChange, "delete": DeleteDraftChange}
    # Validate one branch directly so errors omit the discriminator in their
    # paths. The op alias helps diagnose missing fields but remains forbidden.
    model = models.get(operation, DraftChangeOp) if isinstance(operation, str) else DraftChangeOp
    return model.model_validate(value)


McpDraftChange = Annotated[
    CreateDraftChange | PatchDraftChange | DeleteDraftChange,
    Field(discriminator="operation"),
    WrapValidator(_validate_draft_change),
]


class ApplyChangesInput(_SessionToolInput):
    ops: list[McpDraftChange] = Field(
        min_length=1,
        max_length=1000,
        description="有序的类型化草稿变更列表（create / patch / delete），整次调用原子提交；client_ref 仅在本次调用内有效",
    )


class ColumnPropertyOverride(Strict):
    name: str | None = Field(
        default=None,
        min_length=1,
        max_length=240,
        description="属性英文标识，省略时取物理列名",
    )
    display_name: str | None = Field(
        default=None,
        max_length=240,
        description="属性中文展示名，省略时取列注释首段或列名",
    )
    description: str | None = Field(default=None, max_length=8000, description="属性说明")
    value_kind: ValueKind | None = Field(default=None, description="覆盖推导的基础类型")
    value_type_id: UUID | None = Field(
        default=None, description="复用当前草稿中已有值类型的 UUID"
    )
    required: bool | None = None
    unique: bool | None = None
    synonyms: list[str] | None = Field(default=None, max_length=50)


class TableObjectSpec(Strict):
    table: str | TableSelector = Field(
        description="已同步表选择器：表名、schema.表名、连接名.schema.表名，或 {table_name, schema_name?, connection_id?}"
    )
    name: str = Field(
        min_length=1,
        max_length=240,
        description="对象类型英文标识（ASCII 字母/下划线开头，仅含字母数字下划线）",
    )
    display_name: str | None = Field(
        default=None,
        max_length=240,
        description="对象类型展示名，省略时取表注释首段",
    )
    description: str = Field(default="", max_length=8000, description="对象类型说明")
    synonyms: list[str] = Field(default_factory=list, max_length=50)
    tags: list[str] = Field(default_factory=list, max_length=50)
    key_columns: list[str] | None = Field(
        default=None,
        max_length=16,
        description="业务键列名列表；省略时默认取表 DDL 主键（剔除 snapshot_date_column）；无 DDL 主键时可显式给出业务键，或省略/传空数组留待补全（以完整性问题返回）",
    )
    title_property: str | None = Field(
        default=None,
        min_length=1,
        max_length=240,
        description="标题属性（填物理列名或 properties 中重命名后的属性英文标识）",
    )
    snapshot_date_column: str | None = Field(
        default=None,
        min_length=1,
        max_length=240,
        description="每日全量快照表的快照日期列；声明到数据集，不展开为业务属性",
    )
    exclude_columns: list[str] = Field(
        default_factory=list,
        description="不展开为属性的物理列名列表",
    )
    boolean_columns: list[str] = Field(
        default_factory=list,
        description="按 boolean 展开的布尔标记列名列表",
    )
    properties: dict[str, ColumnPropertyOverride] = Field(
        default_factory=dict,
        description="按物理列名覆盖单个属性的 name / display_name / description / value_kind / value_type_id / required / unique / synonyms",
    )
    evidence: list[dict[str, Any]] = Field(
        default_factory=list,
        max_length=50,
        description="可选证据列表（material 材料证据或 manual 人工担保证据；人工证据作者与时间由平台写入）",
    )


class TableColumnRef(Strict):
    object: str | None = Field(
        default=None,
        min_length=1,
        max_length=240,
        description="本次 objects 中声明的对象英文标识",
    )
    table: str | TableSelector | None = Field(
        default=None,
        description="本次 objects 对应的已同步表选择器",
    )
    column: str = Field(min_length=1, max_length=240, description="物理列名")

    @model_validator(mode="after")
    def _one_target(self) -> TableColumnRef:
        if (self.object is None) == (self.table is None):
            raise ValueError("列引用必须且只能指定 object 或 table 之一")
        return self


class TableValueTypeSpec(Strict):
    name: str = Field(
        min_length=1,
        max_length=240,
        description="值类型英文标识（与对象类型共用大小写不敏感命名空间）",
    )
    display_name: str | None = Field(
        default=None,
        max_length=240,
        description="值类型展示名，省略时取首列注释首段",
    )
    description: str = Field(default="", max_length=8000, description="值类型说明")
    columns: list[str | TableColumnRef] = Field(
        min_length=1,
        max_length=100,
        description="绑定该值域的列，支持裸列名（本批展开属性唯一命中时自动补限定）、'对象名.列名'、'表名.列名'、'schema.表名.列名' 或 {object/table, column}",
    )
    values: list[bool | int | float | str] | None = Field(
        default=None,
        min_length=1,
        max_length=200,
        description='允许取值标量数组（字符串/数字/布尔，如 ["active", "paused", "closed"]，不要传对象数组）；省略时从首列注释中的枚举自动提取（如 "状态：营业/装修/闭店"）',
    )
    evidence: list[dict[str, Any]] = Field(
        default_factory=list,
        max_length=50,
        description="可选证据列表（material 或 manual）",
    )


class AddObjectsFromTablesInput(_SessionToolInput):
    objects: list[TableObjectSpec] = Field(
        min_length=1,
        max_length=300,
        description="本次要从已同步表展开的对象清单（每项展开对象类型、属性、表数据集与单表映射）",
    )
    value_types: list[TableValueTypeSpec] = Field(
        default_factory=list,
        max_length=200,
        description="可选值域清单；每项展开值类型与取值约束规则并自动绑定对应属性",
    )


INPUTS = {
    "list_changes": ListChangesInput,
    "list_tables": ListTablesInput,
    "describe_tables": DescribeTablesInput,
    "read_material": ReadMaterialInput,
    "search_elements": SearchElementsInput,
    "get_element": GetElementInput,
    "apply_changes": ApplyChangesInput,
    "add_objects_from_tables": AddObjectsFromTablesInput,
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
    fix: str | None = None,
    candidates: list[Any] | None = None,
    **extra: Any,
) -> ServiceError:
    error_code = "cursor_invalid" if code == "INVALID_CURSOR" else code.lower()
    entry: dict[str, Any] = {
        "path": path,
        "code": error_code,
        "message": message,
        "fix": fix or _default_fix_for_code(error_code),
    }
    if candidates:
        entry["candidates"] = list(candidates[:MAX_ERROR_CANDIDATES])
    return ServiceError(
        message,
        code=code,
        status_code=status_code,
        details={
            **extra,
            "errors": [entry],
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
    cursor_context = [
        ctx.session.id,
        ctx.workspace_id,
        "list_changes",
        _args_digest(args),
        ctx.auth_fingerprint,
    ]
    if args.view == "review":
        return _list_review_items(db, ctx, args, settings, cursor_context)
    after_id: str | None = None
    if args.cursor is not None:
        _, section = _decode_cursor(settings, args.cursor, cursor_context)
        if not isinstance(section, dict) or not isinstance(section.get("after_id"), str):
            raise _field_error(
                "游标分段无效",
                code="INVALID_CURSOR",
                path="/cursor",
                status_code=422,
            )
        after_id = section["after_id"]

    try:
        page_data = draft_writes.list_unpublished_changes(
            db,
            ctx.workspace_id,
            ctx.session.id,
            target_id=str(args.element_id) if args.element_id is not None else None,
            actor_id=args.actor_id,
            actor_kind=args.actor_kind,
            limit=args.limit,
            cursor=after_id,
        )
    except ServiceError as exc:
        if exc.code == "INVALID_CURSOR":
            raise _field_error(
                str(exc),
                code="INVALID_CURSOR",
                path="/cursor",
                status_code=exc.status_code,
            ) from exc
        raise

    raw_items: list[dict[str, Any]] = page_data["items"]
    total: int = page_data["total"]
    service_has_more = page_data["next_cursor"] is not None

    page: list[dict[str, Any]] = []
    for idx, item in enumerate(raw_items):
        page.append(item)
        has_more = (idx + 1 < len(raw_items)) or service_has_more
        probe_cursor = (
            encode_cursor(settings, cursor_context, 0, {"after_id": item["target_id"]})
            if has_more
            else None
        )
        candidate = {
            "session_id": ctx.session.id,
            "workspace_id": ctx.workspace_id,
            "total": total,
            "items": page,
            "next_cursor": probe_cursor,
        }
        if _json_bytes(candidate) > MODELING_PAGE_BYTES:
            if len(page) == 1:
                # Single oversized item is returned in full without truncation (design §6).
                return candidate
            page.pop()
            break

    has_more = (len(page) < len(raw_items)) or service_has_more
    next_cursor = (
        encode_cursor(settings, cursor_context, 0, {"after_id": page[-1]["target_id"]})
        if has_more and page
        else None
    )
    return {
        "session_id": ctx.session.id,
        "workspace_id": ctx.workspace_id,
        "total": total,
        "items": page,
        "next_cursor": next_cursor,
    }


def _list_review_items(db, ctx, args, settings, cursor_context):
    if args.actor_id is not None or args.actor_kind is not None:
        raise _field_error(
            "修改人筛选仅用于 changes 视图",
            code="INVALID_ARGUMENTS",
            path="/actor_id" if args.actor_id is not None else "/actor_kind",
        )
    cursor_context = [*cursor_context, ctx.session.draft_sha256]
    offset, _ = _decode_cursor(settings, args.cursor, cursor_context)
    items = []
    if ctx.mappings_readable:
        draft = read_only_index(CoreDraft.model_validate(session_draft(ctx.session)))
        tables = _workspace_synced_tables(db, ctx.workspace_id)
        items = review_items(db, ctx.workspace_id, ctx.session.id, draft, tables)
    if args.element_id is not None:
        elem_id_str = str(args.element_id)
        items = [
            item
            for item in items
            if item["target_id"] == args.element_id
            or args.element_id in item["basis"].get("link_type_ids", ())
            or any(
                dataset["id"] == args.element_id
                for dataset in item["basis"].get("datasets", {}).values()
            )
            or any(
                str(cand.get("dataset_id")) == elem_id_str
                for cand in item.get("candidates", ())
                if isinstance(cand, dict)
            )
        ]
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
            "review_items": page,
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
                    "default_schema": normalize_schema(connection, None),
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


# --- write tools: apply_changes & add_objects_from_tables -------------------


_COMMENT_SEPARATORS_RE = re.compile(r"[：:，,（(；;]")
_COMMENT_VALUES_RE = re.compile(r"[：:]\s*([^，,；;。（(]+)")
_COMMENT_VALUE_SPLIT_RE = re.compile(r"[/／、]")
_NUMERIC_LITERAL_RE = re.compile(r"^-?\d+(?:\.\d+)?$")
_BOOL_TRUE_TOKENS = frozenset({"true", "1", "yes", "y", "t", "是", "真"})
_BOOL_FALSE_TOKENS = frozenset({"false", "0", "no", "n", "f", "否", "假"})
_SNAPSHOT_ALLOWED_KINDS = frozenset(
    {
        None,
        ValueKind.DATE,
        ValueKind.DATETIME,
        ValueKind.STRING,
        ValueKind.INTEGER,
    }
)


def _normalize_boolean_value(value: Any) -> bool | None:
    """Normalize explicit boolean values (bool, 1/0, true/false, yes/no, 是/否)."""
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        if value == 1:
            return True
        if value == 0:
            return False
        return None
    if isinstance(value, str):
        token = value.strip().casefold()
        if token in _BOOL_TRUE_TOKENS:
            return True
        if token in _BOOL_FALSE_TOKENS:
            return False
    return None


def _split_comment(comment: str | None, *, covered: bool = False) -> tuple[str, str]:
    """Split '会员，散客为空' -> ('会员', '散客为空').

    When ``covered`` is True (bound value type or boolean flag), the trailing
    enum/flag text is omitted so it is not duplicated in the property description.
    """
    normalized = " ".join((comment or "").split())
    match = _COMMENT_SEPARATORS_RE.search(normalized)
    if not match:
        return normalized, ""
    head = normalized[: match.start()].strip()
    rest = normalized[match.end() :].strip(" ）)")
    return head or normalized, "" if covered else rest


def _comment_values(comment: str | None) -> list[str] | None:
    """Extract listed enum values from a column comment (2..20 values, each <= 20 chars)."""
    match = _COMMENT_VALUES_RE.search(comment or "")
    if not match:
        return None
    values = [v.strip() for v in _COMMENT_VALUE_SPLIT_RE.split(match.group(1)) if v.strip()]
    if 2 <= len(values) <= 20 and all(len(v) <= 20 for v in values):
        return values
    return None


def _to_identifier(raw: str, *, fallback_prefix: str = "ds") -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_]", "_", raw).strip("_")
    if not cleaned:
        cleaned = fallback_prefix
    if cleaned[0].isdigit():
        cleaned = f"{fallback_prefix}_{cleaned}"
    return cleaned[:240]


def _unique_dataset_name(base: str, taken: set[str]) -> str:
    candidate = _to_identifier(base)
    if candidate.casefold() not in taken:
        taken.add(candidate.casefold())
        return candidate
    suffix = 2
    while True:
        tail = f"_{suffix}"
        numbered = f"{candidate[: 240 - len(tail)]}{tail}"
        if numbered.casefold() not in taken:
            taken.add(numbered.casefold())
            return numbered
        suffix += 1


def _contains_value(node: Any, needle: Any) -> bool:
    if node == needle:
        return True
    if isinstance(node, dict):
        return any(_contains_value(v, needle) for v in node.values())
    if isinstance(node, list):
        return any(_contains_value(v, needle) for v in node)
    return False


def _infer_op_error_path(
    exc: ServiceError,
    *,
    default_path: str,
    ops: Sequence[DraftChangeOp] | None = None,
) -> str:
    if not ops:
        return default_path
    msg = str(exc)
    if exc.code in {"TARGET_NOT_FOUND", "TARGET_ALREADY_EXISTS", "TARGET_KIND_MISMATCH"}:
        for idx, op in enumerate(ops):
            if op.target_id and op.target_id in msg:
                return f"/ops/{idx}/target_id"
    if exc.code == "CLIENT_REF_UNKNOWN":
        match = re.search(r"未知新增引用\s+(\S+)", msg)
        if match:
            ref = match.group(1)
            for idx, op in enumerate(ops):
                if op.fields and _contains_value(op.fields, {"client_ref": ref}):
                    return f"/ops/{idx}/fields"
    if exc.code == "REFERENCE_UNKNOWN":
        match = re.search(r"未知引用\s+(\S+)", msg)
        if match:
            ref_id = match.group(1)
            for idx, op in enumerate(ops):
                if op.fields and _contains_value(op.fields, ref_id):
                    return f"/ops/{idx}/fields"
    if exc.code in {"EVIDENCE_INVALID", "EVIDENCE_ID_DUPLICATE", "MANUAL_EVIDENCE_IMMUTABLE"}:
        for idx, op in enumerate(ops):
            if op.fields and "evidence" in op.fields:
                return f"/ops/{idx}/fields/evidence"
    return default_path


_BRACKET_INDEX_RE = re.compile(r"\[(\d+)\]")
_INTERNAL_ERROR_KEYS = frozenset({"op_index", "target_id", "target_ids", "scope", "_graph_error", "fix", "candidates"})
_INTERNAL_ENTRY_KEYS = frozenset({"op_index", "scope", "target_id", "target_ids"})


def _default_fix_for_code(code: str) -> str:
    return {
        "client_ref_duplicate": "同一批次内每个新增元素的 client_ref 必须唯一",
        "client_ref_unknown": "请引用同一批次中 operation='create' 操作声明的 client_ref",
        "reference_unknown": "请用 search_elements 核对当前草稿中存在的 UUID，或改用本批新建元素的 client_ref",
        "target_not_found": "请用 search_elements 确认目标元素 UUID 是否存在于当前草稿",
        "target_already_exists": "如需修改已有元素请改用 operation='patch'，或省略 target_id 新建",
        "target_duplicate": "请将针对同一 target_id 的修改合并为一条操作",
        "target_kind_mismatch": "请更正 target_kind 使之与目标元素的实际类型一致",
        "sql_not_read_only": "查询数据集只允许单条只读 SELECT/WITH 语句，禁止写操作",
        "source_not_registered": "请先在数据管理配置并同步允许范围内的业务表，不要引用系统库",
    }.get(code, "请根据报错路径与原因修正对应字段后重试")


def _normalize_write_error(
    exc: ServiceError,
    *,
    default_path: str,
    ops: Sequence[DraftChangeOp] | None = None,
    op_prefixes: Sequence[str] | None = None,
) -> ServiceError:
    """Ensure non-fatal business write errors carry JSON-Pointer paths, fix hints, and candidates."""
    if exc.status_code in (401, 403) or exc.status_code >= 500:
        return exc
    err_code = exc.code.lower()
    raw_errors = exc.details.get("errors")
    default_op = exc.details.get("op_index")
    if not isinstance(default_op, int) or isinstance(default_op, bool):
        default_op = None
    top_fix = exc.details.get("fix") if isinstance(exc.details.get("fix"), str) else None
    top_cands = (
        exc.details.get("candidates")
        if isinstance(exc.details.get("candidates"), list)
        else None
    )

    def _build_path(raw_path: str, op_index: int | None, scope: str) -> str:
        if raw_path.startswith("/"):
            return raw_path
        rel = "/".join(
            p for p in _BRACKET_INDEX_RE.sub(r"/\1", raw_path.strip()).replace(".", "/").split("/") if p
        )
        if op_index is not None:
            if op_prefixes is not None and 0 <= op_index < len(op_prefixes):
                base = op_prefixes[op_index]
                return f"{base}/{rel}" if rel else base
            if default_path == "/ops":
                if scope == "op":
                    return f"/ops/{op_index}/{rel}" if rel else f"/ops/{op_index}"
                if ops is not None and 0 <= op_index < len(ops) and ops[op_index].operation == "delete":
                    return f"/ops/{op_index}/target_id"
                return f"/ops/{op_index}/fields/{rel}" if rel else f"/ops/{op_index}/fields"
        if rel:
            return f"{default_path}/{rel}"
        return _infer_op_error_path(exc, default_path=default_path, ops=ops)

    normalized_errors: list[dict[str, Any]] = []
    if isinstance(raw_errors, list) and raw_errors:
        for entry in raw_errors:
            if not isinstance(entry, dict):
                continue
            entry_op = entry.get("op_index")
            op_idx = entry_op if isinstance(entry_op, int) and not isinstance(entry_op, bool) else default_op
            code = str(entry.get("code") or err_code)
            normalized: dict[str, Any] = {
                "path": _build_path(
                    str(entry.get("path") or ""), op_idx, str(entry.get("scope") or "fields")
                ),
                "code": code,
                "message": str(entry.get("message") or str(exc)),
                "fix": str(entry.get("fix") or top_fix or _default_fix_for_code(code)),
            }
            cands = entry.get("candidates") if isinstance(entry.get("candidates"), list) else top_cands
            if cands:
                normalized["candidates"] = list(cands[:MAX_ERROR_CANDIDATES])
            for extra_key, extra_val in entry.items():
                if extra_key not in {"path", "code", "message", "fix", "candidates"} and extra_key not in _INTERNAL_ENTRY_KEYS:
                    normalized[extra_key] = extra_val
            normalized_errors.append(normalized)
    if not normalized_errors:
        fallback: dict[str, Any] = {
            "path": _build_path("", default_op, "fields"),
            "code": err_code,
            "message": str(exc),
            "fix": top_fix or _default_fix_for_code(err_code),
        }
        if top_cands:
            fallback["candidates"] = list(top_cands[:MAX_ERROR_CANDIDATES])
        normalized_errors = [fallback]
    public_details = {k: v for k, v in exc.details.items() if k not in _INTERNAL_ERROR_KEYS}
    return ServiceError(
        str(exc),
        code=exc.code,
        status_code=exc.status_code,
        details={**public_details, "errors": normalized_errors},
    )


def _validate_apply_ops_shape(ops: Sequence[DraftChangeOp]) -> None:
    """Check constraints across operations and the patch's immutable ID."""
    seen_refs: set[str] = set()
    seen_targets: set[str] = set()
    for idx, op in enumerate(ops):
        if op.client_ref:
            if op.client_ref in seen_refs:
                raise _field_error(
                    f"client_ref {op.client_ref} 重复",
                    code="CLIENT_REF_DUPLICATE",
                    path=f"/ops/{idx}/client_ref",
                    status_code=422,
                    fix="同一批次内每个新增元素的 client_ref 必须唯一",
                )
            seen_refs.add(op.client_ref)
        target_id = op.target_id
        if op.operation == "create" and target_id is not None:
            try:
                target_id = str(UUID(target_id))
            except ValueError as exc:
                raise _field_error(
                    "新增目标 UUID 格式无效",
                    code="VALIDATION_FAILED",
                    path=f"/ops/{idx}/target_id",
                    fix="请传入合法 UUID 或省略 target_id 由平台自动生成",
                ) from exc
        if target_id is not None:
            if target_id in seen_targets:
                raise _field_error(
                    "同一次写入不能重复作用于同一目标",
                    code="TARGET_DUPLICATE",
                    path=f"/ops/{idx}/target_id",
                    fix="请将针对同一 target_id 的修改合并为一条操作",
                )
            seen_targets.add(target_id)
        if op.operation == "patch" and "id" in op.fields and str(op.fields["id"]) != target_id:
            raise _field_error(
                "不能修改元素 id",
                code="VALIDATION_FAILED",
                path=f"/ops/{idx}/fields/id",
                fix="请从 fields 中移除 id 字段",
            )


def _apply_arguments_error(exc: ValidationError) -> ServiceError:
    errors: list[dict[str, Any]] = []
    for entry in exc.errors():
        loc = entry["loc"]
        path = "".join("/" + str(part).replace("~", "~0").replace("/", "~1") for part in loc)
        key = loc[-1] if loc else ""
        code, message = entry["type"], entry["msg"]
        fix = f"请按字段 {key or path} 的要求修正参数"
        candidates: list[str] | None = None
        if code == "missing":
            message = f"缺少必填字段 {key}"
            if key == "fields":
                message += "，请在 fields 中填写元素定义或要更新的字段"
                fix = "请在 fields 中填写元素定义（create）或要更新的字段（patch）"
            elif key == "target_id":
                fix = "请填入目标元素的 UUID（可用 search_elements 查询）"
            elif key == "operation":
                fix = "请填写 operation（create / patch / delete）"
                candidates = ["create", "patch", "delete"]
            elif key == "target_kind":
                fix = "请填写目标元素类型 target_kind"
        elif code == "extra_forbidden":
            message = f"不支持字段 {key}"
            if len(loc) == 3 and loc[0] == "ops":
                replacement = {
                    "op": "operation",
                    "kind": "target_kind",
                    "id": "target_id",
                    "definition": "fields",
                    "changes": "fields",
                    "patch": "fields",
                }.get(key)
                if replacement:
                    message += f"，请使用 {replacement}"
                    fix = f"请将 {key} 改为 {replacement}"
                elif key == "fields":
                    message = "删除操作只需指定目标，不能提供 fields"
                    fix = "请从 delete 操作中移除 fields"
                else:
                    fix = f"请删除不支持的字段 {key}"
            elif key == "changes":
                message += "，请将操作列表放在 ops 中"
                fix = "请将顶层 changes 改名为 ops"
            else:
                fix = f"请删除不支持的字段 {key}"
        elif code == "literal_error":
            expected = (entry.get("ctx") or {}).get("expected")
            if isinstance(expected, str):
                cands = [tok.strip(" '\"") for tok in expected.replace(" or ", ", ").split(",") if tok.strip(" '\"")]
                if cands:
                    candidates = cands[:MAX_ERROR_CANDIDATES]
                    fix = f"请将 {key} 改为合法取值之一"
        err_item: dict[str, Any] = {"path": path, "code": code, "message": message, "fix": fix}
        if candidates:
            err_item["candidates"] = candidates[:MAX_ERROR_CANDIDATES]
        errors.append(err_item)
    return ServiceError(
        "请按字段提示修正草稿写入参数",
        code="OPERATION_SHAPE",
        status_code=422,
        details={"errors": errors},
    )


def _add_objects_arguments_error(exc: ValidationError) -> ServiceError:
    errors: list[dict[str, Any]] = []
    seen_paths: set[str] = set()
    for entry in exc.errors():
        loc = tuple(
            part
            for part in entry["loc"]
            if part not in ("str", "int", "float", "bool", "TableColumnRef", "TableSelector")
        )
        path = "".join("/" + str(part).replace("~", "~0").replace("/", "~1") for part in loc)
        if path in seen_paths:
            continue
        seen_paths.add(path)
        key = loc[-1] if loc else ""
        code, message = entry["type"], entry["msg"]
        fix = f"请按字段 {key or path} 的要求修正参数"
        if len(loc) >= 3 and loc[0] == "value_types" and loc[2] == "values":
            message = "value_types[].values 必须是标量数组（字符串/数字/布尔），不能传对象数组"
            fix = '请传入标量数组，例如 ["active", "paused", "closed"]；或省略 values 从列注释自动提取'
        elif code == "missing":
            message = f"缺少必填字段 {key}"
            fix = f"请补充必填字段 {key}"
        elif code == "extra_forbidden":
            message = f"不支持字段 {key}"
            fix = f"请删除不支持的字段 {key}"
        errors.append({"path": path, "code": code, "message": message, "fix": fix})
    return ServiceError(
        "请按字段提示修正批量展开参数",
        code="INVALID_ARGUMENTS",
        status_code=422,
        details={"errors": errors},
    )


def _apply_changes(
    db: Session,
    ctx: ModelingSessionContext,
    args: ApplyChangesInput,
    settings,
) -> dict[str, Any]:
    ops = [DraftChangeOp.model_construct(**op.model_dump()) for op in args.ops]
    _validate_apply_ops_shape(ops)
    try:
        res = draft_writes.apply_changes(
            db,
            ctx.session,
            ops,
            ctx.session.created_by,
            settings=settings,
            actor_kind="agent",
        )
    except ServiceError as exc:
        raise _normalize_write_error(exc, default_path="/ops", ops=ops) from exc
    return {
        "ok": True,
        "session_id": ctx.session.id,
        "workspace_id": ctx.workspace_id,
        "session_revision": res["session_revision"],
        "written": res["written"],
        "issues": res["issues"],
        "notices": res["notices"],
    }


def _resolve_vt_column_targets(
    col_ref: str | TableColumnRef,
    *,
    vt_idx: int,
    col_idx: int,
    obj_by_name_lower: dict[str, tuple[int, TableObjectSpec, dict[str, Any]]],
    unique_tables: list[dict[str, Any]],
    objs_by_table_key: dict[tuple[str, str, str], list[int]],
    expanded_cols_by_obj: dict[int, tuple[TableObjectSpec, dict[str, Any], set[str]]],
) -> tuple[list[tuple[int, str]], dict[str, Any]]:
    """Resolve one value-type column reference to [(obj_idx, col_name), ...] and column meta."""
    err_path = f"/value_types/{vt_idx}/columns/{col_idx}"

    def _find_col(table: dict[str, Any], col_name: str, *, obj_name: str | None = None) -> dict[str, Any]:
        col_meta = next((c for c in table["columns"] if c["name"] == col_name), None)
        if col_meta is None:
            col_names = [c["name"] for c in table["columns"]]
            cands = rank_candidates(col_name, col_names)
            if obj_name:
                cands = [f"{obj_name}.{c}" for c in cands]
            raise _field_error(
                f"表 {table['table_name']} 中不存在列 {col_name}",
                code="COLUMN_NOT_FOUND",
                path=err_path,
                status_code=422,
                fix=f"请改用表 {table['table_name']} 中的实际列名",
                candidates=cands,
            )
        return col_meta

    if isinstance(col_ref, TableColumnRef):
        if col_ref.object is not None:
            hit = obj_by_name_lower.get(col_ref.object.casefold())
            if hit is None:
                obj_names = [spec.name for _, spec, _ in obj_by_name_lower.values()]
                raise _field_error(
                    f"值类型引用的对象 {col_ref.object} 不在本次 objects 列表中",
                    code="OBJECT_NOT_FOUND",
                    path=err_path,
                    status_code=422,
                    fix="请改用本次 objects 中声明的对象英文标识",
                    candidates=rank_candidates(col_ref.object, obj_names),
                )
            obj_idx, spec, table = hit
            return [(obj_idx, col_ref.column)], _find_col(table, col_ref.column, obj_name=spec.name)
        matches = _match_table_selector(col_ref.table, unique_tables)
        if not matches:
            tbl_names = [t["table_name"] for t in unique_tables]
            raise _field_error(
                f"值类型引用的表 {col_ref.table} 不在本次展开的表中",
                code="TABLE_NOT_FOUND",
                path=err_path,
                status_code=422,
                fix="请改用本次 objects 对应的表名或对象名",
                candidates=rank_candidates(str(col_ref.table), tbl_names),
            )
        if len(matches) > 1:
            cands = [
                f"{expanded_cols_by_obj[oi][0].name}.{col_ref.column}"
                for t in matches
                for oi in objs_by_table_key[(t["connection_id"], t["schema_name"], t["table_name"])]
            ][:MAX_ERROR_CANDIDATES]
            raise _field_error(
                f"值类型引用的表 {col_ref.table} 命中多张表，请指定 object 或完整 schema_name/connection_id",
                code="VALUE_TYPE_COLUMN_AMBIGUOUS",
                path=err_path,
                status_code=422,
                fix="请改用 '对象名.列名' 或 {object, column}",
                candidates=cands,
            )
        table = matches[0]
        col_meta = _find_col(table, col_ref.column)
        tkey = (table["connection_id"], table["schema_name"], table["table_name"])
        return [(oi, col_ref.column) for oi in objs_by_table_key[tkey]], col_meta

    raw = col_ref.strip()
    if "." not in raw:
        # Bare column name: auto-qualify iff uniquely matched among this batch's expanded properties.
        if not raw:
            raise _field_error(
                "列引用不能为空字符串",
                code="INVALID_COLUMN_REF",
                path=err_path,
                status_code=422,
                fix="请填写本批展开的列名或 '对象名.列名'",
            )
        bare_hits: list[tuple[int, str, dict[str, Any], str]] = []
        for obj_idx, (spec, table, expanded_cols) in expanded_cols_by_obj.items():
            if raw in expanded_cols:
                col_meta = next(c for c in table["columns"] if c["name"] == raw)
                bare_hits.append((obj_idx, raw, col_meta, f"{spec.name}.{raw}"))
        if len(bare_hits) == 1:
            obj_idx, col_name, col_meta, _ = bare_hits[0]
            return [(obj_idx, col_name)], col_meta
        if len(bare_hits) > 1:
            qualified = [q for _, _, _, q in bare_hits[:MAX_ERROR_CANDIDATES]]
            raise _field_error(
                f"裸列名 {col_ref!r} 在本次展开中命中多个对象，存在歧义",
                code="VALUE_TYPE_COLUMN_AMBIGUOUS",
                path=err_path,
                status_code=422,
                fix="请改用带对象限定的列引用（可直接从 candidates 选用）",
                candidates=qualified,
            )
        all_qualified = [
            f"{spec.name}.{c}"
            for spec, _table, expanded_cols in expanded_cols_by_obj.values()
            for c in sorted(expanded_cols)
        ]
        raise _field_error(
            f"列引用 {col_ref!r} 未匹配本次 objects 展开的任何属性列",
            code="COLUMN_NOT_FOUND",
            path=err_path,
            status_code=422,
            fix="请改用本次展开的实际列名或 '对象名.列名'（排除列与快照日期列不展开为属性）",
            candidates=rank_candidates(raw, all_qualified),
        )

    prefix, _sep, col_name = raw.rpartition(".")
    if not prefix or not col_name:
        raise _field_error(
            f"列引用 {col_ref!r} 格式无效，应为 '对象名.列名'、'表名.列名' 或本批唯一裸列名",
            code="INVALID_COLUMN_REF",
            path=err_path,
            status_code=422,
            fix="请改为 '对象名.列名' 或本批唯一裸列名",
        )
    hit = obj_by_name_lower.get(prefix.casefold())
    if hit is not None:
        obj_idx, spec, table = hit
        return [(obj_idx, col_name)], _find_col(table, col_name, obj_name=spec.name)

    matches = _match_table_selector(prefix, unique_tables)
    if not matches:
        all_qualified = [
            f"{spec.name}.{c}"
            for spec, _table, expanded_cols in expanded_cols_by_obj.values()
            for c in sorted(expanded_cols)
        ]
        raise _field_error(
            f"列引用 {col_ref!r} 未匹配本次 objects 中的任何对象或表",
            code="COLUMN_NOT_FOUND",
            path=err_path,
            status_code=422,
            fix="请改用本次 objects 中的 '对象名.列名' 或 '表名.列名'",
            candidates=rank_candidates(raw, all_qualified),
        )
    if len(matches) > 1:
        cands = [
            f"{expanded_cols_by_obj[oi][0].name}.{col_name}"
            for t in matches
            for oi in objs_by_table_key[(t["connection_id"], t["schema_name"], t["table_name"])]
        ][:MAX_ERROR_CANDIDATES]
        raise _field_error(
            f"列引用 {col_ref!r} 命中多张表，请改用 '对象名.列名' 或带 schema 的表名",
            code="VALUE_TYPE_COLUMN_AMBIGUOUS",
            path=err_path,
            status_code=422,
            fix="请改用带对象名限定的引用（可直接从 candidates 选用）",
            candidates=cands,
        )
    table = matches[0]
    col_meta = _find_col(table, col_name)
    tkey = (table["connection_id"], table["schema_name"], table["table_name"])
    return [(oi, col_name) for oi in objs_by_table_key[tkey]], col_meta


def _add_objects_from_tables(
    db: Session,
    ctx: ModelingSessionContext,
    args: AddObjectsFromTablesInput,
    settings,
) -> dict[str, Any]:
    """Expand multiple synced tables into object types, properties, value types,
    table datasets, and single-table mappings in one atomic draft write."""
    all_tables = _workspace_synced_tables(db, ctx.workspace_id)
    current_draft = session_draft(ctx.session)
    existing_vts = {str(vt["id"]): vt for vt in current_draft.get("value_types", [])}
    taken_ds_names = {str(ds["name"]).casefold() for ds in current_draft.get("datasets", [])}
    existing_table_ds: dict[tuple[str, str, str, str | None], str] = {}
    for ds in current_draft.get("datasets", []):
        if ds.get("source_kind") == "table" and ds.get("connection_id") and ds.get("table_name"):
            ds_key = (
                str(ds["connection_id"]),
                str(ds.get("schema_name") or ""),
                str(ds["table_name"]),
                ds.get("snapshot_date_column"),
            )
            existing_table_ds.setdefault(ds_key, str(ds["id"]))

    # Shared case-insensitive namespace for object_type and value_type names.
    claimed_type_names: dict[str, str] = {}

    def claim_type_name(name: str, what: str, path: str) -> None:
        if not IDENTIFIER_RE.fullmatch(name):
            raise _field_error(
                f"{what} 的英文标识 {name!r} 只能包含 ASCII 字母、数字和下划线，且不能以数字开头",
                code="INVALID_IDENTIFIER",
                path=path,
                status_code=422,
            )
        lowered = name.casefold()
        if lowered in claimed_type_names:
            raise _field_error(
                f"英文标识 {name} 被 {claimed_type_names[lowered]} 和 {what} 同时使用",
                code="TYPE_NAME_DUPLICATE",
                path=path,
                status_code=422,
            )
        claimed_type_names[lowered] = what

    # 1. Resolve every object's table and validate per-object column specs.
    resolved_tables_by_obj: dict[int, dict[str, Any]] = {}
    unique_tables_map: dict[tuple[str, str, str], dict[str, Any]] = {}
    objs_by_table_key: dict[tuple[str, str, str], list[int]] = {}
    obj_by_name_lower: dict[str, tuple[int, TableObjectSpec, dict[str, Any]]] = {}
    expanded_cols_by_obj: dict[int, tuple[TableObjectSpec, dict[str, Any], set[str]]] = {}
    table_snapshots: dict[tuple[str, str, str], str | None] = {}

    for obj_idx, spec in enumerate(args.objects):
        claim_type_name(
            spec.name,
            f"对象 {spec.display_name or spec.name}",
            f"/objects/{obj_idx}/name",
        )
        matches = _match_table_selector(spec.table, all_tables)
        if not matches:
            table_cands = rank_candidates(
                str(spec.table.table_name if isinstance(spec.table, TableSelector) else spec.table),
                [
                    f"{t['schema_name']}.{t['table_name']}" if t["schema_name"] else t["table_name"]
                    for t in all_tables
                ],
            )
            raise _field_error(
                f"对象 {spec.name} 指定的表未同步或不存在",
                code="TABLE_NOT_FOUND",
                path=f"/objects/{obj_idx}/table",
                status_code=422,
                fix="请先用 list_tables 查看本空间已同步的表名，并传入准确的表选择器",
                candidates=table_cands or None,
            )
        if len(matches) > 1:
            cand_list = [
                f"{m['connection_name']}.{m['schema_name']}.{m['table_name']}"
                if m["schema_name"]
                else f"{m['connection_name']}.{m['table_name']}"
                for m in matches[:MAX_ERROR_CANDIDATES]
            ]
            raise _field_error(
                f"对象 {spec.name} 指定的表命中多张表（{'、'.join(cand_list[:5])}），请补充 schema_name 或 connection_id",
                code="TABLE_AMBIGUOUS",
                path=f"/objects/{obj_idx}/table",
                status_code=422,
                fix="请改用带 schema 或连接名限定的表选择器（可直接从 candidates 选用）",
                candidates=cand_list,
            )
        table = matches[0]
        tkey = (table["connection_id"], table["schema_name"], table["table_name"])
        if tkey in table_snapshots and table_snapshots[tkey] != spec.snapshot_date_column:
            raise _field_error(
                f"对象 {spec.name} 与同表 {table['table_name']} 的其他对象 snapshot_date_column 不一致",
                code="SNAPSHOT_COLUMN_CONFLICT",
                path=f"/objects/{obj_idx}/snapshot_date_column",
                status_code=422,
                fix="同一张物理表上的所有对象必须使用一致的 snapshot_date_column",
            )
        table_snapshots[tkey] = spec.snapshot_date_column
        resolved_tables_by_obj[obj_idx] = table
        unique_tables_map[tkey] = table
        objs_by_table_key.setdefault(tkey, []).append(obj_idx)
        obj_by_name_lower[spec.name.casefold()] = (obj_idx, spec, table)

        col_names = [c["name"] for c in table["columns"]]
        col_by_name = {c["name"]: c for c in table["columns"]}
        if spec.snapshot_date_column is not None:
            snap_col = col_by_name.get(spec.snapshot_date_column)
            if snap_col is None:
                raise _field_error(
                    f"表 {table['table_name']} 不存在快照日期列 {spec.snapshot_date_column}",
                    code="COLUMN_NOT_FOUND",
                    path=f"/objects/{obj_idx}/snapshot_date_column",
                    status_code=422,
                    fix=f"请改用表 {table['table_name']} 中的实际日期列",
                    candidates=rank_candidates(spec.snapshot_date_column, col_names),
                )
            if physical_value_kind(snap_col.get("type")) not in _SNAPSHOT_ALLOWED_KINDS:
                allowed = [
                    c["name"]
                    for c in table["columns"]
                    if physical_value_kind(c.get("type")) in _SNAPSHOT_ALLOWED_KINDS
                ]
                raise _field_error(
                    f"快照日期列 {spec.snapshot_date_column} 不是日期类、可按日期排序的文本或整数列",
                    code="INVALID_SNAPSHOT_COLUMN",
                    path=f"/objects/{obj_idx}/snapshot_date_column",
                    status_code=422,
                    fix="请改用日期类或可按日期排序的文本/整数列",
                    candidates=allowed[:MAX_ERROR_CANDIDATES] or None,
                )
        for col_name in spec.exclude_columns:
            if col_name not in col_by_name:
                raise _field_error(
                    f"表 {table['table_name']} 不存在列 {col_name}",
                    code="COLUMN_NOT_FOUND",
                    path=f"/objects/{obj_idx}/exclude_columns",
                    status_code=422,
                    fix=f"请改用表 {table['table_name']} 中的实际列名",
                    candidates=rank_candidates(col_name, col_names),
                )
        for col_name in spec.boolean_columns:
            if col_name not in col_by_name:
                raise _field_error(
                    f"表 {table['table_name']} 不存在列 {col_name}",
                    code="COLUMN_NOT_FOUND",
                    path=f"/objects/{obj_idx}/boolean_columns",
                    status_code=422,
                    fix=f"请改用表 {table['table_name']} 中的实际列名",
                    candidates=rank_candidates(col_name, col_names),
                )
        for col_name in spec.properties:
            if col_name not in col_by_name:
                raise _field_error(
                    f"表 {table['table_name']} 不存在列 {col_name}",
                    code="COLUMN_NOT_FOUND",
                    path=f"/objects/{obj_idx}/properties/{col_name}",
                    status_code=422,
                    fix=f"请改用表 {table['table_name']} 中的实际列名",
                    candidates=rank_candidates(col_name, col_names),
                )
        if spec.key_columns is not None:
            if len(spec.key_columns) != len(set(spec.key_columns)):
                raise _field_error(
                    f"对象 {spec.name} 的 key_columns 包含重复列",
                    code="KEY_COLUMNS_DUPLICATE",
                    path=f"/objects/{obj_idx}/key_columns",
                    status_code=422,
                    fix="请去除 key_columns 中的重复列名",
                )
            for col_name in spec.key_columns:
                if col_name not in col_by_name:
                    raise _field_error(
                        f"表 {table['table_name']} 不存在业务键列 {col_name}",
                        code="COLUMN_NOT_FOUND",
                        path=f"/objects/{obj_idx}/key_columns",
                        status_code=422,
                        fix=f"请改用表 {table['table_name']} 中的实际列名",
                        candidates=rank_candidates(col_name, col_names),
                    )
                if col_name == spec.snapshot_date_column:
                    raise _field_error(
                        f"业务键列 {col_name} 不能与 snapshot_date_column 相同",
                        code="KEY_COLUMN_IS_SNAPSHOT",
                        path=f"/objects/{obj_idx}/key_columns",
                        status_code=422,
                        fix="请从 key_columns 中移除快照日期列",
                    )
        excluded_for_obj = set(spec.exclude_columns)
        if spec.snapshot_date_column is not None:
            excluded_for_obj.add(spec.snapshot_date_column)
        expanded_cols_by_obj[obj_idx] = (
            spec,
            table,
            {c["name"] for c in table["columns"] if c["name"] not in excluded_for_obj},
        )

    # 2. Expand value_types and their IN (...) constraint rules.
    unique_tables = list(unique_tables_map.values())
    ops: list[DraftChangeOp] = []
    op_prefixes: list[str] = []
    bound_vt_by_obj_col: dict[tuple[int, str], tuple[str, str]] = {}
    vt_records: list[dict[str, Any]] = []

    for vt_idx, vt in enumerate(args.value_types):
        claim_type_name(
            vt.name,
            f"值类型 {vt.display_name or vt.name}",
            f"/value_types/{vt_idx}/name",
        )
        targets: list[tuple[int, str]] = []
        col_metas: list[dict[str, Any]] = []
        for col_idx, col_ref in enumerate(vt.columns):
            resolved_pairs, col_meta = _resolve_vt_column_targets(
                col_ref,
                vt_idx=vt_idx,
                col_idx=col_idx,
                obj_by_name_lower=obj_by_name_lower,
                unique_tables=unique_tables,
                objs_by_table_key=objs_by_table_key,
                expanded_cols_by_obj=expanded_cols_by_obj,
            )
            for pair in resolved_pairs:
                if pair in bound_vt_by_obj_col:
                    raise _field_error(
                        f"列 {pair[1]} 已被其他值类型绑定",
                        code="VALUE_TYPE_COLUMN_CONFLICT",
                        path=f"/value_types/{vt_idx}/columns/{col_idx}",
                        status_code=422,
                    )
                targets.append(pair)
            col_metas.append(col_meta)

        kinds: set[str] = set()
        for pair in targets:
            oi, cname = pair
            if cname in args.objects[oi].boolean_columns:
                kinds.add("boolean")
            else:
                table_cols = {c["name"]: c for c in resolved_tables_by_obj[oi]["columns"]}
                kinds.add(_inferred_value_kind(table_cols[cname].get("type")))
        if len(kinds) > 1:
            raise _field_error(
                f"值类型 {vt.name} 引用的列基础类型不一致（{', '.join(sorted(kinds))}）",
                code="VALUE_TYPE_KIND_MISMATCH",
                path=f"/value_types/{vt_idx}/columns",
                status_code=422,
            )
        base_kind = next(iter(kinds))
        first_col = col_metas[0]
        raw_values: list[Any] | None = (
            list(vt.values)
            if vt.values is not None
            else _comment_values(first_col.get("comment"))
        )
        if not raw_values:
            raise _field_error(
                f"值类型 {vt.name}：列 {first_col['name']} 的注释中没有可识别的枚举取值，请显式传入 values",
                code="VALUE_TYPE_VALUES_MISSING",
                path=f"/value_types/{vt_idx}/values",
                status_code=422,
            )
        numeric = base_kind in {"integer", "decimal", "float"}
        if base_kind == "boolean":
            normalized_bools: list[bool] = []
            for v in raw_values:
                norm = _normalize_boolean_value(v)
                if norm is None:
                    raise _field_error(
                        f"值类型 {vt.name} 是布尔列，无法识别布尔取值 {v!r}（支持 true/false、1/0、yes/no、是/否）",
                        code="VALUE_TYPE_VALUES_INVALID",
                        path=f"/value_types/{vt_idx}/values",
                        status_code=422,
                    )
                if norm not in normalized_bools:
                    normalized_bools.append(norm)
            raw_values = normalized_bools
            quoted = ", ".join("TRUE" if v else "FALSE" for v in raw_values)
        elif numeric:
            if not all(
                not isinstance(v, bool) and _NUMERIC_LITERAL_RE.fullmatch(str(v))
                for v in raw_values
            ):
                raise _field_error(
                    f"值类型 {vt.name} 是数值列（{base_kind}），取值 {raw_values} 不全是数字，请显式传入数值列表 values",
                    code="VALUE_TYPE_VALUES_INVALID",
                    path=f"/value_types/{vt_idx}/values",
                    status_code=422,
                )
            raw_values = list(dict.fromkeys(raw_values))
            quoted = ", ".join(str(v) for v in raw_values)
        else:
            raw_values = list(dict.fromkeys(raw_values))
            quoted = ", ".join("'" + str(v).replace("'", "''") + "'" for v in raw_values)

        vt_ref = f"vt_{vt_idx}"
        rule_ref = f"vtr_{vt_idx}"
        vt_display = (
            vt.display_name
            or _split_comment(first_col.get("comment"), covered=True)[0]
            or vt.name
        )[:240]
        vt_fields: dict[str, Any] = {
            "name": vt.name,
            "display_name": vt_display,
            "value_kind": base_kind,
        }
        if vt.description:
            vt_fields["description"] = vt.description
        if vt.evidence:
            vt_fields["evidence"] = vt.evidence
        ops.append(
            DraftChangeOp(
                operation="create",
                target_kind="value_type",
                client_ref=vt_ref,
                fields=vt_fields,
            )
        )
        op_prefixes.append(f"/value_types/{vt_idx}")
        rule_name = f"{vt.name[:233]}_values"
        ops.append(
            DraftChangeOp(
                operation="create",
                target_kind="rule",
                client_ref=rule_ref,
                fields={
                    "name": rule_name,
                    "display_name": f"{vt_display[:238]}取值",
                    "owner_kind": "value_type",
                    "owner_id": {"client_ref": vt_ref},
                    "rule_kind": "constraint",
                    "expression": f"{vt.name} IN ({quoted})",
                },
            )
        )
        op_prefixes.append(f"/value_types/{vt_idx}")
        for pair in targets:
            bound_vt_by_obj_col[pair] = (vt_ref, base_kind)
        vt_records.append(
            {
                "name": vt.name,
                "vt_ref": vt_ref,
                "rule_ref": rule_ref,
                "value_kind": base_kind,
                "values": raw_values,
            }
        )

    # 3. Expand object_types, properties, table datasets, and single-table mappings.
    table_name_counts: dict[str, int] = {}
    for tbl in unique_tables:
        table_name_counts[tbl["table_name"]] = table_name_counts.get(tbl["table_name"], 0) + 1
    shared_ds_ref_or_id: dict[tuple[str, str, str], tuple[str, bool]] = {}
    object_records: list[dict[str, Any]] = []
    ds_counter = 0

    for obj_idx, spec in enumerate(args.objects):
        table = resolved_tables_by_obj[obj_idx]
        tkey = (table["connection_id"], table["schema_name"], table["table_name"])
        obj_ref = f"obj_{obj_idx}"
        map_ref = f"map_{obj_idx}"

        excluded = set(spec.exclude_columns)
        flags = set(spec.boolean_columns)
        snapshot = spec.snapshot_date_column

        if spec.key_columns is not None:
            pk = list(spec.key_columns)
        else:
            pk = [c for c in table["primary_key"] if c != snapshot]

        excluded_pk = excluded & set(pk)
        if excluded_pk:
            raise _field_error(
                f"对象 {spec.name} 不能排除业务键列 {', '.join(sorted(excluded_pk))}",
                code="KEY_COLUMN_EXCLUDED",
                path=f"/objects/{obj_idx}/exclude_columns",
                status_code=422,
            )
        if snapshot is not None:
            excluded.add(snapshot)

        obj_display = spec.display_name
        if obj_display is None and table["comment"]:
            obj_display = _split_comment(table["comment"])[0][:240] or None
        obj_fields: dict[str, Any] = {"name": spec.name}
        if obj_display:
            obj_fields["display_name"] = obj_display
        if spec.description:
            obj_fields["description"] = spec.description
        if spec.synonyms:
            obj_fields["synonyms"] = list(spec.synonyms)
        if spec.tags:
            obj_fields["tags"] = list(spec.tags)
        if spec.evidence:
            obj_fields["evidence"] = spec.evidence

        obj_op_index = len(ops)
        ops.append(
            DraftChangeOp(
                operation="create",
                target_kind="object_type",
                client_ref=obj_ref,
                fields=obj_fields,
            )
        )
        op_prefixes.append(f"/objects/{obj_idx}")

        mapping_fields: dict[str, dict[str, Any]] = {}
        prop_name_to_ref: dict[str, str] = {}
        col_to_prop_name: dict[str, str] = {}
        prop_records: dict[str, dict[str, Any]] = {}
        seen_prop_names: set[str] = set()

        for col_idx, column in enumerate(table["columns"]):
            col = column["name"]
            if col in excluded:
                continue
            override = spec.properties.get(col)
            prop_name = override.name if (override and override.name) else col
            if not IDENTIFIER_RE.fullmatch(prop_name):
                raise _field_error(
                    f"{spec.name}.{col} 不能直接作为属性英文标识，请在 properties.{col}.name 中指定合法标识",
                    code="INVALID_IDENTIFIER",
                    path=f"/objects/{obj_idx}/properties/{col}",
                    status_code=422,
                )
            if prop_name.casefold() in seen_prop_names:
                raise _field_error(
                    f"对象 {spec.name} 中属性英文标识 {prop_name} 重复",
                    code="PROPERTY_NAME_DUPLICATE",
                    path=f"/objects/{obj_idx}/properties/{col}",
                    status_code=422,
                )
            seen_prop_names.add(prop_name.casefold())

            bound_vt = bound_vt_by_obj_col.get((obj_idx, col))
            existing_vt_id = override.value_type_id if override else None
            if bound_vt is not None and existing_vt_id is not None:
                raise _field_error(
                    f"列 {col} 同时在 value_types 与 properties.{col}.value_type_id 中绑定了值类型",
                    code="VALUE_TYPE_CONFLICT",
                    path=f"/objects/{obj_idx}/properties/{col}/value_type_id",
                    status_code=422,
                )

            covered = (bound_vt is not None) or (existing_vt_id is not None) or (col in flags)
            display, comment_desc = _split_comment(column.get("comment"), covered=covered)
            prop_kind = _inferred_value_kind(column.get("type"))
            if col in flags:
                prop_kind = "boolean"
            if override and override.value_kind is not None:
                prop_kind = override.value_kind.value

            prop_fields: dict[str, Any] = {
                "name": prop_name,
                "display_name": (
                    override.display_name
                    if (override and override.display_name is not None)
                    else (display or col)
                )[:240],
                "owner_type_id": {"client_ref": obj_ref},
                "value_kind": prop_kind,
            }

            if bound_vt is not None:
                vt_ref, vt_kind = bound_vt
                if override and override.value_kind is not None and override.value_kind.value != vt_kind:
                    raise _field_error(
                        f"列 {col} 覆盖的 value_kind（{override.value_kind.value}）与值类型基础类型（{vt_kind}）不一致",
                        code="VALUE_TYPE_KIND_MISMATCH",
                        path=f"/objects/{obj_idx}/properties/{col}/value_kind",
                        status_code=422,
                    )
                if col in flags and vt_kind != "boolean":
                    raise _field_error(
                        f"列 {col} 同时在 boolean_columns 中且绑定了非布尔值类型（{vt_kind}）",
                        code="VALUE_TYPE_KIND_MISMATCH",
                        path=f"/objects/{obj_idx}/boolean_columns",
                        status_code=422,
                    )
                prop_fields["value_type_id"] = {"client_ref": vt_ref}
                prop_fields["value_kind"] = vt_kind
            elif existing_vt_id is not None:
                existing_vt = existing_vts.get(str(existing_vt_id))
                if existing_vt is None:
                    raise _field_error(
                        f"值类型 {existing_vt_id} 不存在",
                        code="VALUE_TYPE_NOT_FOUND",
                        path=f"/objects/{obj_idx}/properties/{col}/value_type_id",
                        status_code=422,
                    )
                vt_kind = existing_vt["value_kind"]
                if override and override.value_kind is not None and override.value_kind.value != vt_kind:
                    raise _field_error(
                        f"列 {col} 覆盖的 value_kind（{override.value_kind.value}）与已有值类型基础类型（{vt_kind}）不一致",
                        code="VALUE_TYPE_KIND_MISMATCH",
                        path=f"/objects/{obj_idx}/properties/{col}/value_kind",
                        status_code=422,
                    )
                prop_fields["value_type_id"] = str(existing_vt_id)
                prop_fields["value_kind"] = vt_kind

            if override:
                if override.required is not None:
                    prop_fields["required"] = override.required
                if override.unique is not None:
                    prop_fields["unique"] = override.unique
                if override.synonyms is not None:
                    prop_fields["synonyms"] = list(override.synonyms)

            is_pk = col in pk
            if is_pk:
                prop_fields["identifier"] = True
                prop_fields["required"] = True
                prop_fields["unique"] = len(pk) == 1

            desc = (
                override.description
                if (override and override.description is not None)
                else comment_desc
            )
            if desc:
                prop_fields["description"] = desc[:8000]

            prop_ref = f"prop_{obj_idx}_{col_idx}"
            ops.append(
                DraftChangeOp(
                    operation="create",
                    target_kind="property",
                    client_ref=prop_ref,
                    fields=prop_fields,
                )
            )
            op_prefixes.append(f"/objects/{obj_idx}/properties/{col}")
            mapping_fields[prop_name] = {
                "kind": "column",
                "source_id": "main",
                "column": col,
            }
            prop_name_to_ref[prop_name] = prop_ref
            col_to_prop_name[col] = prop_name
            prop_records[col] = {
                "prop_ref": prop_ref,
                "name": prop_name,
                "value_kind": prop_fields["value_kind"],
                "identifier": is_pk,
                "vt_ref": bound_vt[0] if bound_vt is not None else None,
                "existing_vt_id": str(existing_vt_id) if existing_vt_id is not None else None,
            }

        title_prop_ref: str | None = None
        if spec.title_property is not None:
            resolved_title = col_to_prop_name.get(spec.title_property) or (
                spec.title_property if spec.title_property in prop_name_to_ref else None
            )
            if resolved_title is None:
                raise _field_error(
                    f"对象 {spec.name} 的 title_property {spec.title_property} 不是展开出的属性",
                    code="TITLE_PROPERTY_NOT_FOUND",
                    path=f"/objects/{obj_idx}/title_property",
                    status_code=422,
                    fix="请改用本次展开出的列名或属性英文标识",
                    candidates=rank_candidates(
                        spec.title_property,
                        list(dict.fromkeys([*col_to_prop_name, *prop_name_to_ref])),
                    ),
                )
            title_prop_ref = prop_name_to_ref[resolved_title]
            ops[obj_op_index].fields["title_property_id"] = {"client_ref": title_prop_ref}

        # Dataset: reuse if an identical table dataset exists in current draft or earlier in this batch.
        ds_entry = shared_ds_ref_or_id.get(tkey)
        if ds_entry is None:
            existing_ds_id = existing_table_ds.get(
                (table["connection_id"], table["schema_name"] or "", table["table_name"], snapshot)
            )
            if existing_ds_id is not None:
                ds_entry = (existing_ds_id, False)
            else:
                ds_ref = f"ds_{ds_counter}"
                ds_counter += 1
                raw_ds_name = (
                    f"{table['schema_name']}_{table['table_name']}"
                    if table_name_counts[table["table_name"]] > 1 and table["schema_name"]
                    else table["table_name"]
                )
                ds_name = _unique_dataset_name(raw_ds_name, taken_ds_names)
                ds_fields: dict[str, Any] = {
                    "name": ds_name,
                    "display_name": f"{(obj_display or spec.name)[:238]}数据",
                    "source_kind": "table",
                    "connection_id": table["connection_id"],
                    "schema_name": table["schema_name"] or None,
                    "table_name": table["table_name"],
                }
                if table.get("dialect"):
                    ds_fields["dialect"] = table["dialect"]
                if snapshot is not None:
                    ds_fields["snapshot_date_column"] = snapshot
                ops.append(
                    DraftChangeOp(
                        operation="create",
                        target_kind="dataset",
                        client_ref=ds_ref,
                        fields=ds_fields,
                    )
                )
                op_prefixes.append(f"/objects/{obj_idx}")
                ds_entry = (ds_ref, True)
            shared_ds_ref_or_id[tkey] = ds_entry

        ds_target_ref_or_id, ds_is_ref = ds_entry
        ops.append(
            DraftChangeOp(
                operation="create",
                target_kind="mapping",
                client_ref=map_ref,
                fields={
                    "type_id": {"client_ref": obj_ref},
                    "binding_mode": "independent",
                    "sources": [
                        {
                            "id": "main",
                            "dataset_id": (
                                {"client_ref": ds_target_ref_or_id}
                                if ds_is_ref
                                else ds_target_ref_or_id
                            ),
                            "key_columns": list(pk),
                        }
                    ],
                    "fields": mapping_fields,
                },
            )
        )
        op_prefixes.append(f"/objects/{obj_idx}")
        object_records.append(
            {
                "name": spec.name,
                "display_name": obj_display,
                "obj_ref": obj_ref,
                "map_ref": map_ref,
                "ds_ref_or_id": ds_target_ref_or_id,
                "ds_is_ref": ds_is_ref,
                "table": {
                    "connection_id": table["connection_id"],
                    "schema_name": table["schema_name"],
                    "table_name": table["table_name"],
                },
                "key_columns": list(pk),
                "snapshot_date_column": snapshot,
                "title_prop_ref": title_prop_ref,
                "properties": prop_records,
            }
        )

    try:
        res = draft_writes.apply_changes(
            db,
            ctx.session,
            ops,
            ctx.session.created_by,
            settings=settings,
            actor_kind="agent",
        )
    except ServiceError as exc:
        raise _normalize_write_error(
            exc, default_path="/objects", ops=ops, op_prefixes=op_prefixes
        ) from exc

    id_by_ref = {
        entry["client_ref"]: entry["target_id"]
        for entry in res["written"]
        if entry.get("client_ref")
    }
    kind_counts: dict[str, int] = {}
    for entry in res["written"]:
        kind = entry["target_kind"]
        kind_counts[kind] = kind_counts.get(kind, 0) + 1

    out_objects: list[dict[str, Any]] = []
    for rec in object_records:
        out_props: dict[str, dict[str, Any]] = {}
        for col, prec in rec["properties"].items():
            p_entry: dict[str, Any] = {
                "property_id": id_by_ref[prec["prop_ref"]],
                "name": prec["name"],
                "value_kind": prec["value_kind"],
            }
            if prec["identifier"]:
                p_entry["identifier"] = True
            if prec["vt_ref"] is not None:
                p_entry["value_type_id"] = id_by_ref[prec["vt_ref"]]
            elif prec["existing_vt_id"] is not None:
                p_entry["value_type_id"] = prec["existing_vt_id"]
            out_props[col] = p_entry
        out_objects.append(
            {
                "name": rec["name"],
                "display_name": rec["display_name"],
                "object_type_id": id_by_ref[rec["obj_ref"]],
                "dataset_id": (
                    id_by_ref[rec["ds_ref_or_id"]]
                    if rec["ds_is_ref"]
                    else rec["ds_ref_or_id"]
                ),
                "mapping_id": id_by_ref[rec["map_ref"]],
                "table": rec["table"],
                "key_columns": rec["key_columns"],
                "snapshot_date_column": rec["snapshot_date_column"],
                "title_property_id": (
                    id_by_ref[rec["title_prop_ref"]]
                    if rec["title_prop_ref"] is not None
                    else None
                ),
                "properties": out_props,
            }
        )

    out_vts = [
        {
            "name": vrec["name"],
            "value_type_id": id_by_ref[vrec["vt_ref"]],
            "rule_id": id_by_ref[vrec["rule_ref"]],
            "value_kind": vrec["value_kind"],
            "values": vrec["values"],
        }
        for vrec in vt_records
    ]

    return {
        "ok": True,
        "session_id": ctx.session.id,
        "workspace_id": ctx.workspace_id,
        "session_revision": res["session_revision"],
        "objects": out_objects,
        "value_types": out_vts,
        "summary": {
            "object_types": kind_counts.get("object_type", 0),
            "properties": kind_counts.get("property", 0),
            "value_types": kind_counts.get("value_type", 0),
            "rules": kind_counts.get("rule", 0),
            "datasets": kind_counts.get("dataset", 0),
            "mappings": kind_counts.get("mapping", 0),
        },
        "issues": res["issues"],
        "notices": res["notices"],
    }


def invoke(
    db: Session,
    name: str,
    arguments: dict[str, Any],
    settings,
    *,
    build_principal: Callable[[UserRecord, str], Principal],
) -> dict[str, Any]:
    """Validate tool arguments, verify session access, and execute a modeling MCP tool."""
    try:
        args = INPUTS[name].model_validate(arguments)
    except ValidationError as exc:
        if name == "apply_changes":
            raise _apply_arguments_error(exc) from exc
        if name == "add_objects_from_tables":
            raise _add_objects_arguments_error(exc) from exc
        raise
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
    if name == "apply_changes":
        return _apply_changes(db, ctx, args, settings)
    if name == "add_objects_from_tables":
        return _add_objects_from_tables(db, ctx, args, settings)
    raise ServiceError(f"未知建模工具：{name}", code="UNKNOWN_TOOL", status_code=400)
