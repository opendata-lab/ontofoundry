"""Shared endpoint key resolution and data_join inference for write validation and review candidates."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from difflib import get_close_matches
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from ontofoundry_api.db_models import ConnectionRecord, MetadataSnapshotRecord
from ontofoundry_api.domain.bindings import resolve_binding
from ontofoundry_api.domain.core import (
    ColumnBinding,
    CoreDraft,
    Dataset,
    ExpressionBinding,
    ValueKind,
)
from ontofoundry_api.domain.graph import DraftIndex
from ontofoundry_api.domain.validation import physical_value_kind
from ontofoundry_api.services.errors import ServiceError
from ontofoundry_api.services.metadata_catalog import schema_allowed
from ontofoundry_api.services.metadata_sync import normalize_schema

MAX_ERROR_CANDIDATES = 10


def rank_candidates(
    needle: str | None,
    options: Sequence[str],
    *,
    limit: int = MAX_ERROR_CANDIDATES,
) -> list[str]:
    """Return up to ``limit`` unique string candidates, prioritizing close matches to ``needle``."""
    unique = list(dict.fromkeys(opt for opt in options if isinstance(opt, str) and opt))
    if not unique or not needle:
        return unique[:limit]
    folded = needle.casefold()
    ranked: list[str] = []
    seen: set[str] = set()

    def add(item: str) -> None:
        if item not in seen:
            seen.add(item)
            ranked.append(item)

    for item in unique:
        if item.casefold() == folded:
            add(item)
    for item in unique:
        low = item.casefold()
        if folded in low or low in folded:
            add(item)
    lower_map: dict[str, list[str]] = {}
    for item in unique:
        lower_map.setdefault(item.casefold(), []).append(item)
    for close in get_close_matches(folded, list(lower_map), n=limit, cutoff=0.4):
        for item in lower_map[close]:
            add(item)
    for item in unique:
        if len(ranked) >= limit:
            break
        add(item)
    return ranked[:limit]


@dataclass(frozen=True)
class SyncedTableMeta:
    connection_id: str
    schema_name: str
    table_name: str
    columns: dict[str, dict[str, Any]]
    column_order: tuple[str, ...]
    primary_key: tuple[str, ...]
    foreign_keys: tuple[dict[str, Any], ...]
    observed_at: str | None = None


@dataclass(frozen=True)
class EndpointKeyCandidate:
    """One valid endpoint key (mapping_key or unique/identifier properties) on an object type."""

    key_spec: dict[str, Any]
    source_id: str | None
    dataset_id: UUID | None
    columns: tuple[str, ...]
    property_ids: tuple[UUID, ...]
    property_names: tuple[str, ...]
    col_kinds: tuple[ValueKind | None, ...]
    is_mapping_key: bool
    ddl_pk_incomplete: bool = False
    ddl_effective_pk: tuple[str, ...] = ()

    @property
    def width(self) -> int:
        if self.columns:
            return len(self.columns)
        return len(self.property_ids)

    @property
    def is_bound(self) -> bool:
        return self.dataset_id is not None and bool(self.columns)

    def to_candidate_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"key": self.key_spec}
        if self.property_names:
            out["properties"] = list(self.property_names)
        if self.columns:
            out["columns"] = list(self.columns)
        if self.dataset_id is not None:
            out["dataset_id"] = str(self.dataset_id)
        if self.ddl_pk_incomplete and self.ddl_effective_pk:
            out["ddl_primary_key"] = list(self.ddl_effective_pk)
        return out


def load_workspace_synced_tables(db: Session, workspace_id: str) -> list[dict[str, Any]]:
    """Load synced metadata snapshot tables for all connections in ``workspace_id``."""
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
    return entries


def match_dataset_tables(
    draft: CoreDraft,
    tables: Sequence[dict[str, Any]],
) -> dict[UUID, SyncedTableMeta]:
    """Match table datasets in ``draft`` to their synced metadata snapshot entries."""
    by_name: dict[str, list[dict[str, Any]]] = {}
    for table in tables:
        by_name.setdefault(table["table_name"], []).append(table)

    matched: dict[UUID, SyncedTableMeta] = {}
    for ds in draft.datasets:
        if ds.source_kind != "table" or not ds.table_name:
            continue
        candidates = by_name.get(ds.table_name, [])
        if ds.connection_id:
            candidates = [
                t
                for t in candidates
                if t["connection_id"] == ds.connection_id
                and t["schema_name"] == (ds.schema_name or t.get("default_schema", ""))
            ]
        elif ds.schema_name:
            candidates = [t for t in candidates if t["schema_name"] == ds.schema_name]
        if len(candidates) != 1:
            continue
        tbl = candidates[0]
        raw_cols = tbl.get("columns") or []
        col_map = {c["name"]: c for c in raw_cols if isinstance(c, dict) and c.get("name")}
        col_order = tuple(c["name"] for c in raw_cols if isinstance(c, dict) and c.get("name"))
        pk = tuple(tbl.get("primary_key") or [c["name"] for c in raw_cols if c.get("primary_key")])
        fks = tuple(fk for fk in (tbl.get("foreign_keys") or []) if isinstance(fk, dict))
        matched[ds.id] = SyncedTableMeta(
            connection_id=str(tbl["connection_id"]),
            schema_name=str(tbl.get("schema_name") or ""),
            table_name=str(tbl["table_name"]),
            columns=col_map,
            column_order=col_order,
            primary_key=pk,
            foreign_keys=fks,
            observed_at=tbl.get("observed_at"),
        )
    return matched


def dataset_columns(
    dataset: Dataset | None,
    meta: SyncedTableMeta | None,
) -> tuple[list[str], dict[str, ValueKind | None], dict[str, str]]:
    """Return ``(column_order, value_kinds_by_name, comments_by_name)`` combining draft & synced meta."""
    order: list[str] = []
    kinds: dict[str, ValueKind | None] = {}
    comments: dict[str, str] = {}
    if dataset and dataset.columns:
        for col in dataset.columns:
            order.append(col.name)
            kinds[col.name] = physical_value_kind(col.physical_type)
            comments[col.name] = col.comment or ""
    if meta is not None:
        for name in meta.column_order:
            c = meta.columns[name]
            if name not in kinds:
                order.append(name)
                kinds[name] = physical_value_kind(c.get("type"))
                comments[name] = c.get("comment") or ""
            else:
                if kinds[name] is None:
                    kinds[name] = physical_value_kind(c.get("type"))
                if not comments[name]:
                    comments[name] = c.get("comment") or ""
    return order, kinds, comments


def _kinds_compatible(a: ValueKind | None, b: ValueKind | None) -> bool:
    if a is None or b is None:
        return True
    return a == b


def _effective_ddl_pk(dataset: Dataset | None, meta: SyncedTableMeta | None) -> tuple[str, ...]:
    if meta is None or not meta.primary_key:
        return ()
    snap = dataset.snapshot_date_column if dataset else None
    if not snap:
        return meta.primary_key
    return tuple(c for c in meta.primary_key if c != snap)


def endpoint_key_candidates(
    draft: CoreDraft,
    index: DraftIndex,
    type_id: UUID,
    table_meta: dict[UUID, SyncedTableMeta],
) -> tuple[list[EndpointKeyCandidate], dict[UUID, set[str]]]:
    """Return ``(valid_keys, non_unique_columns_by_dataset)`` for ``type_id``.

    Valid keys include:
    1. ``mapping_key`` when ``binding.main`` has non-empty ``key_columns``;
    2. Single ``unique=True`` effective properties (not ``ExpressionBinding``);
    3. Complete ``identifier(type_id)`` property group (if not already covered by a single unique prop).
    """
    if type_id not in index.objects:
        return [], {}
    binding = resolve_binding(draft, type_id)
    candidates: list[EndpointKeyCandidate] = []
    unique_cols_by_ds: dict[UUID, set[str]] = {}
    non_unique_cols_by_ds: dict[UUID, set[str]] = {}

    if binding.main is not None and binding.main.key_columns:
        main_ds_id = binding.main.dataset_id
        main_ds = index.datasets.get(main_ds_id)
        main_meta = table_meta.get(main_ds_id)
        _, kinds, _ = dataset_columns(main_ds, main_meta)
        key_cols = tuple(binding.main.key_columns)
        eff_pk = _effective_ddl_pk(main_ds, main_meta)
        ddl_incomplete = bool(eff_pk) and set(key_cols) < set(eff_pk)
        candidates.append(
            EndpointKeyCandidate(
                key_spec={"kind": "mapping_key"},
                source_id=binding.main.id,
                dataset_id=main_ds_id,
                columns=key_cols,
                property_ids=(),
                property_names=(),
                col_kinds=tuple(kinds.get(c) for c in key_cols),
                is_mapping_key=True,
                ddl_pk_incomplete=ddl_incomplete,
                ddl_effective_pk=eff_pk,
            )
        )
        if len(key_cols) == 1 and not ddl_incomplete:
            unique_cols_by_ds.setdefault(main_ds_id, set()).add(key_cols[0])

    effective_props = index.effective_properties(type_id)
    prop_groups: list[list[Any]] = []
    seen_prop_sets: set[frozenset[UUID]] = set()

    for prop in effective_props:
        if prop.unique:
            pset = frozenset({prop.id})
            if pset not in seen_prop_sets:
                seen_prop_sets.add(pset)
                prop_groups.append([prop])

    ident = index.identifier(type_id)
    if ident:
        pset = frozenset(p.id for p in ident)
        if pset not in seen_prop_sets:
            seen_prop_sets.add(pset)
            prop_groups.append(list(ident))

    for group in prop_groups:
        field_bindings = [binding.fields.get(p.name) for p in group]
        if any(isinstance(fb, ExpressionBinding) for fb in field_bindings):
            continue
        if all(isinstance(fb, ColumnBinding) for fb in field_bindings):
            source_ids = {fb.source_id for fb in field_bindings}
            if len(source_ids) == 1:
                src_id = field_bindings[0].source_id
                source = binding.sources.get(src_id)
                ds_id = source.dataset_id if source else None
                cols = tuple(fb.column for fb in field_bindings)
                if len(set(cols)) != len(cols):
                    cols = ()
                    ds_id = None
                ds = index.datasets.get(ds_id) if ds_id else None
                _, kinds, _ = dataset_columns(ds, table_meta.get(ds_id) if ds_id else None)
                col_kinds = tuple(
                    kinds.get(c) if kinds.get(c) is not None else p.value_kind
                    for c, p in zip(cols, group, strict=False)
                )
                candidates.append(
                    EndpointKeyCandidate(
                        key_spec={
                            "kind": "properties",
                            "property_ids": [str(p.id) for p in group],
                        },
                        source_id=src_id,
                        dataset_id=ds_id,
                        columns=cols,
                        property_ids=tuple(p.id for p in group),
                        property_names=tuple(p.name for p in group),
                        col_kinds=col_kinds,
                        is_mapping_key=False,
                    )
                )
                if ds_id is not None and len(cols) == 1:
                    unique_cols_by_ds.setdefault(ds_id, set()).add(cols[0])
                continue
        # Unbound or cross-source declared unique key: still valid as explicit PropertiesKey candidate.
        candidates.append(
            EndpointKeyCandidate(
                key_spec={
                    "kind": "properties",
                    "property_ids": [str(p.id) for p in group],
                },
                source_id=None,
                dataset_id=None,
                columns=(),
                property_ids=tuple(p.id for p in group),
                property_names=tuple(p.name for p in group),
                col_kinds=tuple(p.value_kind for p in group),
                is_mapping_key=False,
            )
        )

    # Track columns on the endpoint's datasets that are known to be NON-unique.
    for prop in effective_props:
        fb = binding.fields.get(prop.name)
        if isinstance(fb, ColumnBinding):
            source = binding.sources.get(fb.source_id)
            if source is not None and fb.column not in unique_cols_by_ds.get(source.dataset_id, ()):
                non_unique_cols_by_ds.setdefault(source.dataset_id, set()).add(fb.column)
    if binding.main is not None:
        main_ds = index.datasets.get(binding.main.dataset_id)
        main_cols, _, _ = dataset_columns(main_ds, table_meta.get(binding.main.dataset_id))
        for col in main_cols:
            if col not in unique_cols_by_ds.get(binding.main.dataset_id, ()):
                non_unique_cols_by_ds.setdefault(binding.main.dataset_id, set()).add(col)

    return candidates, non_unique_cols_by_ds


def _dedupe_equivalent_keys(
    matches: list[EndpointKeyCandidate],
) -> list[EndpointKeyCandidate]:
    """When mapping_key and a properties key hit the exact same main source & ordered columns,
    prefer mapping_key (no ambiguity)."""
    main_mapping_keys = {
        (m.source_id, m.dataset_id, m.columns)
        for m in matches
        if m.is_mapping_key and m.is_bound
    }
    if not main_mapping_keys:
        return matches
    out: list[EndpointKeyCandidate] = []
    for m in matches:
        if (
            not m.is_mapping_key
            and m.is_bound
            and (m.source_id, m.dataset_id, m.columns) in main_mapping_keys
        ):
            continue
        out.append(m)
    return out


def _fk_mapped_columns(
    join_meta: SyncedTableMeta | None,
    join_columns: Sequence[str],
    target_ds: Dataset | None,
    target_meta: SyncedTableMeta | None,
) -> list[tuple[str, ...]]:
    """Return ordered referred column tuples if a synced FK maps ``join_columns`` to ``target_ds``."""
    if join_meta is None or not join_meta.foreign_keys:
        return []
    if target_meta is not None:
        target_conn = target_meta.connection_id
        target_schema = target_meta.schema_name
        target_table = target_meta.table_name
    elif target_ds is not None and target_ds.source_kind == "table" and target_ds.table_name:
        target_conn = target_ds.connection_id or ""
        target_schema = target_ds.schema_name or ""
        target_table = target_ds.table_name
    else:
        return []
    if target_conn and target_conn != join_meta.connection_id:
        return []

    mapped: list[tuple[str, ...]] = []
    join_set = set(join_columns)
    for fk in join_meta.foreign_keys:
        fk_cols = fk.get("constrained_columns") or fk.get("columns") or []
        ref_cols = fk.get("referred_columns") or []
        ref_table = fk.get("referred_table") or ""
        ref_schema = fk.get("referred_schema") or join_meta.schema_name
        if (
            ref_table != target_table
            or (target_schema and ref_schema != target_schema)
            or len(fk_cols) != len(ref_cols)
            or len(fk_cols) != len(join_columns)
            or set(fk_cols) != join_set
        ):
            continue
        col_to_ref = dict(zip(fk_cols, ref_cols, strict=True))
        ordered_ref = tuple(col_to_ref[c] for c in join_columns)
        if ordered_ref not in mapped:
            mapped.append(ordered_ref)
    return mapped


def _align_candidate_to_columns(
    cand: EndpointKeyCandidate,
    target_cols: Sequence[str],
    join_col_kinds: Sequence[ValueKind | None],
) -> tuple[EndpointKeyCandidate | None, str | None]:
    """Try aligning ``cand`` to ``target_cols`` in order.

    Returns ``(aligned_candidate, failure_reason)`` where ``failure_reason`` is one of:
    ``None``, ``"width"``, ``"order"``, ``"type"``, ``"ddl_pk_incomplete"``, ``"name"``.
    """
    if not cand.is_bound:
        return None, "unbound"
    if len(cand.columns) != len(target_cols):
        return None, "width"
    if cand.is_mapping_key:
        if tuple(target_cols) == cand.columns:
            if cand.ddl_pk_incomplete:
                return None, "ddl_pk_incomplete"
            if not all(
                _kinds_compatible(jk, ck)
                for jk, ck in zip(join_col_kinds, cand.col_kinds, strict=True)
            ):
                return None, "type"
            return cand, None
        if set(target_cols) == set(cand.columns):
            return None, "order"
        return None, "name"

    # PropertiesKey: single unique property or composite identifier (order follows column alignment).
    if len(cand.property_ids) == 1:
        if target_cols[0] != cand.columns[0]:
            return None, "name"
        if not _kinds_compatible(join_col_kinds[0], cand.col_kinds[0]):
            return None, "type"
        return cand, None

    if set(target_cols) != set(cand.columns):
        return None, "name"
    col_to_idx = {col: idx for idx, col in enumerate(cand.columns)}
    perm = [col_to_idx[c] for c in target_cols]
    ordered_pids = tuple(cand.property_ids[i] for i in perm)
    ordered_names = tuple(cand.property_names[i] for i in perm)
    ordered_kinds = tuple(cand.col_kinds[i] for i in perm)
    if not all(
        _kinds_compatible(jk, ck) for jk, ck in zip(join_col_kinds, ordered_kinds, strict=True)
    ):
        return None, "type"
    return (
        EndpointKeyCandidate(
            key_spec={"kind": "properties", "property_ids": [str(pid) for pid in ordered_pids]},
            source_id=cand.source_id,
            dataset_id=cand.dataset_id,
            columns=tuple(target_cols),
            property_ids=ordered_pids,
            property_names=ordered_names,
            col_kinds=ordered_kinds,
            is_mapping_key=False,
        ),
        None,
    )


def infer_mapping_table_side_key(
    draft: CoreDraft,
    index: DraftIndex,
    *,
    side: str,
    endpoint_type_id: UUID,
    join_dataset_id: UUID,
    join_columns: list[str],
    table_meta: dict[UUID, SyncedTableMeta],
    path_prefix: str = "data_join",
) -> dict[str, Any]:
    """Infer ``source_key`` or ``target_key`` for a ``mapping_table`` join.

    Raises a structured ``ServiceError`` with ``path``, ``code``, ``message``, ``fix``
    and up to 10 ``candidates`` when inference fails or is ambiguous.
    """
    side_zh = "源端" if side == "source" else "目标端"
    cols_path = f"{path_prefix}/{side}_columns"
    key_path = f"{path_prefix}/{side}_key"

    join_ds = index.datasets.get(join_dataset_id)
    if join_ds is None:
        raise ServiceError(
            f"映射数据集 {join_dataset_id} 不存在",
            code="VALIDATION_FAILED",
            status_code=422,
            details={
                "errors": [
                    {
                        "path": f"{path_prefix}/dataset_id",
                        "code": "dataset_not_found",
                        "message": f"映射数据集 {join_dataset_id} 不存在",
                        "fix": "请传入当前草稿或本批新建的有效数据集 UUID 或 client_ref",
                    }
                ]
            },
        )

    if len(set(join_columns)) != len(join_columns):
        raise ServiceError(
            f"映射表{side_zh}键列不能重复",
            code="VALIDATION_FAILED",
            status_code=422,
            details={
                "errors": [
                    {
                        "path": cols_path,
                        "code": "duplicate_columns",
                        "message": f"映射表{side_zh}键列不能重复",
                        "fix": f"请去除 {side}_columns 中的重复列名",
                    }
                ]
            },
        )

    join_meta = table_meta.get(join_dataset_id)
    join_col_order, join_col_kinds_map, _ = dataset_columns(join_ds, join_meta)
    if join_col_order:
        known = set(join_col_order)
        for idx, col in enumerate(join_columns):
            if col not in known:
                cands = rank_candidates(col, join_col_order)
                raise ServiceError(
                    f"数据集 {join_ds.name} 不存在列 {col}",
                    code="JOIN_COLUMN_NOT_FOUND",
                    status_code=422,
                    details={
                        "errors": [
                            {
                                "path": f"{cols_path}/{idx}",
                                "code": "column_not_found",
                                "message": f"数据集 {join_ds.name} 不存在列 {col}",
                                "fix": f"请改用数据集 {join_ds.name} 中的实际列名",
                                **({"candidates": cands} if cands else {}),
                            }
                        ]
                    },
                )
    join_col_kinds = [join_col_kinds_map.get(col) for col in join_columns]

    endpoint_obj = index.objects.get(endpoint_type_id)
    endpoint_label = (
        f"{endpoint_obj.display_name or endpoint_obj.name}（{endpoint_obj.name}）"
        if endpoint_obj
        else str(endpoint_type_id)
    )
    all_keys, non_unique_cols_by_ds = endpoint_key_candidates(
        draft, index, endpoint_type_id, table_meta
    )
    candidate_dicts = [k.to_candidate_dict() for k in all_keys[:MAX_ERROR_CANDIDATES]]

    if not all_keys:
        raise ServiceError(
            f"无法推断{side_zh}键：对象 {endpoint_label} 缺少主来源逻辑键、唯一属性或完整标识",
            code="DATA_JOIN_KEY_NOT_UNIQUE",
            status_code=422,
            details={
                "errors": [
                    {
                        "path": key_path,
                        "code": "data_join_key_not_unique",
                        "message": f"对象 {endpoint_label} 没有可用的唯一键或完整标识，无法推断 {side}_key",
                        "fix": f"请先为对象 {endpoint_obj.name if endpoint_obj else endpoint_type_id} 补齐映射主来源 key_columns、唯一属性或完整标识，再配置连接",
                    }
                ]
            },
        )

    # Tier 1: Exact ordered column alignment via synced FK or direct column name match.
    tier1_matches: list[EndpointKeyCandidate] = []
    fk_hit_any = False
    order_mismatch_cand: EndpointKeyCandidate | None = None
    type_mismatch_cand: EndpointKeyCandidate | None = None
    ddl_incomplete_cand: EndpointKeyCandidate | None = None

    for cand in all_keys:
        if not cand.is_bound or cand.dataset_id is None:
            continue
        target_ds = index.datasets.get(cand.dataset_id)
        fk_targets = _fk_mapped_columns(
            join_meta, join_columns, target_ds, table_meta.get(cand.dataset_id)
        )
        probe_tuples: list[tuple[str, ...]] = list(fk_targets)
        if fk_targets:
            fk_hit_any = True
        if tuple(join_columns) not in probe_tuples:
            probe_tuples.append(tuple(join_columns))

        for target_cols in probe_tuples:
            aligned, reason = _align_candidate_to_columns(cand, target_cols, join_col_kinds)
            if aligned is not None:
                tier1_matches.append(aligned)
                break
            if reason == "order" and order_mismatch_cand is None:
                order_mismatch_cand = cand
            elif reason == "type" and type_mismatch_cand is None:
                type_mismatch_cand = cand
            elif reason == "ddl_pk_incomplete" and ddl_incomplete_cand is None:
                ddl_incomplete_cand = cand

    tier1_matches = _dedupe_equivalent_keys(tier1_matches)
    # Deduplicate identical key_spec hits (e.g. if both FK and exact name matched the same key).
    dedup_t1: list[EndpointKeyCandidate] = []
    seen_specs: set[str] = set()
    for m in tier1_matches:
        sig = repr(m.key_spec)
        if sig not in seen_specs:
            seen_specs.add(sig)
            dedup_t1.append(m)
    tier1_matches = dedup_t1

    if len(tier1_matches) == 1:
        return tier1_matches[0].key_spec

    if len(tier1_matches) > 1:
        ambig_cands = [m.to_candidate_dict() for m in tier1_matches[:MAX_ERROR_CANDIDATES]]
        raise ServiceError(
            f"{side_zh}列 {join_columns} 同时匹配对象 {endpoint_label} 的多个可用键，无法唯一推断 {side}_key",
            code="DATA_JOIN_KEY_AMBIGUOUS",
            status_code=422,
            details={
                "errors": [
                    {
                        "path": key_path,
                        "code": "data_join_key_ambiguous",
                        "message": f"{side_zh}列 {join_columns} 命中对象 {endpoint_label} 的多个键，存在歧义",
                        "fix": f"请在 data_join.{side}_key 中显式指定其中一个候选键",
                        "candidates": ambig_cands,
                    }
                ]
            },
        )

    if ddl_incomplete_cand is not None:
        eff_pk = list(ddl_incomplete_cand.ddl_effective_pk)
        raise ServiceError(
            f"{side_zh}对象 {endpoint_label} 主来源键 {list(ddl_incomplete_cand.columns)} 仅覆盖同步表主键 {eff_pk} 的一部分，无法在当前快照粒度下证明唯一",
            code="DATA_JOIN_KEY_NOT_UNIQUE",
            status_code=422,
            details={
                "errors": [
                    {
                        "path": key_path,
                        "code": "data_join_key_not_unique",
                        "message": f"主来源键 {list(ddl_incomplete_cand.columns)} 是同步主键 {eff_pk} 的真子集，无法证明唯一",
                        "fix": f"请检查端点数据集是否缺少 snapshot_date_column、补全完整主键 {eff_pk}，或声明唯一属性后显式传入 {side}_key",
                        "candidates": candidate_dicts,
                    }
                ]
            },
        )

    if order_mismatch_cand is not None:
        raise ServiceError(
            f"{side_zh}列 {join_columns} 与对象 {endpoint_label} 主来源复合键 {list(order_mismatch_cand.columns)} 顺序不一致",
            code="DATA_JOIN_KEY_ORDER_MISMATCH",
            status_code=422,
            details={
                "errors": [
                    {
                        "path": cols_path,
                        "code": "data_join_key_order_mismatch",
                        "message": f"{side_zh}列 {join_columns} 与端点主来源键顺序 {list(order_mismatch_cand.columns)} 不一致",
                        "fix": f"请将 {side}_columns 按端点键顺序调整为 {list(order_mismatch_cand.columns)}，或显式指定 {side}_key",
                        "candidates": candidate_dicts,
                    }
                ]
            },
        )

    if type_mismatch_cand is not None:
        raise ServiceError(
            f"{side_zh}列 {join_columns} 与对象 {endpoint_label} 键列 {list(type_mismatch_cand.columns)} 类型不兼容",
            code="DATA_JOIN_TYPE_MISMATCH",
            status_code=422,
            details={
                "errors": [
                    {
                        "path": cols_path,
                        "code": "data_join_type_mismatch",
                        "message": f"{side_zh}列 {join_columns} 与端点键 {list(type_mismatch_cand.columns)} 的列类型不兼容",
                        "fix": "请核对两端列类型并改用与端点键类型兼容的列，或显式检查映射与表结构",
                        "candidates": candidate_dicts,
                    }
                ]
            },
        )

    # Guard: if join_columns explicitly match non-unique columns or a partial subset of a composite
    # key on the endpoint's own dataset (and no FK redirected them), reject as non-unique rather
    # than falling back to a different single key column!
    if not fk_hit_any:
        for ds_id, non_uniq_cols in non_unique_cols_by_ds.items():
            if all(c in non_uniq_cols for c in join_columns):
                partial_of = next(
                    (
                        k
                        for k in all_keys
                        if k.is_bound
                        and k.dataset_id == ds_id
                        and len(k.columns) > len(join_columns)
                        and set(join_columns) < set(k.columns)
                    ),
                    None,
                )
                if partial_of is not None:
                    detail_msg = (
                        f"{side_zh}列 {join_columns} 仅为对象 {endpoint_label} 复合键 "
                        f"{list(partial_of.columns)} 的一部分，不能单独作为唯一键"
                    )
                else:
                    detail_msg = (
                        f"{side_zh}列 {join_columns} 不是对象 {endpoint_label} 的唯一属性或完整标识"
                    )
                raise ServiceError(
                    detail_msg,
                    code="DATA_JOIN_KEY_NOT_UNIQUE",
                    status_code=422,
                    details={
                        "errors": [
                            {
                                "path": cols_path,
                                "code": "data_join_key_not_unique",
                                "message": detail_msg,
                                "fix": f"请改用对象 {endpoint_obj.name if endpoint_obj else endpoint_type_id} 的完整唯一键列，或显式指定 {side}_key",
                                "candidates": candidate_dicts,
                            }
                        ]
                    },
                )

    # Tier 2: Single-column fallback when column name differs and no synced FK exists
    # (common in Doris where foreign_keys is empty). Composite keys (>= 2 columns) never guess order.
    if len(join_columns) == 1:
        width_keys = [k for k in all_keys if k.width == 1 and not k.ddl_pk_incomplete]
        compat_keys = [
            k
            for k in width_keys
            if not k.col_kinds or _kinds_compatible(join_col_kinds[0], k.col_kinds[0])
        ]
        compat_keys = _dedupe_equivalent_keys(compat_keys)
        if len(compat_keys) == 1:
            return compat_keys[0].key_spec
        if len(compat_keys) > 1:
            raise ServiceError(
                f"{side_zh}列 {join_columns} 未按列名直接命中，且对象 {endpoint_label} 存在多个宽为 1 的可用键",
                code="DATA_JOIN_KEY_AMBIGUOUS",
                status_code=422,
                details={
                    "errors": [
                        {
                            "path": key_path,
                            "code": "data_join_key_ambiguous",
                            "message": f"对象 {endpoint_label} 存在多个宽为 1 的候选键，无法自动推断 {side}_key",
                            "fix": f"请在 data_join.{side}_key 中显式指定其中一个候选键",
                            "candidates": [k.to_candidate_dict() for k in compat_keys[:MAX_ERROR_CANDIDATES]],
                        }
                    ]
                },
            )
        if width_keys:
            raise ServiceError(
                f"{side_zh}列 {join_columns} 与对象 {endpoint_label} 可用键的列类型不兼容",
                code="DATA_JOIN_TYPE_MISMATCH",
                status_code=422,
                details={
                    "errors": [
                        {
                            "path": cols_path,
                            "code": "data_join_type_mismatch",
                            "message": f"{side_zh}列 {join_columns} 与对象 {endpoint_label} 可用键类型不兼容",
                            "fix": f"请改用类型匹配的列，或核对 {side}_key 对应的端点键",
                            "candidates": candidate_dicts,
                        }
                    ]
                },
            )

    # Composite key with no name/FK alignment, or width mismatch with all endpoint keys.
    same_width = [k for k in all_keys if k.width == len(join_columns) and not k.ddl_pk_incomplete]
    if same_width:
        raise ServiceError(
            f"{side_zh}复合列 {join_columns} 与对象 {endpoint_label} 键列名不同且缺少外键依据，无法确定列序",
            code="DATA_JOIN_KEY_AMBIGUOUS",
            status_code=422,
            details={
                "errors": [
                    {
                        "path": key_path,
                        "code": "data_join_key_ambiguous",
                        "message": f"{side_zh}复合列 {join_columns} 缺少列名或外键对齐依据，无法推断 {side}_key 及列序",
                        "fix": f"请显式指定 data_join.{side}_key 并确认 {side}_columns 与端点键按位一一对应",
                        "candidates": [k.to_candidate_dict() for k in same_width[:MAX_ERROR_CANDIDATES]],
                    }
                ]
            },
        )
    raise ServiceError(
        f"{side_zh}列数（{len(join_columns)}）与对象 {endpoint_label} 的可用键宽度不匹配",
        code="DATA_JOIN_KEY_NOT_FOUND",
        status_code=422,
        details={
            "errors": [
                {
                    "path": key_path,
                    "code": "data_join_key_not_found",
                    "message": f"对象 {endpoint_label} 没有列数为 {len(join_columns)} 的可用唯一键",
                    "fix": f"请按对象 {endpoint_obj.name if endpoint_obj else endpoint_type_id} 的可用键宽度提供 {side}_columns，并确认 {side}_key",
                    "candidates": candidate_dicts,
                }
            ]
        },
    )


def build_temp_candidate_draft(
    before_combined: dict[str, Any],
    raw_items: list[dict[str, Any]],
) -> CoreDraft:
    """Assemble a CoreDraft from the batch-final candidate definitions (masking pending data_joins)
    so ``resolve_binding`` and ``DraftIndex`` see all same-batch objects, properties, datasets, and mappings."""
    from ontofoundry_api.domain.instances import definitions
    from ontofoundry_api.domain.models import COLLECTIONS, ElementKind

    base = {k: list(v) if isinstance(v, list) else v for k, v in definitions(before_combined).items()}
    positions: dict[str, dict[str, int]] = {}
    for collection in COLLECTIONS.values():
        elems = [dict(e) for e in base.get(collection, [])]
        base[collection] = elems
        positions[collection] = {str(e["id"]): idx for idx, e in enumerate(elems)}

    for entry in raw_items:
        kind = entry["target_kind"]
        if kind not in {k.value for k in COLLECTIONS}:
            continue
        collection = COLLECTIONS[ElementKind(kind)]
        elems = base[collection]
        pos = positions[collection]
        tid = entry["target_id"]
        after = entry["after"]
        if after is None:
            if tid in pos:
                elems[pos[tid]] = None
                del pos[tid]
        else:
            sanitized = dict(after)
            if kind == "link_type" and entry.get("pending_join"):
                sanitized["data_join"] = None
            elif kind == "mapping" and entry.get("pending_join"):
                sanitized["inherited_link_bindings"] = {}
            if tid in pos:
                elems[pos[tid]] = sanitized
            else:
                pos[tid] = len(elems)
                elems.append(sanitized)

    for collection in COLLECTIONS.values():
        base[collection] = [e for e in base[collection] if e is not None]

    return CoreDraft.model_validate(base)
