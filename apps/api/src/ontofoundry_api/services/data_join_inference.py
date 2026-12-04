"""Minimal endpoint key enumeration and data_join key inference."""

from __future__ import annotations

from typing import Any
from uuid import UUID

from ontofoundry_api.domain.core import CoreDraft
from ontofoundry_api.domain.graph import DraftIndex
from ontofoundry_api.domain.validation import (
    EndpointKey,
    compare_ordered_columns,
    endpoint_keys,
)
from ontofoundry_api.services.errors import ServiceError

MAX_CANDIDATES = 10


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
    exact = [k for k in keys if compare_ordered_columns(columns, k.columns) == "exact"]
    if len(exact) == 1:
        return exact[0].key_spec
    obj = index.objects.get(type_id)
    label, side_zh = (obj.name if obj else str(type_id)), ("源端" if side == "source" else "目标端")
    if not exact:
        reordered = [k for k in keys if compare_ordered_columns(columns, k.columns) == "reordered"]
        if reordered:
            expected = list(reordered[0].columns)
            raise _key_error(
                "DATA_JOIN_KEY_ORDER_MISMATCH",
                f"{path_prefix}/{side}_columns",
                f"{side_zh}复合列 {columns} 与对象 {label} 的可用键列序不一致，期望顺序为 {expected}",
                f"请将 {path_prefix}.{side}_columns 调整为与端点键一致的顺序：{expected}",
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
