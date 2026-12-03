"""Modeling review items derived from a session's draft, import report, and synced metadata."""

from __future__ import annotations

from collections import defaultdict
from typing import Any
from uuid import UUID

from sqlalchemy.orm import Session

from ontofoundry_api.domain.bindings import resolve_binding
from ontofoundry_api.domain.core import (
    ColumnBinding,
    CoreDraft,
    LinkType,
    MappingTableJoin,
    Multiplicity,
    ValueKind,
)
from ontofoundry_api.domain.graph import DraftIndex, draft_index
from ontofoundry_api.domain.validation import _join, physical_value_kind
from ontofoundry_api.services.data_join_inference import (
    EndpointKeyCandidate,
    SyncedTableMeta,
    _align_candidate_to_columns,
    _dedupe_equivalent_keys,
    _kinds_compatible,
    dataset_columns,
    endpoint_key_candidates,
    match_dataset_tables,
)
from ontofoundry_api.services.imports import session_import_review_items

_MAX_JOIN_CANDIDATES_PER_LINK = 5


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


def _match_endpoint_key(
    keys: list[EndpointKeyCandidate],
    cols: list[str],
    join_col_kinds: list[ValueKind | None],
    *,
    preferred_ds_id: UUID | None = None,
    allow_width1_fallback: bool = True,
) -> EndpointKeyCandidate | None:
    """Align ordered ``cols`` to an endpoint key, preferring exact aligned key over width-1 fallback."""
    if not cols or not keys:
        return None
    aligned: list[EndpointKeyCandidate] = []
    for cand in keys:
        if preferred_ds_id is not None and cand.dataset_id is not None and cand.dataset_id != preferred_ds_id:
            continue
        matched, _ = _align_candidate_to_columns(cand, cols, join_col_kinds)
        if matched is not None:
            aligned.append(matched)
    aligned = _dedupe_equivalent_keys(aligned)
    if len(aligned) == 1:
        return aligned[0]
    if len(aligned) > 1:
        return None

    if allow_width1_fallback and len(cols) == 1:
        compat = [
            k
            for k in keys
            if k.width == 1
            and not k.ddl_pk_incomplete
            and (preferred_ds_id is None or k.dataset_id is None or k.dataset_id == preferred_ds_id)
            and (not k.col_kinds or _kinds_compatible(join_col_kinds[0], k.col_kinds[0]))
        ]
        compat = _dedupe_equivalent_keys(compat)
        if len(compat) == 1:
            return compat[0]
    return None


def _validate_submittable_candidate(
    draft: CoreDraft,
    index: DraftIndex,
    link: LinkType,
    table_meta: dict[UUID, SyncedTableMeta],
    *,
    dataset_id: UUID,
    source_columns: list[str],
    target_columns: list[str],
    source_key: EndpointKeyCandidate,
    target_key: EndpointKeyCandidate,
) -> dict[str, Any] | None:
    """Verify a candidate join passes canonical MappingTableJoin & domain _join validation."""
    ds = index.datasets.get(dataset_id)
    if ds is None:
        return None
    col_order, col_kinds, _ = dataset_columns(ds, table_meta.get(dataset_id))
    if col_order:
        known = set(col_order)
        if any(c not in known for c in (*source_columns, *target_columns)):
            return None
    src_kinds = [col_kinds.get(c) for c in source_columns]
    tgt_kinds = [col_kinds.get(c) for c in target_columns]
    if (
        source_key.col_kinds
        and len(source_key.col_kinds) == len(src_kinds)
        and not all(_kinds_compatible(a, b) for a, b in zip(src_kinds, source_key.col_kinds, strict=True))
    ):
        return None
    if (
        target_key.col_kinds
        and len(target_key.col_kinds) == len(tgt_kinds)
        and not all(_kinds_compatible(a, b) for a, b in zip(tgt_kinds, target_key.col_kinds, strict=True))
    ):
        return None
    if link.source_type_id == link.target_type_id and tuple(source_columns) == tuple(target_columns):
        return None

    payload = {
        "kind": "mapping_table",
        "dataset_id": str(dataset_id),
        "source_columns": list(source_columns),
        "target_columns": list(target_columns),
        "source_key": source_key.key_spec,
        "target_key": target_key.key_spec,
    }
    try:
        model = MappingTableJoin.model_validate(payload)
        _join(draft, index, link, model)
    except ValueError:
        return None
    return {
        "dataset_id": dataset_id,
        "table_name": ds.table_name,
        "source_columns": list(source_columns),
        "target_columns": list(target_columns),
        "source_key": source_key.key_spec,
        "target_key": target_key.key_spec,
    }


def _resolved_fks_by_dataset(
    draft: CoreDraft,
    table_meta: dict[UUID, SyncedTableMeta],
) -> dict[UUID, list[tuple[list[str], UUID, list[str], dict[str, Any]]]]:
    """Index synced foreign keys as ``ds_id -> [(fk_cols, ref_ds_id, ref_cols, raw_fk), ...]``."""
    ds_by_table: dict[tuple[str, str, str], list[UUID]] = defaultdict(list)
    for ds in draft.datasets:
        meta = table_meta.get(ds.id)
        if meta is not None:
            ds_by_table[(meta.connection_id, meta.schema_name, meta.table_name)].append(ds.id)
        elif ds.source_kind == "table" and ds.connection_id and ds.table_name:
            ds_by_table[(ds.connection_id, ds.schema_name or "", ds.table_name)].append(ds.id)

    result: dict[UUID, list[tuple[list[str], UUID, list[str], dict[str, Any]]]] = defaultdict(list)
    for ds in draft.datasets:
        meta = table_meta.get(ds.id)
        if meta is None or not meta.foreign_keys:
            continue
        for fk in meta.foreign_keys:
            fk_cols = list(fk.get("constrained_columns") or fk.get("columns") or [])
            ref_cols = list(fk.get("referred_columns") or [])
            ref_table = fk.get("referred_table") or ""
            ref_schema = fk.get("referred_schema") or meta.schema_name
            if not fk_cols or len(fk_cols) != len(ref_cols) or not ref_table:
                continue
            for ref_ds_id in ds_by_table.get((meta.connection_id, ref_schema, ref_table), ()):
                result[ds.id].append((fk_cols, ref_ds_id, ref_cols, fk))
    return result


def _link_join_candidates(
    draft: CoreDraft,
    tables: list[dict],
    import_gaps: list[dict[str, Any]],
):
    """Produce submittable data_join candidates for every existing link with data_join=None."""
    index = draft_index(draft)
    table_meta = match_dataset_tables(draft, tables)
    fks_by_ds = _resolved_fks_by_dataset(draft, table_meta)

    rb_by_link: dict[UUID, list[dict[str, Any]]] = defaultdict(list)
    pr_by_link: dict[UUID, list[dict[str, Any]]] = defaultdict(list)
    pr_by_from_ds: dict[UUID, list[dict[str, Any]]] = defaultdict(list)
    for gap in import_gaps:
        if gap.get("kind") == "relationship_binding":
            rb_by_link[gap["target_id"]].append(gap)
        elif gap.get("kind") == "physical_relationship":
            for lid in gap["basis"].get("link_type_ids", ()):
                pr_by_link[lid].append(gap)
            from_ds = gap["basis"].get("datasets", {}).get("from")
            if from_ds and from_ds.get("id") is not None:
                pr_by_from_ds[from_ds["id"]].append(gap)

    # Pre-check which inherited links are already bound on concrete children of a virtual parent.
    inherited_bound_links: set[UUID] = set()
    for mapping in draft.mappings:
        inherited_bound_links.update(mapping.inherited_link_bindings)

    ds_col_cache: dict[UUID, tuple[list[str], dict[str, ValueKind | None], dict[str, str]]] = {}

    def get_ds_cols(ds_id: UUID):
        if ds_id not in ds_col_cache:
            ds_col_cache[ds_id] = dataset_columns(index.datasets.get(ds_id), table_meta.get(ds_id))
        return ds_col_cache[ds_id]

    for link in draft.link_types:
        if link.data_join is not None:
            continue
        source_obj = index.objects.get(link.source_type_id)
        target_obj = index.objects.get(link.target_type_id)
        if source_obj is None or target_obj is None:
            continue
        source_binding = resolve_binding(draft, link.source_type_id)
        target_binding = resolve_binding(draft, link.target_type_id)
        if not source_binding.mappings and link.id in inherited_bound_links:
            continue
        # Document-only links (neither endpoint has a table mapping and no import gap)
        # intentionally have no physical data_join and are not review gaps.
        if (
            not source_binding.mappings
            and not target_binding.mappings
            and not rb_by_link.get(link.id)
            and not pr_by_link.get(link.id)
        ):
            continue

        source_keys_raw, _ = endpoint_key_candidates(draft, index, link.source_type_id, table_meta)
        target_keys_raw, _ = endpoint_key_candidates(draft, index, link.target_type_id, table_meta)
        source_keys = [k for k in _dedupe_equivalent_keys(source_keys_raw) if not k.ddl_pk_incomplete]
        target_keys = [k for k in _dedupe_equivalent_keys(target_keys_raw) if not k.ddl_pk_incomplete]

        missing: list[str] = []
        if not source_keys:
            missing.append(f"源对象 {source_obj.name} 缺少可用的主来源逻辑键、唯一属性或完整标识")
        if not target_keys:
            missing.append(f"目标对象 {target_obj.name} 缺少可用的主来源逻辑键、唯一属性或完整标识")

        ranked_candidates: list[tuple[int, dict[str, Any]]] = []
        seen_sigs: set[tuple[Any, ...]] = set()

        def add_candidate(
            priority: int,
            dataset_id: UUID,
            src_cols: list[str],
            tgt_cols: list[str],
            sk: EndpointKeyCandidate,
            tk: EndpointKeyCandidate,
            basis: dict[str, Any],
            *,
            _link: LinkType = link,
            _seen_sigs: set[tuple[Any, ...]] = seen_sigs,
            _ranked: list[tuple[int, dict[str, Any]]] = ranked_candidates,
        ) -> None:
            valid = _validate_submittable_candidate(
                draft,
                index,
                _link,
                table_meta,
                dataset_id=dataset_id,
                source_columns=src_cols,
                target_columns=tgt_cols,
                source_key=sk,
                target_key=tk,
            )
            if valid is None:
                return
            sig = (
                str(dataset_id),
                tuple(src_cols),
                tuple(tgt_cols),
                repr(sk.key_spec),
                repr(tk.key_spec),
            )
            if sig in _seen_sigs:
                return
            _seen_sigs.add(sig)
            _ranked.append((priority, {**valid, "basis": basis}))

        if source_keys and target_keys:
            # Priority 0: Complete import column pairs from adapters/ossie/review.py.
            import_matched = False
            for rb in rb_by_link.get(link.id, ()):
                rb_datasets = rb["basis"].get("datasets", {})
                rb_from = rb_datasets.get("from")
                rb_to = rb_datasets.get("to")
                if rb_from and rb_from.get("id") is not None:
                    map_ds_id: UUID = rb_from["id"]
                    _, map_kinds, _ = get_ds_cols(map_ds_id)
                    src_cols = rb_from.get("source_columns")
                    tgt_cols = rb_from.get("physical_columns")
                    to_cols = rb_to.get("physical_columns") if rb_to else None
                    to_ds_id = rb_to.get("id") if rb_to else None
                    if src_cols and tgt_cols:
                        sk = _match_endpoint_key(
                            source_keys,
                            src_cols,
                            [map_kinds.get(c) for c in src_cols],
                            allow_width1_fallback=True,
                        )
                        tk = None
                        if to_cols:
                            tk = _match_endpoint_key(
                                target_keys,
                                to_cols,
                                [map_kinds.get(c) for c in tgt_cols],
                                preferred_ds_id=to_ds_id,
                                allow_width1_fallback=True,
                            )
                        if tk is None:
                            tk = _match_endpoint_key(
                                target_keys,
                                tgt_cols,
                                [map_kinds.get(c) for c in tgt_cols],
                                preferred_ds_id=to_ds_id,
                                allow_width1_fallback=True,
                            )
                        if sk is not None and tk is not None:
                            add_candidate(
                                0,
                                map_ds_id,
                                list(src_cols),
                                list(tgt_cols),
                                sk,
                                tk,
                                {
                                    "kind": "import_declaration",
                                    "is_clue": False,
                                    "summary": "来自导入报告中的完整关系绑定列对",
                                    "source_path": rb["basis"].get("source_path"),
                                    "material_id": rb["basis"].get("material_id"),
                                },
                            )
                            import_matched = True

            for pr in pr_by_link.get(link.id, ()):
                pr_datasets = pr["basis"].get("datasets", {})
                pr_from = pr_datasets.get("from")
                pr_to = pr_datasets.get("to")
                if not (
                    pr_from
                    and pr_to
                    and pr_from.get("physical_columns")
                    and pr_to.get("physical_columns")
                ):
                    continue
                map_ds_id = pr_from["id"]
                to_ds_id = pr_to["id"]
                pr_from_cols = list(pr_from["physical_columns"])
                pr_to_cols = list(pr_to["physical_columns"])
                _, map_kinds, _ = get_ds_cols(map_ds_id)
                tk = _match_endpoint_key(
                    target_keys,
                    pr_to_cols,
                    [map_kinds.get(c) for c in pr_from_cols],
                    preferred_ds_id=to_ds_id,
                    allow_width1_fallback=False,
                )
                if tk is not None:
                    # Case A: pr_from is source's own dataset.
                    for sk in source_keys:
                        if sk.is_bound and sk.dataset_id == map_ds_id:
                            add_candidate(
                                0,
                                map_ds_id,
                                list(sk.columns),
                                pr_from_cols,
                                sk,
                                tk,
                                {
                                    "kind": "import_declaration",
                                    "is_clue": False,
                                    "summary": "来自导入物理关联与端点主来源键的完整列对",
                                    "source_path": pr["basis"].get("source_path"),
                                    "material_id": pr["basis"].get("material_id"),
                                },
                            )
                            import_matched = True
                    # Case B: third-party mapping dataset with another PR pointing to source.
                    for other_pr in pr_by_from_ds.get(map_ds_id, ()):
                        if other_pr is pr:
                            continue
                        o_from = other_pr["basis"].get("datasets", {}).get("from")
                        o_to = other_pr["basis"].get("datasets", {}).get("to")
                        if not (o_from and o_to and o_from.get("physical_columns") and o_to.get("physical_columns")):
                            continue
                        o_from_cols = list(o_from["physical_columns"])
                        o_to_cols = list(o_to["physical_columns"])
                        sk = _match_endpoint_key(
                            source_keys,
                            o_to_cols,
                            [map_kinds.get(c) for c in o_from_cols],
                            preferred_ds_id=o_to["id"],
                            allow_width1_fallback=False,
                        )
                        if sk is not None:
                            add_candidate(
                                0,
                                map_ds_id,
                                o_from_cols,
                                pr_from_cols,
                                sk,
                                tk,
                                {
                                    "kind": "import_declaration",
                                    "is_clue": False,
                                    "summary": "来自导入中同一映射数据集指向两端的完整物理关联列对",
                                    "source_path": pr["basis"].get("source_path"),
                                    "material_id": pr["basis"].get("material_id"),
                                },
                            )
                            import_matched = True

            if rb_by_link.get(link.id) and not import_matched:
                missing.append("导入关系绑定未提供可直接提交的完整物理列对（可能依赖派生表达式或外部映射表）")

            # Priority 1: Synced DDL foreign keys (all sessions).
            for ds in draft.datasets:
                fks = fks_by_ds.get(ds.id, ())
                if not fks:
                    continue
                _, ds_kinds, _ = get_ds_cols(ds.id)
                # Case 1a: ds is source's dataset and has FK -> target's dataset.
                src_keys_on_ds = [sk for sk in source_keys if sk.is_bound and sk.dataset_id == ds.id]
                for fk_cols, ref_ds_id, ref_cols, fk_raw in fks:
                    tk = _match_endpoint_key(
                        target_keys,
                        ref_cols,
                        [ds_kinds.get(c) for c in fk_cols],
                        preferred_ds_id=ref_ds_id,
                        allow_width1_fallback=False,
                    )
                    if tk is None:
                        continue
                    for sk in src_keys_on_ds:
                        add_candidate(
                            1,
                            ds.id,
                            list(sk.columns),
                            list(fk_cols),
                            sk,
                            tk,
                            {
                                "kind": "synced_foreign_key",
                                "is_clue": False,
                                "summary": f"来自同步表 {ds.table_name} 的外键 {fk_cols} → {ref_cols}",
                                "foreign_key": fk_raw,
                            },
                        )
                    # Case 1b: ds is a third-party dataset with FK1 -> source and FK2 -> target.
                    for fk1_cols, ref1_ds_id, ref1_cols, fk1_raw in fks:
                        if fk1_raw is fk_raw and link.source_type_id == link.target_type_id:
                            continue
                        sk = _match_endpoint_key(
                            source_keys,
                            ref1_cols,
                            [ds_kinds.get(c) for c in fk1_cols],
                            preferred_ds_id=ref1_ds_id,
                            allow_width1_fallback=False,
                        )
                        if sk is not None:
                            add_candidate(
                                1,
                                ds.id,
                                list(fk1_cols),
                                list(fk_cols),
                                sk,
                                tk,
                                {
                                    "kind": "synced_foreign_key",
                                    "is_clue": False,
                                    "summary": f"来自同步映射表 {ds.table_name} 指向两端的外键 {fk1_cols} / {fk_cols}",
                                    "foreign_keys": [fk1_raw, fk_raw],
                                },
                            )

            # Priority 2: Draft bindings (explicitly bound columns on source's main dataset or shared table).
            if link.multiplicity != Multiplicity.MANY_TO_MANY and source_binding.main is not None:
                src_main_ds = source_binding.main.dataset_id
                bound_cols_on_main = {
                    fb.column
                    for fb in source_binding.fields.values()
                    if isinstance(fb, ColumnBinding) and fb.source_id == source_binding.main.id
                }
                for sk in source_keys:
                    if not (sk.is_bound and sk.dataset_id == src_main_ds):
                        continue
                    for tk in target_keys:
                        if not tk.is_bound:
                            continue
                        if tk.dataset_id == src_main_ds and link.source_type_id != link.target_type_id:
                            add_candidate(
                                2,
                                src_main_ds,
                                list(sk.columns),
                                list(tk.columns),
                                sk,
                                tk,
                                {
                                    "kind": "draft_binding",
                                    "is_clue": False,
                                    "summary": "两端对象在草稿中共享同一物理数据集，按各自端点键连接",
                                },
                            )
                        elif set(tk.columns) <= bound_cols_on_main and (
                            link.source_type_id != link.target_type_id or tk.columns != sk.columns
                        ):
                            add_candidate(
                                2,
                                src_main_ds,
                                list(sk.columns),
                                list(tk.columns),
                                sk,
                                tk,
                                {
                                    "kind": "draft_binding",
                                    "is_clue": False,
                                    "summary": f"源对象草稿映射已绑定与目标端点键同名的列 {list(tk.columns)}",
                                },
                            )

            # Priority 3: Column-name overlap clue (explicitly marked is_clue=True).
            # Prefer source's main dataset first, then other registered datasets (e.g. join/fact tables).
            src_main_id = source_binding.main.dataset_id if source_binding.main else None
            ordered_datasets = sorted(
                draft.datasets,
                key=lambda d: (0 if d.id == src_main_id else 1, d.name),
            )
            for ds in ordered_datasets:
                ds_col_order, _, _ = get_ds_cols(ds.id)
                if not ds_col_order:
                    continue
                ds_col_set = set(ds_col_order)
                for sk in source_keys:
                    if not sk.is_bound or not (set(sk.columns) <= ds_col_set):
                        continue
                    for tk in target_keys:
                        if not tk.is_bound or not (set(tk.columns) <= ds_col_set):
                            continue
                        if link.source_type_id == link.target_type_id and sk.columns == tk.columns:
                            continue
                        # Avoid proposing the target's own dimension table as mapping_table for many_to_one
                        # unless it is also source's dataset.
                        if (
                            link.multiplicity == Multiplicity.MANY_TO_ONE
                            and tk.dataset_id == ds.id
                            and sk.dataset_id != ds.id
                        ):
                            continue
                        add_candidate(
                            3,
                            ds.id,
                            list(sk.columns),
                            list(tk.columns),
                            sk,
                            tk,
                            {
                                "kind": "column_name_clue",
                                "is_clue": True,
                                "summary": f"仅按列名重合线索（数据集 {ds.name} 同时含 {list(sk.columns)} 与 {list(tk.columns)}），请核对语义后提交",
                            },
                        )

            # Priority 4: Column comment clue on source's main dataset (explicitly marked is_clue=True).
            if (
                not ranked_candidates
                and source_binding.main is not None
                and link.multiplicity != Multiplicity.MANY_TO_MANY
            ):
                src_main_id = source_binding.main.dataset_id
                ds_col_order, ds_kinds, ds_comments = get_ds_cols(src_main_id)
                width1_target_keys = [tk for tk in target_keys if tk.width == 1]
                src_keys_on_main = [sk for sk in source_keys if sk.is_bound and sk.dataset_id == src_main_id]
                target_terms = [
                    t.casefold()
                    for t in (target_obj.display_name, target_obj.name)
                    if t and len(t.strip()) >= 2
                ]
                if len(width1_target_keys) == 1 and src_keys_on_main and target_terms:
                    tk = width1_target_keys[0]
                    sk = src_keys_on_main[0]
                    for col in ds_col_order:
                        if col in sk.columns:
                            continue
                        comment = ds_comments.get(col) or ""
                        if comment and any(term in comment.casefold() for term in target_terms):
                            add_candidate(
                                4,
                                src_main_id,
                                list(sk.columns),
                                [col],
                                sk,
                                tk,
                                {
                                    "kind": "comment_clue",
                                    "is_clue": True,
                                    "summary": f"仅按列注释线索（{col}：{comment[:80]}）指向目标对象 {target_obj.display_name or target_obj.name}，请核对后提交",
                                },
                            )

        ranked_candidates.sort(key=lambda pair: pair[0])
        candidates = [cand for _, cand in ranked_candidates[:_MAX_JOIN_CANDIDATES_PER_LINK]]
        if not candidates and not missing:
            missing.append("已登记数据集中未找到同时匹配两端键列的导入依据、外键或同名列线索")

        link_label = link.display_name or link.name
        yield {
            "kind": "link_join_candidate",
            "target_kind": "link_type",
            "target_id": link.id,
            "message": (
                f"关系 {link_label} 未配置物理连接（data_join）；已整理 {len(candidates)} 个可提交候选"
                if candidates
                else f"关系 {link_label} 未配置物理连接（data_join），当前依据不足，请核对缺项"
            ),
            "candidates": candidates,
            "missing": missing,
            "basis": {
                "link_type_id": link.id,
                "link_name": link.name,
                "source_type_id": link.source_type_id,
                "target_type_id": link.target_type_id,
                "multiplicity": link.multiplicity.value,
                "source_keys": [k.to_candidate_dict() for k in source_keys[:5]],
                "target_keys": [k.to_candidate_dict() for k in target_keys[:5]],
            },
        }


def review_items(
    db: Session,
    workspace_id: str,
    session_id: str,
    draft: CoreDraft,
    tables: list[dict],
) -> list[dict]:
    import_gaps = list(session_import_review_items(db, workspace_id, session_id, draft))
    return [
        *_link_join_candidates(draft, tables, import_gaps),
        *import_gaps,
        *_snapshot_candidates(draft, tables),
    ]
