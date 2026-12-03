"""Modeling review items derived from a session's draft, import report, and synced metadata."""

from __future__ import annotations

from collections import defaultdict
from typing import Any
from uuid import UUID

from sqlalchemy.orm import Session

from ontofoundry_api.domain.bindings import resolve_binding
from ontofoundry_api.domain.core import CoreDraft, MappingTableJoin, ValueKind
from ontofoundry_api.domain.graph import draft_index
from ontofoundry_api.domain.validation import _join, physical_value_kind
from ontofoundry_api.services.data_join_inference import (
    dedupe_equivalent,
    endpoint_keys,
    infer_endpoint_key,
)
from ontofoundry_api.services.errors import ServiceError
from ontofoundry_api.services.imports import session_import_review_items


def _match_table(dataset, tables_by_name):
    if dataset.source_kind != "table" or not dataset.table_name:
        return None
    matches = tables_by_name[dataset.table_name]
    if dataset.connection_id:
        matches = [
            t
            for t in matches
            if t["connection_id"] == dataset.connection_id
            and t["schema_name"] == (dataset.schema_name or t["default_schema"])
        ]
    elif dataset.schema_name:
        matches = [t for t in matches if t["schema_name"] == dataset.schema_name]
    return matches[0] if len(matches) == 1 else None


def _snapshot_candidates(draft: CoreDraft, tables_by_name: dict[str, list[dict]]):
    for dataset in draft.datasets:
        if dataset.snapshot_date_column:
            continue
        table = _match_table(dataset, tables_by_name)
        if table is None:
            continue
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


def _link_join_candidates(
    draft: CoreDraft,
    tables_by_name: dict[str, list[dict]],
    import_gaps: list[dict[str, Any]],
):
    index = draft_index(draft)
    rb_by_link: dict[UUID, list[dict]] = defaultdict(list)
    pr_by_link: dict[UUID, list[dict]] = defaultdict(list)
    for gap in import_gaps:
        if gap.get("kind") == "relationship_binding":
            rb_by_link[gap["target_id"]].append(gap)
        elif gap.get("kind") == "physical_relationship":
            for lid in gap["basis"].get("link_type_ids", ()):
                pr_by_link[lid].append(gap)
    inherited_bound = {lid for m in draft.mappings for lid in m.inherited_link_bindings}

    def ds_cols(ds_id: UUID) -> set[str]:
        ds = index.datasets.get(ds_id)
        if ds is None:
            return set()
        if ds.columns:
            return {c.name for c in ds.columns}
        tbl = _match_table(ds, tables_by_name)
        return {c["name"] for c in tbl["columns"]} if tbl else set()

    for link in draft.link_types:
        if link.data_join is not None:
            continue
        src_b, tgt_b = resolve_binding(draft, link.source_type_id), resolve_binding(draft, link.target_type_id)
        if not src_b.mappings and link.id in inherited_bound:
            continue
        if not src_b.mappings and not tgt_b.mappings and not rb_by_link.get(link.id) and not pr_by_link.get(link.id):
            continue

        src_keys = dedupe_equivalent(endpoint_keys(draft, index, link.source_type_id))
        tgt_keys = dedupe_equivalent(endpoint_keys(draft, index, link.target_type_id))
        missing = [
            *([] if src_keys else [f"源对象 {index.objects[link.source_type_id].name} 缺少可用键"]),
            *([] if tgt_keys else [f"目标对象 {index.objects[link.target_type_id].name} 缺少可用键"]),
        ]
        candidates: list[dict[str, Any]] = []
        seen: set[tuple[Any, ...]] = set()

        def try_add(ds_id: UUID, src_cols: list[str], tgt_cols: list[str], basis: dict[str, Any], _link=link, _seen=seen, _out=candidates) -> None:
            if not src_cols or not tgt_cols or (_link.source_type_id == _link.target_type_id and src_cols == tgt_cols):
                return
            known = ds_cols(ds_id)
            if known and not (set(src_cols) <= known and set(tgt_cols) <= known):
                return
            try:
                sk = infer_endpoint_key(draft, index, side="source", type_id=_link.source_type_id, columns=src_cols)
                tk = infer_endpoint_key(draft, index, side="target", type_id=_link.target_type_id, columns=tgt_cols)
                _join(draft, index, _link, MappingTableJoin.model_validate({
                    "kind": "mapping_table", "dataset_id": str(ds_id),
                    "source_columns": list(src_cols), "target_columns": list(tgt_cols),
                    "source_key": sk, "target_key": tk,
                }))
            except (ServiceError, ValueError):
                return
            sig = (str(ds_id), tuple(src_cols), tuple(tgt_cols), repr(sk), repr(tk))
            if sig not in _seen:
                _seen.add(sig)
                _out.append({
                    "dataset_id": ds_id, "source_columns": list(src_cols), "target_columns": list(tgt_cols),
                    "source_key": sk, "target_key": tk, "basis": basis,
                })

        if src_keys and tgt_keys:
            # (a) PR #155 import gap evidence (adapters/ossie/review.py)
            for rb in rb_by_link.get(link.id, ()):
                frm = rb["basis"].get("datasets", {}).get("from") or {}
                if frm.get("id") and frm.get("source_columns") and frm.get("physical_columns"):
                    try_add(frm["id"], list(frm["source_columns"]), list(frm["physical_columns"]), {
                        "kind": "import_declaration", "summary": "依据：导入报告中的关系绑定列对",
                        "source_path": rb["basis"].get("source_path"), "material_id": rb["basis"].get("material_id"),
                    })
            for pr in pr_by_link.get(link.id, ()):
                frm = pr["basis"].get("datasets", {}).get("from") or {}
                if frm.get("id") and frm.get("physical_columns"):
                    for sk in src_keys:
                        if sk.dataset_id == frm["id"] and sk.columns:
                            try_add(frm["id"], list(sk.columns), list(frm["physical_columns"]), {
                                "kind": "import_declaration", "summary": "依据：导入报告中的物理关联列对",
                                "source_path": pr["basis"].get("source_path"), "material_id": pr["basis"].get("material_id"),
                            })
            # (b) Draft bindings: source object's mapped dataset has columns matching a target key's bound columns
            for src in src_b.sources.values():
                cols = ds_cols(src.dataset_id)
                if not cols:
                    continue
                for sk in src_keys:
                    if not (sk.columns and set(sk.columns) <= cols):
                        continue
                    for tk in tgt_keys:
                        if tk.columns and set(tk.columns) <= cols:
                            try_add(src.dataset_id, list(sk.columns), list(tk.columns), {
                                "kind": "draft_binding", "summary": "依据：列名与目标键绑定列相同",
                            })

        if not candidates and not missing:
            missing.append("源对象已映射数据集中未找到与目标键绑定列同名的列，也无完整导入列对")
        label = link.display_name or link.name
        yield {
            "kind": "link_join_candidate",
            "target_kind": "link_type",
            "target_id": link.id,
            "message": f"关系 {label} 未配置 data_join，已提供 {len(candidates)} 个候选" if candidates else f"关系 {label} 未配置 data_join，依据不足",
            "candidates": candidates[:5],
            "missing": missing,
            "basis": {
                "link_type_id": link.id,
                "source_keys": [k.to_candidate() for k in src_keys[:5]],
                "target_keys": [k.to_candidate() for k in tgt_keys[:5]],
            },
        }


def review_items(
    db: Session,
    workspace_id: str,
    session_id: str,
    draft: CoreDraft,
    tables: list[dict],
) -> list[dict]:
    tables_by_name: dict[str, list[dict]] = defaultdict(list)
    for table in tables:
        tables_by_name[table["table_name"]].append(table)
    import_gaps = list(session_import_review_items(db, workspace_id, session_id, draft))
    return [
        *_link_join_candidates(draft, tables_by_name, import_gaps),
        *import_gaps,
        *_snapshot_candidates(draft, tables_by_name),
    ]
