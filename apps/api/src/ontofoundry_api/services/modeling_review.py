"""Modeling review items derived from a session's draft, import report, and synced metadata."""

from __future__ import annotations

import re
from collections import defaultdict
from typing import Any
from uuid import UUID

from sqlalchemy.orm import Session

from ontofoundry_api.domain.bindings import resolve_binding
from ontofoundry_api.domain.core import CoreDraft, MappingTableJoin, ValueKind
from ontofoundry_api.domain.graph import draft_index
from ontofoundry_api.domain.validation import _join, physical_value_kind
from ontofoundry_api.services.data_join_inference import (
    EndpointKey,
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


_DATE_COL_NAME_RE = re.compile(
    r"^(?:ds|dt|pt|p_?dt|p_?date|ymd|date|day)$|(?:^|_)(?:date|dt|ds|day|ymd|rq)(?:$|_id$|_key$|_str$|_no$)",
    re.IGNORECASE,
)
_DATE_COMMENT_RE = re.compile(r"日期|快照日|分区日|统计日|业务日|yyyy[-/]?mm[-/]?dd|\bdate\b", re.IGNORECASE)


def _snapshot_column_basis(column: dict[str, Any], pk_set: set[str]) -> str | None:
    """Match write-time snapshot_date_column rules: date/datetime, or key/comment-evidenced string/int."""
    kind = physical_value_kind(column.get("type"))
    if kind in (ValueKind.DATE, ValueKind.DATETIME):
        return "日期类型"
    if kind in (ValueKind.STRING, ValueKind.INTEGER):
        name = column["name"]
        comment = column.get("comment") or ""
        in_key = name in pk_set or bool(column.get("primary_key"))
        if in_key and (_DATE_COL_NAME_RE.search(name) or _DATE_COMMENT_RE.search(comment)):
            return "键列中的文本日期"
        if _DATE_COMMENT_RE.search(comment):
            return "注释指明日期"
    return None


def _snapshot_candidates(draft: CoreDraft, tables_by_name: dict[str, list[dict]]):
    for dataset in draft.datasets:
        if dataset.snapshot_date_column:
            continue
        table = _match_table(dataset, tables_by_name)
        if table is None:
            continue
        pk_set = set(table.get("primary_key") or ())
        columns = []
        for column in table["columns"]:
            basis = _snapshot_column_basis(column, pk_set)
            if basis is not None:
                patch_fields: dict[str, Any] = {"snapshot_date_column": column["name"]}
                if not dataset.connection_id:
                    patch_fields["connection_id"] = table["connection_id"]
                if not dataset.schema_name and table["schema_name"]:
                    patch_fields["schema_name"] = table["schema_name"]
                columns.append(
                    {
                        "name": column["name"],
                        "physical_type": column["type"],
                        "comment": column.get("comment") or "",
                        "basis": basis,
                        "apply_op": {
                            "operation": "patch",
                            "target_kind": "dataset",
                            "target_id": str(dataset.id),
                            "fields": patch_fields,
                        },
                    }
                )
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


def _match_import_key(raw_keys: list[EndpointKey], ds_id: UUID | None, columns: list[str]) -> dict[str, Any] | None:
    """Resolve an endpoint key strictly from the import projection's declared ordered columns."""
    col_tuple, exact = tuple(columns), []
    for k in raw_keys:
        if not k.columns or len(k.columns) != len(col_tuple) or (ds_id is not None and k.dataset_id != ds_id):
            continue
        if k.columns == col_tuple:
            exact.append(k)
        elif not k.is_mapping_key and len(k.property_ids) > 1 and set(k.columns) == set(col_tuple):
            pos = {c: i for i, c in enumerate(k.columns)}
            pids = tuple(k.property_ids[pos[c]] for c in col_tuple)
            names = tuple(k.property_names[pos[c]] for c in col_tuple)
            exact.append(EndpointKey({"kind": "properties", "property_ids": [str(p) for p in pids]}, k.source_id, k.dataset_id, col_tuple, pids, names, False))
    exact = dedupe_equivalent(exact)
    return exact[0].key_spec if len(exact) == 1 else None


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

        src_raw = endpoint_keys(draft, index, link.source_type_id)
        tgt_raw = endpoint_keys(draft, index, link.target_type_id)
        src_keys, tgt_keys = dedupe_equivalent(src_raw), dedupe_equivalent(tgt_raw)
        missing = [
            *([] if src_keys else [f"源对象 {index.objects[link.source_type_id].name} 缺少可用键"]),
            *([] if tgt_keys else [f"目标对象 {index.objects[link.target_type_id].name} 缺少可用键"]),
        ]
        candidates: list[dict[str, Any]] = []
        seen: set[tuple[Any, ...]] = set()
        import_conflict = False

        def try_add(ds_id: UUID, src_cols: list[str], tgt_cols: list[str], basis: dict[str, Any], sk=None, tk=None, _link=link, _seen=seen, _out=candidates) -> None:
            if not src_cols or not tgt_cols or (_link.source_type_id == _link.target_type_id and src_cols == tgt_cols):
                return
            known = ds_cols(ds_id)
            if known and not (set(src_cols) <= known and set(tgt_cols) <= known):
                return
            try:
                sk_res = sk if sk is not None else infer_endpoint_key(draft, index, side="source", type_id=_link.source_type_id, columns=src_cols)
                tk_res = tk if tk is not None else infer_endpoint_key(draft, index, side="target", type_id=_link.target_type_id, columns=tgt_cols)
                _join(draft, index, _link, MappingTableJoin.model_validate({
                    "kind": "mapping_table", "dataset_id": str(ds_id),
                    "source_columns": list(src_cols), "target_columns": list(tgt_cols),
                    "source_key": sk_res, "target_key": tk_res,
                }))
            except (ServiceError, ValueError):
                return
            sig = (str(ds_id), tuple(src_cols), tuple(tgt_cols), repr(sk_res), repr(tk_res))
            if sig not in _seen:
                _seen.add(sig)
                join_payload = {
                    "kind": "mapping_table",
                    "dataset_id": str(ds_id),
                    "source_columns": list(src_cols),
                    "target_columns": list(tgt_cols),
                    "source_key": sk_res,
                    "target_key": tk_res,
                }
                _out.append({
                    "dataset_id": ds_id,
                    "source_columns": list(src_cols),
                    "target_columns": list(tgt_cols),
                    "source_key": sk_res,
                    "target_key": tk_res,
                    "basis": basis,
                    "apply_op": {
                        "operation": "patch",
                        "target_kind": "link_type",
                        "target_id": str(_link.id),
                        "fields": {"data_join": join_payload},
                    },
                })

        if src_keys and tgt_keys:
            # (a) PR #155 import gap evidence (adapters/ossie/review.py): aggregate all declarations before emitting.
            declared_to: dict[tuple[UUID, tuple[str, ...]], list[tuple[UUID | None, tuple[str, ...]]]] = defaultdict(list)
            for pr in pr_by_link.get(link.id, ()):
                ds_map = pr["basis"].get("datasets") or {}
                frm, to = ds_map.get("from") or {}, ds_map.get("to") or {}
                if frm.get("id") and frm.get("physical_columns") and to.get("physical_columns"):
                    declared_to[(frm["id"], tuple(frm["physical_columns"]))].append((to.get("id"), tuple(to["physical_columns"])))
            pr_keys = set(declared_to)
            for rb in rb_by_link.get(link.id, ()):
                ds_map = rb["basis"].get("datasets") or {}
                frm, to = ds_map.get("from") or {}, ds_map.get("to") or {}
                fkey = (frm.get("id"), tuple(frm.get("physical_columns") or ()))
                if fkey[0] and fkey[1] and to.get("physical_columns") and fkey not in pr_keys:
                    declared_to[fkey].append((to.get("id"), tuple(to["physical_columns"])))
            for (_, frm_cols), targets in declared_to.items():
                uniq = list(dict.fromkeys(targets))
                if len(uniq) > 1:
                    import_conflict = True
                    desc = " / ".join(",".join(cols) for _, cols in uniq)
                    missing.append(f"导入声明对来源列 {list(frm_cols)} 存在冲突的目标键（{desc}），请人工核对")

            def resolve_import_tk(to_id: UUID | None, to_cols: list[str] | None, frm_cols: list[str], _tgt_raw=tgt_raw, _link=link) -> dict[str, Any] | None:
                if to_cols is not None:
                    return _match_import_key(_tgt_raw, to_id, to_cols) if len(to_cols) == len(frm_cols) else None
                try:
                    return infer_endpoint_key(draft, index, side="target", type_id=_link.target_type_id, columns=frm_cols)
                except ServiceError:
                    return None

            if not import_conflict:
                for rb in rb_by_link.get(link.id, ()):
                    ds_map = rb["basis"].get("datasets") or {}
                    frm, to = ds_map.get("from") or {}, ds_map.get("to") or {}
                    if not (frm.get("id") and frm.get("source_columns") and frm.get("physical_columns")):
                        continue
                    pr_targets = list(dict.fromkeys(declared_to.get((frm["id"], tuple(frm["physical_columns"])), ())))
                    to_id, to_cols = (pr_targets[0][0], list(pr_targets[0][1])) if pr_targets else (to.get("id"), to.get("physical_columns"))
                    sk = _match_import_key(src_raw, frm["id"], list(frm["source_columns"])) or _match_import_key(src_raw, None, list(frm["source_columns"]))
                    tk = resolve_import_tk(to_id, list(to_cols) if to_cols else None, list(frm["physical_columns"]))
                    if sk is None or tk is None:
                        import_conflict = True
                        candidates.clear()
                        missing.append(f"导入关系绑定列对与草稿可用键冲突（目标列 {to_cols or frm['physical_columns']}），请人工核对")
                        break
                    try_add(frm["id"], list(frm["source_columns"]), list(frm["physical_columns"]), {
                        "kind": "import_declaration", "summary": "依据：导入报告中的关系绑定列对",
                        "source_path": rb["basis"].get("source_path"), "material_id": rb["basis"].get("material_id"),
                    }, sk, tk)
            if not import_conflict:
                for pr in pr_by_link.get(link.id, ()):
                    ds_map = pr["basis"].get("datasets") or {}
                    frm, to = ds_map.get("from") or {}, ds_map.get("to") or {}
                    if not (frm.get("id") and frm.get("physical_columns")):
                        continue
                    to_cols = to.get("physical_columns")
                    tk = resolve_import_tk(to.get("id"), list(to_cols) if to_cols else None, list(frm["physical_columns"]))
                    if to_cols is not None and tk is None:
                        import_conflict = True
                        candidates.clear()
                        missing.append(f"导入物理关联目标列 {to_cols} 与目标对象可用键冲突，请人工核对")
                        break
                    for sk in src_keys:
                        if sk.dataset_id == frm["id"] and sk.columns:
                            try_add(frm["id"], list(sk.columns), list(frm["physical_columns"]), {
                                "kind": "import_declaration", "summary": "依据：导入报告中的物理关联列对",
                                "source_path": pr["basis"].get("source_path"), "material_id": pr["basis"].get("material_id"),
                            }, sk.key_spec, tk)
            # (b) Draft bindings: only source keys actually bound on that source (main key_columns or properties on it).
            if not import_conflict and not candidates:
                for src in src_b.sources.values():
                    cols = ds_cols(src.dataset_id)
                    if not cols:
                        continue
                    for sk in src_keys:
                        if sk.source_id != src.id or sk.dataset_id != src.dataset_id or not (sk.columns and set(sk.columns) <= cols):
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
            "missing": list(dict.fromkeys(missing)),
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
