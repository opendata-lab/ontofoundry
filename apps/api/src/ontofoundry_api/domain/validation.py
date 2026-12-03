"""Pure core-1 graph validation, separate from execution and readiness."""

from __future__ import annotations

import math
import re
import unicodedata
from datetime import date, datetime
from difflib import get_close_matches
from typing import Any
from uuid import UUID

from ontofoundry_api.domain.bindings import resolve_binding
from ontofoundry_api.domain.core import (
    COLLECTIONS,
    NUMERIC_KINDS,
    AddLinkEffect,
    Aggregation,
    BindingMode,
    ColumnBinding,
    CoreDraft,
    DataJoin,
    DataMapping,
    DerivedExpression,
    DirectJoin,
    ExpressionBinding,
    ExpressionMetric,
    MappingKey,
    Multiplicity,
    Operator,
    RatioMetric,
    RemoveLinkEffect,
    RuleKind,
    RuleOwnerKind,
    SetPropertyEffect,
    SimpleMetric,
    ValueKind,
)
from ontofoundry_api.domain.expressions import (
    require_condition,
    resolve_derived_expression,
    resolve_field_expression,
    resolve_metric_expression,
    resolve_path,
    resolve_rule_expression,
)
from ontofoundry_api.domain.graph import DraftIndex, draft_index


class GraphValidationError(ValueError):
    """Domain error; HTTP/service translation belongs at the caller boundary."""

    def __init__(
        self,
        message: str,
        *,
        path: str = "",
        code: str = "invalid_core_graph",
        target_ids: list[str] | None = None,
        fix: str | None = None,
        candidates: list[Any] | None = None,
        errors: list[dict[str, Any]] | None = None,
    ):
        self.code = code
        self.path = path
        self.target_ids = list(target_ids or [])
        self.fix = fix
        self.candidates = list(candidates[:10]) if candidates else None
        self.errors = list(errors) if errors else None
        super().__init__(f"{path}: {message}" if path else message)


def _rank_names(needle: str | None, options: list[str], limit: int = 10) -> list[str]:
    unique = list(dict.fromkeys(opt for opt in options if opt))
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
    by_low: dict[str, list[str]] = {}
    for item in unique:
        by_low.setdefault(item.casefold(), []).append(item)
    for close in get_close_matches(folded, list(by_low), n=limit, cutoff=0.4):
        for item in by_low[close]:
            add(item)
    for item in unique:
        if len(ranked) >= limit:
            break
        add(item)
    return ranked[:limit]


def _require(
    ok: bool,
    message: str,
    *target_ids: object,
    path: str = "",
    code: str = "invalid_core_graph",
    fix: str | None = None,
    candidates: list[Any] | None = None,
) -> None:
    if not ok:
        raise GraphValidationError(
            message,
            path=path,
            code=code,
            target_ids=[str(i) for i in target_ids if i is not None],
            fix=fix,
            candidates=candidates,
        )


def physical_value_kind(physical_type: str | None) -> ValueKind | None:
    """Classify registered metadata without consulting bindings or a database."""
    name = re.split(r"[\s(]", (physical_type or "").strip().lower())[0]
    if name in {"boolean", "bool"}:
        return ValueKind.BOOLEAN
    if name in {
        "tinyint",
        "smallint",
        "mediumint",
        "int",
        "integer",
        "bigint",
        "int2",
        "int4",
        "int8",
        "largeint",
        "year",  # MySQL YEAR is a four-digit integer
    }:
        return ValueKind.INTEGER
    if name in {"decimal", "decimalv2", "decimalv3", "numeric", "number", "money"}:
        return ValueKind.DECIMAL
    if name in {"float", "double", "real", "float4", "float8"}:
        return ValueKind.FLOAT
    if name in {"date", "datev2"}:
        return ValueKind.DATE
    if name in {"datetime", "datetime2", "datetimev2", "timestamp", "timestamptz"}:
        return ValueKind.DATETIME
    if name in {
        "char",
        "varchar",
        "nvarchar",
        "nchar",
        "text",
        "tinytext",
        "mediumtext",
        "longtext",
        # MySQL ENUM/SET values arrive as strings.
        "enum",
        "set",
        "string",
        "uuid",
        "character",
    }:
        return ValueKind.STRING
    return None


def _column(index: DraftIndex, dataset_id: UUID, name: str, *, path: str = "") -> ValueKind | None:
    dataset = index.datasets.get(dataset_id)
    _require(
        dataset is not None,
        "引用的数据集不存在",
        path=path,
        code="dataset_not_found",
        fix="请确认 dataset_id 引用了当前草稿或本批新建的数据集",
    )
    if not dataset.columns:
        return None
    column = next((column for column in dataset.columns if column.name == name), None)
    if column is None:
        cands = _rank_names(name, [c.name for c in dataset.columns], limit=10)
        raise GraphValidationError(
            f"数据集 {dataset.name} 不存在列 {name}",
            path=path,
            code="column_not_found",
            fix=f"请改用数据集 {dataset.name} 中的实际列名",
            candidates=cands,
        )
    return physical_value_kind(column.physical_type)


def check_scalar(value, kind: ValueKind | None) -> bool:
    if value is None or kind is None:
        return True
    if kind == ValueKind.STRING:
        return isinstance(value, str)
    if kind == ValueKind.BOOLEAN:
        return isinstance(value, bool)
    if kind == ValueKind.INTEGER:
        return type(value) is int
    if kind in {ValueKind.DECIMAL, ValueKind.FLOAT}:
        return type(value) in {int, float} and math.isfinite(value)
    if not isinstance(value, str):
        return False
    try:
        if kind == ValueKind.DATE:
            return bool(re.fullmatch(r"\d{4}-\d{2}-\d{2}", value)) and bool(
                date.fromisoformat(value)
            )
        datetime.fromisoformat(value)
        return "T" in value or " " in value
    except ValueError:
        return False


def _condition(operator, values, kind, *, path: str = ""):
    val_path = f"{path}/values" if path else ""
    op_path = f"{path}/operator" if path else ""
    _require(
        all(check_scalar(value, kind) for value in values),
        "条件值与列或属性类型不匹配",
        path=val_path,
        code="condition_value_type_mismatch",
        fix=f"请传入与列类型（{kind.value if kind else '未知'}）匹配的标量值",
    )
    if operator in {Operator.GT, Operator.GE, Operator.LT, Operator.LE, Operator.BETWEEN}:
        _require(
            kind != ValueKind.BOOLEAN,
            "布尔值不能使用大小比较",
            path=op_path,
            code="boolean_comparison_invalid",
            fix="布尔列请改用 eq、ne、is_null 或 not_null",
            candidates=["eq", "ne", "is_null", "not_null"],
        )
        _require(
            all(value is not None for value in values),
            "大小比较不能包含 null",
            path=val_path,
            code="null_comparison_invalid",
            fix="判空请改用 is_null 或 not_null，并传空数组 values: []",
        )


def metric_value_kind(
    draft: CoreDraft, metric, index: DraftIndex | None = None
) -> ValueKind | None:
    index = index or draft_index(draft)
    if isinstance(metric, RatioMetric):
        return ValueKind.DECIMAL
    if isinstance(metric, ExpressionMetric):
        return metric.value_kind
    if metric.aggregation in {Aggregation.COUNT, Aggregation.COUNT_DISTINCT}:
        return ValueKind.INTEGER
    if metric.aggregation in {Aggregation.AVG, Aggregation.MEDIAN}:
        return ValueKind.DECIMAL
    if metric.measure is None:
        return None
    return _column(index, metric.dataset_id, metric.measure.column)


def _names(items, label, *, technical=True):
    seen: dict[str, list[str]] = {}
    for item in items:
        key = (
            item.name.casefold()
            if technical
            else unicodedata.normalize("NFKC", item.name).strip()
        )
        seen.setdefault(key, []).append(str(item.id))
    dups = [tid for ids in seen.values() if len(ids) > 1 for tid in ids]
    _require(
        not dups,
        f"{label}英文标识重复（含继承）" if technical else f"{label}名称重复",
        *dups,
    )


def _unique_key(index: DraftIndex, type_id: UUID, ids: list[UUID]) -> bool:
    properties = {p.id: p for p in index.effective_properties(type_id)}
    if len(set(ids)) != len(ids) or any(pid not in properties for pid in ids):
        return False
    return (len(ids) == 1 and properties[ids[0]].unique) or (
        bool(ids) and set(ids) == {p.id for p in index.identifier(type_id)}
    )


def _unique_property_candidates(index: DraftIndex, type_id: UUID) -> list[dict[str, Any]]:
    if type_id not in index.objects:
        return []
    out: list[dict[str, Any]] = []
    seen: set[frozenset[UUID]] = set()
    for p in index.effective_properties(type_id):
        if p.unique:
            pset = frozenset({p.id})
            if pset not in seen:
                seen.add(pset)
                out.append({"property_ids": [str(p.id)], "properties": [p.name]})
    ident = index.identifier(type_id)
    if ident:
        pset = frozenset(p.id for p in ident)
        if pset not in seen:
            out.append({"property_ids": [str(p.id) for p in ident], "properties": [p.name for p in ident]})
    return out[:10]


def _join(draft, index, link, join: DataJoin, *, source_type_id=None, path_prefix: str = "data_join"):
    source_type_id = source_type_id or link.source_type_id
    if isinstance(join, DirectJoin):
        _require(
            link.multiplicity != Multiplicity.MANY_TO_MANY,
            "多对多关系必须使用映射表",
            path=path_prefix,
            code="many_to_many_requires_mapping_table",
            fix="多对多关系请改用 mapping_table，提供关系映射数据集 dataset_id 以及 source_columns 和 target_columns",
        )
        for side, type_id, ids in [
            ("source_property_ids", source_type_id, join.source_property_ids),
            ("target_property_ids", link.target_type_id, join.target_property_ids),
        ]:
            side_path = f"{path_prefix}/{side}"
            _require(
                len(set(ids)) == len(ids),
                "关联属性组不能重复",
                path=side_path,
                code="duplicate_property_ids",
                fix=f"请去除 {side} 中的重复属性 UUID",
            )
            valid_props = index.effective_properties(type_id)
            valid_ids = {p.id for p in valid_props}
            _require(
                set(ids) <= valid_ids,
                "关联引用了无效属性",
                path=side_path,
                code="invalid_property_ref",
                fix="请仅引用该端点对象的有效属性 UUID",
                candidates=[{"id": str(p.id), "name": p.name} for p in valid_props[:10]],
            )
            fields = resolve_binding(draft, type_id).fields
            for pid in ids:
                _require(
                    not isinstance(
                        fields.get(index.properties[pid].name), ExpressionBinding
                    ),
                    "计算表达式不能作为关联键",
                    path=side_path,
                    code="expression_binding_not_joinable",
                    fix="请改用直接绑定物理列的属性，或改用 mapping_table 通过物理列连接",
                )
        _require(
            _unique_key(index, link.target_type_id, join.target_property_ids),
            "直接关联目标必须是唯一属性或完整标识",
            path=f"{path_prefix}/target_property_ids",
            code="target_key_not_unique",
            fix="请将 target_property_ids 改为目标对象的单个 unique 属性或完整标识属性组",
            candidates=_unique_property_candidates(index, link.target_type_id),
        )
        if link.multiplicity == Multiplicity.ONE_TO_ONE:
            _require(
                _unique_key(index, source_type_id, join.source_property_ids),
                "一对一关系源端必须是唯一属性或完整标识",
                path=f"{path_prefix}/source_property_ids",
                code="source_key_not_unique",
                fix="一对一关系的 source_property_ids 也必须是源对象的单个 unique 属性或完整标识属性组",
                candidates=_unique_property_candidates(index, source_type_id),
            )
    else:
        _require(
            join.dataset_id in index.datasets,
            "关联映射表数据集不存在",
            path=f"{path_prefix}/dataset_id",
            code="dataset_not_found",
            fix="请传入当前草稿或本批新建的有效数据集 UUID",
        )
        for side, type_id, columns, key in [
            ("source", source_type_id, join.source_columns, join.source_key),
            ("target", link.target_type_id, join.target_columns, join.target_key),
        ]:
            cols_path = f"{path_prefix}/{side}_columns"
            key_path = f"{path_prefix}/{side}_key"
            _require(
                len(set(columns)) == len(columns),
                "映射表键列不能重复",
                path=cols_path,
                code="duplicate_columns",
                fix=f"请去除 {side}_columns 中的重复列名",
            )
            for idx, column in enumerate(columns):
                _column(
                    index,
                    join.dataset_id,
                    column,
                    path=f"{cols_path}/{idx}" if len(columns) > 1 else cols_path,
                )
            if isinstance(key, MappingKey):
                main = resolve_binding(draft, type_id).main
                if main and main.key_columns:
                    _require(
                        len(columns) == len(main.key_columns),
                        "映射表列数与来源逻辑键宽不符",
                        path=cols_path,
                        code="key_width_mismatch",
                        fix=f"该端主来源逻辑键为 {list(main.key_columns)}（共 {len(main.key_columns)} 列），请按相同列数与顺序提供 {side}_columns",
                        candidates=[{"key": {"kind": "mapping_key"}, "columns": list(main.key_columns)}],
                    )
            else:
                _require(
                    _unique_key(index, type_id, key.property_ids),
                    "映射表端点必须引用唯一属性或完整标识",
                    path=key_path,
                    code=f"{side}_key_not_unique",
                    fix=f"请将 {side}_key.property_ids 改为该端对象的唯一属性或完整标识，或改用 mapping_key（可省略由平台推断）",
                    candidates=_unique_property_candidates(index, type_id),
                )
                fields = resolve_binding(draft, type_id).fields
                _require(
                    all(
                        not isinstance(
                            fields.get(index.properties[pid].name),
                            ExpressionBinding,
                        )
                        for pid in key.property_ids
                    ),
                    "计算表达式不能作为关联键",
                    path=key_path,
                    code="expression_binding_not_joinable",
                    fix="请改用直接绑定物理列的唯一属性或 mapping_key",
                )


class _Problems:
    """Collect independent per-element errors so one check reports them all."""

    LIMIT = 20

    def __init__(self) -> None:
        self.found: list[str] = []
        self.target_ids: list[str] = []
        self.entries: list[dict[str, Any]] = []

    def check(self, label: str, check, *args, target_id=None, **kwargs) -> None:
        try:
            check(*args, **kwargs)
        except GraphValidationError as exc:
            msg = f"{label}：{exc}"
            self.found.append(msg)
            tids = list(exc.target_ids)
            if target_id is not None and str(target_id) not in tids:
                tids.insert(0, str(target_id))
            if target_id is not None:
                self.target_ids.append(str(target_id))
            entry: dict[str, Any] = {
                "path": exc.path,
                "code": exc.code if exc.code != "invalid_core_graph" else "validation_failed",
                "message": msg,
                "target_ids": tids,
            }
            if exc.fix:
                entry["fix"] = exc.fix
            if exc.candidates:
                entry["candidates"] = exc.candidates[:10]
            self.entries.append(entry)
        except ValueError as exc:
            msg = f"{label}：{exc}"
            self.found.append(msg)
            tids = [str(target_id)] if target_id is not None else []
            if target_id is not None:
                self.target_ids.append(str(target_id))
            self.entries.append(
                {
                    "path": "",
                    "code": "validation_failed",
                    "message": msg,
                    "target_ids": tids,
                }
            )

    def raise_any(self) -> None:
        if self.found:
            shown = self.found[: self.LIMIT]
            more = len(self.found) - len(shown)
            raise GraphValidationError(
                "；".join(shown) + (f"；另有 {more} 处" if more else ""),
                target_ids=self.target_ids[: self.LIMIT],
                errors=self.entries[: self.LIMIT],
            )


def _mappings(draft: CoreDraft, index: DraftIndex, problems: _Problems):
    by_type: dict[UUID, DataMapping] = {}
    for mapping in draft.mappings:
        _require(mapping.type_id in index.objects, "映射对象不存在", mapping.id, mapping.type_id)
        _require(mapping.type_id not in by_type, "每个对象只能有一个映射", mapping.id)
        by_type[mapping.type_id] = mapping
    for mapping in draft.mappings:
        obj = index.objects[mapping.type_id]
        problems.check(
            f"对象 {obj.name} 的映射", _mapping, draft, index, by_type, mapping, obj,
            target_id=mapping.id,
        )


def _mapping(draft, index, by_type, mapping, obj):
    bound_ancestors = [oid for oid in index.ancestors(obj.id) if oid in by_type]
    if bound_ancestors:
        _require(
            mapping.binding_mode == BindingMode.SHARED_PARENT,
            "父对象有绑定时子对象只能共用父绑定",
        )
    else:
        _require(
            mapping.binding_mode == BindingMode.INDEPENDENT,
            "共用父绑定必须有已绑定祖先",
        )
    parent_binding = resolve_binding(draft, obj.extends) if obj.extends else None
    if parent_binding and parent_binding.mappings:
        _require(
            not ({s.id for s in mapping.sources} & parent_binding.sources.keys()),
            "本地来源 id 不能遮蔽祖先来源",
        )
    effective = resolve_binding(draft, obj.id)
    main = effective.main
    for src_idx, source in enumerate(mapping.sources):
        _require(
            source.dataset_id in index.datasets,
            "映射来源数据集不存在",
            path=f"sources/{src_idx}/dataset_id",
            code="dataset_not_found",
            fix="请传入当前草稿或本批新建的有效数据集 UUID",
        )
        _require(
            len(source.key_columns) == len(set(source.key_columns)),
            "来源逻辑键不能有重复列",
            path=f"sources/{src_idx}/key_columns",
            code="duplicate_columns",
            fix="请去除 key_columns 中的重复列名",
        )
        for col_idx, column in enumerate(source.key_columns):
            _column(
                index,
                source.dataset_id,
                column,
                path=f"sources/{src_idx}/key_columns/{col_idx}"
                if len(source.key_columns) > 1
                else f"sources/{src_idx}/key_columns",
            )
        if main and main.key_columns and source.key_columns:
            _require(
                len(main.key_columns) == len(source.key_columns),
                "附来源逻辑键宽必须与主来源一致",
                path=f"sources/{src_idx}/key_columns",
                code="key_width_mismatch",
                fix=f"主来源逻辑键宽为 {len(main.key_columns)}（{list(main.key_columns)}），请提供相同列数",
            )
    props = {p.name: p for p in index.effective_properties(obj.id)}
    for name, binding in mapping.fields.items():
        if name not in props:
            raise GraphValidationError(
                f"映射引用了无效属性 {name}",
                path=f"fields/{name}",
                code="property_not_found",
                fix=f"请改用对象 {obj.name} 的实际属性英文标识",
                candidates=_rank_names(name, list(props), limit=10),
            )
        if bound_ancestors:
            _require(
                props[name].owner_type_id == obj.id,
                "不能覆盖有绑定祖先的继承属性",
                path=f"fields/{name}",
            )
        if isinstance(binding, ColumnBinding):
            source = effective.sources.get(binding.source_id)
            _require(
                source is not None,
                "属性绑定来源不存在",
                path=f"fields/{name}/source_id",
                code="source_not_found",
                fix="请改用本映射或祖先映射中声明的来源 id",
                candidates=list(effective.sources)[:10],
            )
            _column(index, source.dataset_id, binding.column, path=f"fields/{name}/column")
        else:
            resolve_field_expression(draft, mapping, binding.expression)
    for link_id, join in mapping.inherited_link_bindings.items():
        link = index.links.get(link_id)
        _require(
            not bound_ancestors and obj.extends is not None,
            "只有虚拟父的具体子对象能绑定继承关系",
            path=f"inherited_link_bindings/{link_id}",
        )
        _require(
            link is not None and link.source_type_id in index.ancestors(obj.id),
            "只能绑定从虚拟祖先继承的关系",
            path=f"inherited_link_bindings/{link_id}",
        )
        _join(
            draft,
            index,
            link,
            join,
            source_type_id=obj.id,
            path_prefix=f"inherited_link_bindings/{link_id}",
        )


def _value_types(draft: CoreDraft, index: DraftIndex) -> None:
    from ontofoundry_api.domain.value_types import RESERVED_NAMES

    _names(draft.value_types, "值类型")
    _names([*draft.object_types, *draft.value_types], "实体类型与值类型共享英文标识")
    for value_type in draft.value_types:
        _require(
            value_type.name.casefold() not in RESERVED_NAMES,
            f"值类型英文标识不能使用内置类型名：{value_type.name}",
            value_type.id,
        )
    for prop in draft.properties:
        if prop.value_type_id is None:
            continue
        value_type = index.value_types.get(prop.value_type_id)
        _require(
            value_type is not None,
            f"属性 {prop.name} 引用的值类型不存在，请先改绑或一并保留值类型",
            prop.id,
            prop.value_type_id,
        )
        _require(
            prop.value_kind == value_type.value_kind,
            f"属性 {prop.name} 的基础类型须与值类型 {value_type.name} 一致（{value_type.value_kind}）",
            prop.id,
            value_type.id,
        )
    for rule in draft.rules:
        if rule.owner_kind == RuleOwnerKind.VALUE_TYPE:
            _require(rule.owner_id in index.value_types, "规则归属的值类型不存在", rule.id, rule.owner_id)


def _rule(draft, rule):
    resolved = resolve_rule_expression(draft, rule)
    if rule.rule_kind == RuleKind.CONSTRAINT:
        require_condition(resolved)


def _derived(draft, index, obj):
    for branch in obj.derived_by:
        if isinstance(branch, DerivedExpression):
            require_condition(resolve_derived_expression(draft, obj.extends, branch.expression))
            continue
        for condition in branch.conditions:
            resolve_path(
                index,
                obj.extends,
                [(s.link_type_id, s.direction) for s in condition.path.links],
                condition.path.property_id,
            )
            _condition(
                condition.operator,
                condition.values,
                index.properties[condition.path.property_id].value_kind,
            )


def _dataset(index, dataset):
    if dataset.snapshot_date_column:
        kind = _column(index, dataset.id, dataset.snapshot_date_column, path="snapshot_date_column")
        _require(
            kind is None
            or kind
            in {
                ValueKind.DATE,
                ValueKind.DATETIME,
                ValueKind.STRING,
                ValueKind.INTEGER,
            },
            "快照日期列必须是日期类，或可按日期排序的文本/整数列",
            path="snapshot_date_column",
            code="invalid_snapshot_column",
            fix="请改用 DATE/DATETIME 或按日期排序的文本/整数列",
        )


def _metric(draft, index, metrics, metric):
    if isinstance(metric, RatioMetric):
        components = [
            metrics.get(metric.numerator_id),
            metrics.get(metric.denominator_id),
        ]
        _require(
            all(isinstance(m, SimpleMetric) for m in components),
            "比率分量必须是 simple 指标",
            code="invalid_ratio_component",
            fix="请确保 numerator_id 和 denominator_id 均指向 kind='simple' 的数值型指标",
        )
        _require(
            components[0].dataset_id == components[1].dataset_id,
            "比率分量必须属于同一数据集",
            code="ratio_dataset_mismatch",
            fix="请确保分子与分母指向同一 dataset_id；跨表指标请先建表达式数据集",
        )
        _require(
            all(
                metric_value_kind(draft, m, index) in {*NUMERIC_KINDS, None}
                for m in components
            ),
            "比率分量必须是数值型",
            code="invalid_ratio_component",
            fix="请改用返回数值类型（integer/decimal/float）的 simple 指标",
        )
        return
    _require(
        metric.dataset_id in index.datasets,
        "指标数据集不存在",
        path="dataset_id",
        code="dataset_not_found",
        fix="请传入当前草稿或本批新建的有效数据集 UUID",
    )
    if metric.time_field:
        kind = _column(index, metric.dataset_id, metric.time_field.column, path="time_field/column")
        ds = index.datasets.get(metric.dataset_id)
        date_cols = [
            c.name
            for c in ((ds.columns if ds else None) or [])
            if physical_value_kind(c.physical_type) in {ValueKind.DATE, ValueKind.DATETIME}
        ][:10]
        _require(
            kind is None or kind in {ValueKind.DATE, ValueKind.DATETIME},
            "指标时间字段必须是日期类",
            path="time_field/column",
            code="invalid_time_field",
            fix="请改用数据集中的 DATE/DATETIME 列，或省略 time_field",
            candidates=date_cols or None,
        )
    if isinstance(metric, ExpressionMetric):
        resolve_metric_expression(draft, metric)
    else:
        if metric.measure:
            kind = _column(index, metric.dataset_id, metric.measure.column, path="measure/column")
            if metric.aggregation in {
                Aggregation.SUM,
                Aggregation.AVG,
                Aggregation.MEDIAN,
            }:
                ds = index.datasets.get(metric.dataset_id)
                num_cols = [
                    c.name
                    for c in ((ds.columns if ds else None) or [])
                    if physical_value_kind(c.physical_type) in NUMERIC_KINDS
                ][:10]
                _require(
                    kind is None or kind in NUMERIC_KINDS,
                    "该聚合要求数值列",
                    path="measure/column",
                    code="invalid_measure_column",
                    fix=f"{metric.aggregation.value} 要求数值列（integer/decimal/float），请改用数值列或更换聚合方式",
                    candidates=num_cols or None,
                )
            if metric.aggregation in {Aggregation.MIN, Aggregation.MAX}:
                _require(
                    kind != ValueKind.BOOLEAN,
                    "min/max 不接受布尔列",
                    path="measure/column",
                    code="invalid_measure_column",
                    fix="min/max 请改用数值、文本或日期列",
                )
        for idx, condition in enumerate(metric.filters):
            kind = _column(
                index,
                metric.dataset_id,
                condition.column.column,
                path=f"filters/{idx}/column/column",
            )
            _condition(condition.operator, condition.values, kind, path=f"filters/{idx}")


def _action(index: DraftIndex, action) -> None:
    if action.target_type_id is not None:
        _require(
            action.target_type_id in index.objects,
            f"动作 {action.name} 引用的目标对象不存在",
        )
    for param in action.parameters:
        if param.value_type_id is None:
            continue
        value_type = index.value_types.get(param.value_type_id)
        _require(
            value_type is not None,
            f"参数 {param.name} 引用的值类型不存在，请先改绑或一并保留值类型",
        )
        _require(
            param.value_kind == value_type.value_kind,
            f"参数 {param.name} 的基础类型须与值类型 {value_type.name} 一致（{value_type.value_kind}）",
        )
    for effect in action.effects:
        if isinstance(effect, SetPropertyEffect):
            _require(
                effect.property_id in index.properties,
                "set_property 效果引用的属性不存在或类型不符",
            )
        elif isinstance(effect, (AddLinkEffect, RemoveLinkEffect)):
            _require(
                effect.link_type_id in index.links,
                f"{effect.kind} 效果引用的关系不存在或类型不符",
            )
        else:
            _require(
                effect.object_type_id in index.objects,
                "create_object 效果引用的对象类型不存在或类型不符",
            )


def validate_core_graph(draft: CoreDraft) -> CoreDraft:
    """Raise on known invalid structure; missing physical metadata stays valid."""
    ids = [
        element.id for collection in COLLECTIONS for element in getattr(draft, collection)
    ]
    _require(len(ids) == len(set(ids)), "模型元素 UUID 重复")
    evidence_ids = [
        e.id
        for collection in COLLECTIONS
        for item in getattr(draft, collection)
        for e in getattr(item, "evidence", [])
    ]
    _require(
        len(set(ids + evidence_ids)) == len(ids) + len(evidence_ids),
        "证据 UUID 重复或与元素冲突",
    )
    # Reuse one DraftIndex and memoized bindings across this read-only validation pass,
    # then detach it so mutable drafts never retain stale cached lookups.
    had_index = getattr(draft, "_published_index", None) is not None
    index = draft_index(draft)
    if not had_index:
        object.__setattr__(draft, "_published_index", index)
    try:
        _names(draft.object_types, "对象")
        _names(draft.datasets, "数据集", technical=False)
        _names(draft.metrics, "指标")
        _names(draft.actions, "动作")
        for obj in draft.object_types:
            seen = {obj.id}
            current = obj
            while current.extends is not None:
                _require(current.extends in index.objects, "继承父对象不存在", current.id, current.extends)
                _require(current.extends not in seen, "继承关系不能成环", obj.id, current.id)
                seen.add(current.extends)
                current = index.objects[current.extends]
        _value_types(draft, index)
        for prop in draft.properties:
            _require(prop.owner_type_id in index.objects, "属性归属对象不存在", prop.id, prop.owner_type_id)
        for link in draft.link_types:
            _require(
                link.source_type_id in index.objects and link.target_type_id in index.objects,
                "关系端点不存在",
                link.id,
                link.source_type_id,
                link.target_type_id,
            )
        problems = _Problems()
        for obj in draft.object_types:
            props = index.effective_properties(obj.id)
            _names([*props, *index.outgoing_links(obj.id)], "属性与关系共享命名空间")
            if obj.title_property_id is not None:
                _require(
                    obj.title_property_id in {p.id for p in props},
                    "标题属性必须属于本对象或祖先",
                    obj.id,
                    obj.title_property_id,
                )
            identifiers = index.identifier(obj.id)
            if len(identifiers) == 1:
                _require(identifiers[0].unique, "单属性标识必须声明 unique", identifiers[0].id, obj.id)
            if obj.extends and index.identifier(obj.extends):
                _require(
                    not any(p.identifier and p.owner_type_id == obj.id for p in props),
                    "子对象不能增加已有父标识",
                    obj.id,
                )
            if obj.derived_by:
                problems.check(f"对象 {obj.name} 的派生条件", _derived, draft, index, obj, target_id=obj.id)
        rule_keys = set()
        for rule in draft.rules:
            key = (rule.owner_kind, rule.owner_id, rule.name.casefold())
            _require(key not in rule_keys, "同一归属下规则英文标识重复", rule.id)
            rule_keys.add(key)
            problems.check(f"规则 {rule.name}", _rule, draft, rule, target_id=rule.id)
        _mappings(draft, index, problems)
        for link in draft.link_types:
            if link.data_join is not None:
                problems.check(f"关系 {link.name}", _join, draft, index, link, link.data_join, target_id=link.id)
        for dataset in draft.datasets:
            problems.check(f"数据集 {dataset.name}", _dataset, index, dataset, target_id=dataset.id)
        metrics = {metric.id: metric for metric in draft.metrics}
        for metric in draft.metrics:
            problems.check(f"指标 {metric.name}", _metric, draft, index, metrics, metric, target_id=metric.id)
        for action in draft.actions:
            problems.check(f"动作 {action.name}", _action, index, action, target_id=action.id)
        problems.raise_any()
    finally:
        if not had_index:
            object.__delattr__(draft, "_published_index")
    return draft
