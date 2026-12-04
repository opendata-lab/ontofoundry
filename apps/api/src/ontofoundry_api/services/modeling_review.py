"""Modeling review items derived from a session's draft, import report, and synced metadata."""

from __future__ import annotations

import re
from collections import defaultdict
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from ontofoundry_api.db_models import ConnectionRecord
from ontofoundry_api.domain.bindings import resolve_binding
from ontofoundry_api.domain.core import CoreDraft, MappingTableJoin, ValueKind
from ontofoundry_api.domain.graph import draft_index
from ontofoundry_api.domain.validation import (
    EndpointKey,
    _join,
    compare_ordered_columns,
    endpoint_keys,
    is_valid_snapshot_column_type,
    physical_value_kind,
)
from ontofoundry_api.services.data_join_inference import (
    dedupe_equivalent,
    infer_endpoint_key,
)
from ontofoundry_api.services.draft_writes import _check_datasets_for_write
from ontofoundry_api.services.errors import ServiceError
from ontofoundry_api.services.imports import (
    session_declared_dataset_connections,
    session_import_review_items,
)


def _match_table(dataset, tables_by_name, declared_connections: dict[UUID, str] | None = None):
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
    else:
        declared = (declared_connections or {}).get(dataset.id)
        if declared:
            matches = [t for t in matches if t["connection_name"] == declared]
        if dataset.schema_name:
            matches = [t for t in matches if t["schema_name"] == dataset.schema_name]
    return matches[0] if len(matches) == 1 else None


def _preflight_dataset_patch(
    db: Session,
    workspace_id: str,
    before_defs: dict[str, Any],
    dataset_id: UUID,
    patch_fields: dict[str, Any],
    snapshot_cache: dict[tuple[str, str], dict[str, dict[str, Any]] | None],
) -> str | None:
    """Dry-run a dataset patch via the write pipeline's exact dataset/column/graph check."""
    ds_str = str(dataset_id)
    after_datasets = [
        {**ds, **patch_fields} if ds["id"] == ds_str else ds
        for ds in before_defs.get("datasets", [])
    ]
    try:
        _check_datasets_for_write(
            db, workspace_id, before_defs, {**before_defs, "datasets": after_datasets},
            snapshot_tables_cache=snapshot_cache,
        )
    except (ServiceError, ValueError) as exc:
        return str(exc)
    return None


_DATE_COL_NAME_RE = re.compile(
    r"^(?:ds|dt|pt|p_?dt|p_?date|ymd|date|day)$|(?:^|_)(?:date|dt|ds|day|ymd|rq)(?:$|_id$|_key$|_str$|_no$)",
    re.IGNORECASE,
)
_DATE_COMMENT_RE = re.compile(r"日期|快照日|分区日|统计日|业务日|yyyy[-/]?mm[-/]?dd|\bdate\b", re.IGNORECASE)


def _snapshot_column_basis(column: dict[str, Any], pk_set: set[str]) -> str | None:
    """Match write-time snapshot_date_column rules: date/datetime, or key/comment-evidenced string/int."""
    physical_type = column.get("type")
    if not is_valid_snapshot_column_type(physical_type, allow_unknown=False):
        return None
    kind = physical_value_kind(physical_type)
    if kind in (ValueKind.DATE, ValueKind.DATETIME):
        return "日期类型"
    name = column["name"]
    comment = column.get("comment") or ""
    in_key = name in pk_set or bool(column.get("primary_key"))
    if in_key and (_DATE_COL_NAME_RE.search(name) or _DATE_COMMENT_RE.search(comment)):
        return "键列中的文本日期"
    if _DATE_COMMENT_RE.search(comment):
        return "注释指明日期"
    return None


def _snapshot_candidates(
    draft: CoreDraft,
    tables_by_name: dict[str, list[dict]],
    declared_connections: dict[UUID, str],
):
    for dataset in draft.datasets:
        if dataset.snapshot_date_column:
            continue
        table = _match_table(dataset, tables_by_name, declared_connections)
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
        if ds_id is not None and k.dataset_id != ds_id:
            continue
        rel = compare_ordered_columns(columns, k.columns)
        if rel == "exact":
            exact.append(k)
        elif rel == "reordered" and not k.is_mapping_key and len(k.property_ids) > 1:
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
        declared_pairs: list[dict[str, Any]] = []
        seen_pairs: set[tuple[Any, ...]] = set()

        def record_pair(kind: str, gap: dict[str, Any], frm: dict[str, Any], to: dict[str, Any], _pairs=declared_pairs, _seen=seen_pairs) -> None:
            frm_id, frm_cols = frm.get("id"), list(frm.get("physical_columns") or ())
            to_id, to_cols = to.get("id"), list(to.get("physical_columns") or ())
            src_cols = list(frm.get("source_columns") or ())
            if not (frm_id and frm_cols):
                return
            sig = (str(frm_id), tuple(src_cols), tuple(frm_cols), str(to_id) if to_id else None, tuple(to_cols))
            if sig in _seen:
                return
            _seen.add(sig)
            pair: dict[str, Any] = {
                "source_kind": kind,
                "from_dataset_id": frm_id,
                "from_table": frm.get("table_name"),
                "from_columns": frm_cols,
                "to_dataset_id": to_id,
                "to_table": to.get("table_name"),
                "to_columns": to_cols,
            }
            if src_cols:
                pair["source_columns"] = src_cols
            if gap["basis"].get("source_path"):
                pair["source_path"] = gap["basis"]["source_path"]
            _pairs.append(pair)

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

        # (a) PR #155 import gap evidence (adapters/ossie/review.py): collect all declarations & conflicts even if endpoint keys are missing.
        declared_to: dict[tuple[UUID, tuple[str, ...]], list[tuple[UUID | None, tuple[str, ...]]]] = defaultdict(list)
        for pr in pr_by_link.get(link.id, ()):
            ds_map = pr["basis"].get("datasets") or {}
            frm, to = ds_map.get("from") or {}, ds_map.get("to") or {}
            record_pair("physical_relationship", pr, frm, to)
            if frm.get("id") and frm.get("physical_columns") and to.get("physical_columns"):
                declared_to[(frm["id"], tuple(frm["physical_columns"]))].append((to.get("id"), tuple(to["physical_columns"])))
        pr_keys = set(declared_to)
        for rb in rb_by_link.get(link.id, ()):
            ds_map = rb["basis"].get("datasets") or {}
            frm, to = ds_map.get("from") or {}, ds_map.get("to") or {}
            record_pair("relationship_binding", rb, frm, to)
            fkey = (frm.get("id"), tuple(frm.get("physical_columns") or ()))
            if fkey[0] and fkey[1] and to.get("physical_columns") and fkey not in pr_keys:
                declared_to[fkey].append((to.get("id"), tuple(to["physical_columns"])))
        for (_, frm_cols), targets in declared_to.items():
            uniq = list(dict.fromkeys(targets))
            if len(uniq) > 1:
                import_conflict = True
                desc = " / ".join(",".join(cols) for _, cols in uniq)
                missing.append(f"导入声明对来源列 {list(frm_cols)} 存在冲突的目标键（{desc}），请人工核对")

        if src_keys and tgt_keys:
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
        basis_payload: dict[str, Any] = {
            "link_type_id": link.id,
            "source_keys": [k.to_candidate() for k in src_keys[:5]],
            "target_keys": [k.to_candidate() for k in tgt_keys[:5]],
        }
        if import_conflict and declared_pairs:
            basis_payload["conflict"] = {
                "declared_column_pairs": declared_pairs,
                "draft_endpoint_keys": {
                    "source_keys": [k.to_candidate() for k in src_keys[:5]],
                    "target_keys": [k.to_candidate() for k in tgt_keys[:5]],
                },
            }
        yield {
            "kind": "link_join_candidate",
            "target_kind": "link_type",
            "target_id": link.id,
            "message": f"关系 {label} 未配置 data_join，已提供 {len(candidates)} 个候选" if candidates else f"关系 {label} 未配置 data_join，依据不足",
            "candidates": candidates[:5],
            "missing": list(dict.fromkeys(missing)),
            "basis": basis_payload,
        }


def _dataset_connection_candidates(
    draft: CoreDraft,
    connections: list[ConnectionRecord],
    tables_by_name: dict[str, list[dict]],
    declared_connections: dict[UUID, str],
):
    for dataset in draft.datasets:
        if dataset.connection_id:
            continue
        declared_name = declared_connections.get(dataset.id)
        pool = [c for c in connections if c.name == declared_name] if declared_name else connections
        candidates: list[dict[str, Any]] = []
        missing = (
            [f"导入声明的连接「{declared_name}」在当前空间不存在，请先配置该连接或人工核对后绑定"]
            if declared_name and not pool
            else []
        )
        for conn in pool:
            patch_fields: dict[str, Any] = {"connection_id": conn.id}
            matched_table = None
            if dataset.source_kind == "table":
                synced = [
                    t
                    for t in tables_by_name.get(dataset.table_name or "", ())
                    if t["connection_id"] == conn.id
                    and (not dataset.schema_name or t["schema_name"] == dataset.schema_name)
                ]
                if len(synced) == 1:
                    matched_table = synced[0]
                    if not dataset.schema_name and matched_table["schema_name"]:
                        patch_fields["schema_name"] = matched_table["schema_name"]
            cand: dict[str, Any] = {
                "connection_id": conn.id,
                "connection_name": conn.name,
                "dialect": conn.kind,
                "table_synced": matched_table is not None,
                "apply_op": {
                    "operation": "patch",
                    "target_kind": "dataset",
                    "target_id": str(dataset.id),
                    "fields": patch_fields,
                },
            }
            if patch_fields.get("schema_name") or dataset.schema_name:
                cand["schema_name"] = patch_fields.get("schema_name") or dataset.schema_name
            candidates.append(cand)
        basis: dict[str, Any] = {
            "dataset_id": dataset.id,
            "source_kind": dataset.source_kind,
            "schema_name": dataset.schema_name,
            "table_name": dataset.table_name,
        }
        if declared_name:
            basis["declared_connection_name"] = declared_name
        item: dict[str, Any] = {
            "kind": "dataset_connection_candidate",
            "target_kind": "dataset",
            "target_id": dataset.id,
            "message": "",
            "candidates": candidates,
            "basis": basis,
        }
        if missing:
            item["missing"] = missing
        yield item


def preflight_review_items(
    db: Session, workspace_id: str, draft: CoreDraft, items: list[dict]
) -> list[dict]:
    """Preflight only the review items being returned, sharing one metadata snapshot cache."""
    if not any(i["kind"] in ("dataset_connection_candidate", "snapshot_date_candidate") for i in items):
        return items
    before_defs = draft.model_dump(mode="json")
    ds_labels = {d.id: d.display_name or d.name for d in draft.datasets}
    # Pin workspace connections in session identity map so resolve_dataset's db.get stays O(1).
    _conns = list(db.scalars(select(ConnectionRecord).where(ConnectionRecord.workspace_id == workspace_id)))
    snapshot_cache: dict[tuple[str, str], dict[str, dict[str, Any]] | None] = {}
    for item in items:
        if item["kind"] == "dataset_connection_candidate":
            raw_empty, missing, valid = not item["candidates"], list(item.get("missing") or ()), []
            for cand in item["candidates"]:
                err = _preflight_dataset_patch(
                    db, workspace_id, before_defs, item["target_id"], cand["apply_op"]["fields"], snapshot_cache
                )
                if err is None:
                    valid.append(cand)
                else:
                    missing.append(f"连接 {cand['connection_name']} 预检未通过：{err}")
            item["candidates"] = valid[:10]
            label, declared = ds_labels.get(item["target_id"], str(item["target_id"])), item["basis"].get("declared_connection_name")
            if len(valid) == 1:
                item["apply_op"] = valid[0]["apply_op"]
            item["message"] = (
                f"数据集 {label} 未绑定数据连接，仅有唯一可用连接 {valid[0]['connection_name']}，可直接提交 apply_op"
                if len(valid) == 1
                else f"数据集 {label} 未绑定数据连接，存在 {len(valid)} 个可用连接，请核对后选择"
                if valid
                else f"数据集 {label} 未绑定数据连接：导入声明的连接「{declared}」在当前空间不存在"
                if declared and raw_empty
                else f"数据集 {label} 未绑定数据连接，无通过预检的可用连接"
            )
            if missing:
                item["missing"] = missing
        elif item["kind"] == "snapshot_date_candidate":
            missing = []
            for col in item["basis"]["columns"]:
                if (op := col.get("apply_op")) is None:
                    continue
                err = _preflight_dataset_patch(
                    db, workspace_id, before_defs, item["target_id"], op["fields"], snapshot_cache
                )
                if err is not None:
                    col.pop("apply_op", None)
                    if err not in missing:
                        missing.append(err)
            if missing:
                item["missing"] = missing
                if not any("apply_op" in c for c in item["basis"]["columns"]):
                    item["message"] = "数据集未声明快照日期列；同步表结构提供日期候选，但预检未通过，未附 apply_op"
    return items


def review_items(
    db: Session,
    workspace_id: str,
    session_id: str,
    draft: CoreDraft,
    tables: list[dict],
    *,
    preflight: bool = True,
) -> list[dict]:
    tables_by_name: dict[str, list[dict]] = defaultdict(list)
    for table in tables:
        tables_by_name[table["table_name"]].append(table)
    connections = list(
        db.scalars(
            select(ConnectionRecord)
            .where(ConnectionRecord.workspace_id == workspace_id)
            .order_by(ConnectionRecord.name, ConnectionRecord.id)
        )
    )
    declared_connections = session_declared_dataset_connections(db, workspace_id, session_id)
    import_gaps = list(session_import_review_items(db, workspace_id, session_id, draft))
    items = [
        *_link_join_candidates(draft, tables_by_name, import_gaps),
        *import_gaps,
        *_dataset_connection_candidates(draft, connections, tables_by_name, declared_connections),
        *_snapshot_candidates(draft, tables_by_name, declared_connections),
    ]
    return preflight_review_items(db, workspace_id, draft, items) if preflight else items
