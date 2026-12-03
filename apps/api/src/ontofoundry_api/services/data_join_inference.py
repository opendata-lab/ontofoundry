"""Minimal endpoint key enumeration and data_join key inference."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any
from uuid import UUID

from ontofoundry_api.domain.bindings import resolve_binding
from ontofoundry_api.domain.core import ColumnBinding, CoreDraft, ExpressionBinding
from ontofoundry_api.domain.graph import DraftIndex
from ontofoundry_api.services.errors import ServiceError

MAX_CANDIDATES = 10


@dataclass(frozen=True)
class EndpointKey:
    key_spec: dict[str, Any]
    source_id: str | None
    dataset_id: UUID | None
    columns: tuple[str, ...]
    property_ids: tuple[UUID, ...]
    property_names: tuple[str, ...]
    is_mapping_key: bool

    @property
    def width(self) -> int:
        return len(self.columns) or len(self.property_ids)

    def to_candidate(self) -> dict[str, Any]:
        out: dict[str, Any] = {"key": self.key_spec}
        if self.property_names:
            out["properties"] = list(self.property_names)
        if self.columns:
            out["columns"] = list(self.columns)
        return out


def endpoint_keys(draft: CoreDraft, index: DraftIndex, type_id: UUID) -> list[EndpointKey]:
    """Return declared unique keys: mapping_key, complete identifier group, single unique properties."""
    if type_id not in index.objects:
        return []
    binding = resolve_binding(draft, type_id)
    out: list[EndpointKey] = []
    if binding.main is not None and binding.main.key_columns:
        m = binding.main
        out.append(EndpointKey({"kind": "mapping_key"}, m.id, m.dataset_id, tuple(m.key_columns), (), (), True))
    groups: list[list[Any]] = []
    seen: set[frozenset[UUID]] = set()
    ident = index.identifier(type_id)
    if ident:
        seen.add(frozenset(p.id for p in ident))
        groups.append(list(ident))
    for prop in index.effective_properties(type_id):
        if prop.unique and frozenset({prop.id}) not in seen:
            seen.add(frozenset({prop.id}))
            groups.append([prop])
    for group in groups:
        fbs = [binding.fields.get(p.name) for p in group]
        if any(isinstance(fb, ExpressionBinding) for fb in fbs):
            continue
        src_id, ds_id, cols = None, None, ()
        if all(isinstance(fb, ColumnBinding) for fb in fbs) and len({fb.source_id for fb in fbs}) == 1:
            src_id = fbs[0].source_id
            src = binding.sources.get(src_id)
            ds_id = src.dataset_id if src else None
            c = tuple(fb.column for fb in fbs)
            cols = c if len(set(c)) == len(c) else ()
        out.append(EndpointKey(
            {"kind": "properties", "property_ids": [str(p.id) for p in group]},
            src_id, ds_id, cols, tuple(p.id for p in group), tuple(p.name for p in group), False,
        ))
    return out


def dedupe_equivalent(keys: list[EndpointKey]) -> list[EndpointKey]:
    main_keys = {(k.source_id, k.dataset_id, frozenset(k.columns)) for k in keys if k.is_mapping_key and k.columns}
    if not main_keys:
        return keys
    return [k for k in keys if k.is_mapping_key or (k.source_id, k.dataset_id, frozenset(k.columns)) not in main_keys]


def _key_error(code: str, path: str, msg: str, fix: str, cands: list[dict[str, Any]]) -> ServiceError:
    return ServiceError(
        msg, code=code, status_code=422,
        details={"errors": [{"path": path, "code": code.lower(), "message": msg, "fix": fix, **({"candidates": cands} if cands else {})}]},
    )


def infer_endpoint_key(
    draft: CoreDraft, index: DraftIndex, *, side: str, type_id: UUID, columns: list[str], path_prefix: str = "data_join"
) -> dict[str, Any]:
    """Infer source_key/target_key: exact ordered match first; width fallback only for single-column keys."""
    keys = dedupe_equivalent(endpoint_keys(draft, index, type_id))
    col_tuple = tuple(columns)
    exact = [k for k in keys if k.columns == col_tuple]
    if len(exact) == 1:
        return exact[0].key_spec
    obj = index.objects.get(type_id)
    label, side_zh = (obj.name if obj else str(type_id)), ("源端" if side == "source" else "目标端")
    if len(col_tuple) > 1 and not exact:
        reordered = [k for k in keys if len(k.columns) == len(col_tuple) and set(k.columns) == set(col_tuple)]
        if reordered:
            expected = list(reordered[0].columns)
            raise _key_error(
                "DATA_JOIN_KEY_ORDER_MISMATCH",
                f"{path_prefix}/{side}_columns",
                f"{side_zh}复合列 {columns} 与对象 {label} 的可用键列序不一致，期望顺序为 {expected}",
                f"请将 {path_prefix}.{side}_columns 列序调整为 {expected}，或显式指定 {path_prefix}.{side}_key",
                [k.to_candidate() for k in reordered[:MAX_CANDIDATES]],
            )
    same_width = [] if exact else [k for k in keys if k.width == len(col_tuple)]
    if len(col_tuple) == 1 and len(same_width) == 1:
        return same_width[0].key_spec

    ambig = len(exact) > 1 or (len(col_tuple) == 1 and len(same_width) > 1) or (len(col_tuple) > 1 and bool(same_width))
    cands = [k.to_candidate() for k in (exact or same_width or keys)[:MAX_CANDIDATES]]
    msg = (
        f"{side_zh}复合列 {columns} 未按列名命中对象 {label} 的可用键，需显式指定 {side}_key"
        if len(col_tuple) > 1 and same_width
        else f"{side_zh}列 {columns} 命中对象 {label} 的多个可用键，无法唯一推断 {side}_key"
        if ambig else f"无法为对象 {label} 推断与 {side_zh}列 {columns} 匹配的 {side}_key"
    )
    raise _key_error(
        "DATA_JOIN_KEY_AMBIGUOUS" if ambig else "DATA_JOIN_KEY_NOT_FOUND",
        f"{path_prefix}/{side}_key",
        msg,
        f"请在 {path_prefix}.{side}_key 中显式指定可用键，或检查端点映射与列数",
        cands,
    )
