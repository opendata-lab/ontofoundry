"""Pure core-1 graph validation, separate from execution and readiness."""

from __future__ import annotations

import math
import re
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, Literal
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


def _require(ok: bool, message: str, *target_ids: object) -> None:
    if not ok:
        raise GraphValidationError(
            message, target_ids=[str(i) for i in target_ids if i is not None]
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


SNAPSHOT_DATE_VALUE_KINDS = frozenset(
    {ValueKind.DATE, ValueKind.DATETIME, ValueKind.STRING, ValueKind.INTEGER}
)


def is_valid_snapshot_column_type(
    physical_type: str | ValueKind | None, *, allow_unknown: bool = True
) -> bool:
    """Single source of truth for physical types allowed as snapshot_date_column."""
    kind = physical_type if isinstance(physical_type, ValueKind) else physical_value_kind(physical_type)
    return (kind is None and allow_unknown) or kind in SNAPSHOT_DATE_VALUE_KINDS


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
    """Single source of truth for declared endpoint keys: mapping_key, identifier group, unique properties."""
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


def compare_ordered_columns(
    columns: Sequence[str], expected: Sequence[str]
) -> Literal["exact", "reordered", "mismatch"]:
    """Single source of truth for ordered column-pair comparison against an endpoint key."""
    if not columns or not expected or len(columns) != len(expected):
        return "mismatch"
    if tuple(columns) == tuple(expected):
        return "exact"
    if len(columns) > 1 and len(set(columns)) == len(columns) and set(columns) == set(expected):
        return "reordered"
    return "mismatch"


def _column(index: DraftIndex, dataset_id: UUID, name: str, *, path: str = "") -> ValueKind | None:
    dataset = index.datasets.get(dataset_id)
    _require(dataset is not None, "引用的数据集不存在")
    if not dataset.columns:
        return None
    column = next((column for column in dataset.columns if column.name == name), None)
    if column is None:
        raise GraphValidationError(
            f"数据集 {dataset.name} 不存在列 {name}",
            path=path,
            code="column_not_found",
            fix=f"请改用数据集 {dataset.name} 中的实际列名",
            candidates=[c.name for c in dataset.columns[:10]],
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


def _condition(operator, values, kind):
    _require(
        all(check_scalar(value, kind) for value in values), "条件值与列或属性类型不匹配"
    )
    if operator in {Operator.GT, Operator.GE, Operator.LT, Operator.LE, Operator.BETWEEN}:
        _require(kind != ValueKind.BOOLEAN, "布尔值不能使用大小比较")
        _require(all(value is not None for value in values), "大小比较不能包含 null")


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


def _join(draft, index, link, join: DataJoin, *, source_type_id=None, path_prefix: str = "data_join"):
    source_type_id = source_type_id or link.source_type_id
    if isinstance(join, DirectJoin):
        _require(link.multiplicity != Multiplicity.MANY_TO_MANY, "多对多关系必须使用映射表")
        for type_id, ids in [
            (source_type_id, join.source_property_ids),
            (link.target_type_id, join.target_property_ids),
        ]:
            _require(len(set(ids)) == len(ids), "关联属性组不能重复")
            _require(
                set(ids) <= {p.id for p in index.effective_properties(type_id)},
                "关联引用了无效属性",
            )
            fields = resolve_binding(draft, type_id).fields
            for pid in ids:
                _require(
                    not isinstance(
                        fields.get(index.properties[pid].name), ExpressionBinding
                    ),
                    "计算表达式不能作为关联键",
                )
        _require(
            _unique_key(index, link.target_type_id, join.target_property_ids),
            "直接关联目标必须是唯一属性或完整标识",
        )
        if link.multiplicity == Multiplicity.ONE_TO_ONE:
            _require(
                _unique_key(index, source_type_id, join.source_property_ids),
                "一对一关系源端必须是唯一属性或完整标识",
            )
    else:
        _require(join.dataset_id in index.datasets, "关联映射表数据集不存在")
        for side, type_id, columns, key in [
            ("source", source_type_id, join.source_columns, join.source_key),
            ("target", link.target_type_id, join.target_columns, join.target_key),
        ]:
            _require(len(set(columns)) == len(columns), "映射表键列不能重复")
            for column in columns:
                _column(index, join.dataset_id, column)
            keys = endpoint_keys(draft, index, type_id)
            bound_cols: list[str] | None = None
            if isinstance(key, MappingKey):
                mk = next((k for k in keys if k.is_mapping_key), None)
                if mk is not None:
                    if len(columns) != len(mk.columns):
                        raise GraphValidationError(
                            "映射表列数与来源逻辑键宽不符",
                            path=f"{path_prefix}/{side}_columns",
                            code="data_join_key_width_mismatch",
                            fix=f"请将 {path_prefix}.{side}_columns 调整为与端点逻辑键等宽（{len(mk.columns)} 列：{list(mk.columns)}）",
                            candidates=[list(mk.columns)],
                        )
                    bound_cols = list(mk.columns)
            else:
                matched = next(
                    (
                        k
                        for k in keys
                        if not k.is_mapping_key
                        and len(key.property_ids) == len(k.property_ids)
                        and len(set(key.property_ids)) == len(key.property_ids)
                        and set(key.property_ids) == set(k.property_ids)
                    ),
                    None,
                )
                if matched is None:
                    cands = [k.to_candidate() for k in keys[:10]] or None
                    if _unique_key(index, type_id, key.property_ids):
                        raise GraphValidationError(
                            "计算表达式不能作为关联键",
                            path=f"{path_prefix}/{side}_key",
                            code="invalid_endpoint_key",
                            fix=f"请在 {path_prefix}.{side}_key 中改用非表达式绑定的唯一属性、完整标识或 mapping_key",
                            candidates=cands,
                        )
                    raise GraphValidationError(
                        "映射表端点必须引用唯一属性或完整标识",
                        path=f"{path_prefix}/{side}_key",
                        code="invalid_endpoint_key",
                        fix=f"请在 {path_prefix}.{side}_key 中改用端点的唯一属性、完整标识或 mapping_key",
                        candidates=cands,
                    )
                if matched.columns:
                    col_by_pid = dict(zip(matched.property_ids, matched.columns, strict=True))
                    bound_cols = [col_by_pid[pid] for pid in key.property_ids]
                else:
                    fields = resolve_binding(draft, type_id).fields
                    fbs = [fields.get(index.properties[pid].name) for pid in key.property_ids]
                    if all(isinstance(fb, ColumnBinding) for fb in fbs):
                        bound_cols = [fb.column for fb in fbs]
            if (
                source_type_id != link.target_type_id
                and link.source_type_id != link.target_type_id
                and bound_cols
                and compare_ordered_columns(columns, bound_cols) == "reordered"
            ):
                raise GraphValidationError(
                    f"映射表 {side}_columns {columns} 与端点键绑定列序不一致，期望顺序为 {bound_cols}",
                    path=f"{path_prefix}/{side}_columns",
                    code="data_join_key_order_mismatch",
                    fix=f"请将 {path_prefix}.{side}_columns 调整为与端点键一致的顺序：{bound_cols}",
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
        except ValueError as exc:
            msg = f"{label}：{exc}"
            self.found.append(msg)
            tids = list(exc.target_ids) if isinstance(exc, GraphValidationError) else []
            if target_id is not None and str(target_id) not in tids:
                tids.insert(0, str(target_id))
            for tid in tids:
                if tid not in self.target_ids:
                    self.target_ids.append(tid)
            is_g = isinstance(exc, GraphValidationError)
            entry: dict[str, Any] = {
                "path": exc.path if is_g else "",
                "code": exc.code if is_g and exc.code != "invalid_core_graph" else "validation_failed",
                "message": msg,
                "target_ids": tids,
            }
            if is_g and exc.fix:
                entry["fix"] = exc.fix
            if is_g and exc.candidates:
                entry["candidates"] = exc.candidates[:10]
            self.entries.append(entry)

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
    for source in mapping.sources:
        _require(source.dataset_id in index.datasets, "映射来源数据集不存在")
        _require(
            len(source.key_columns) == len(set(source.key_columns)),
            "来源逻辑键不能有重复列",
        )
        for column in source.key_columns:
            _column(index, source.dataset_id, column)
        if main and main.key_columns and source.key_columns:
            _require(
                len(main.key_columns) == len(source.key_columns),
                "附来源逻辑键宽必须与主来源一致",
            )
    props = {p.name: p for p in index.effective_properties(obj.id)}
    for name, binding in mapping.fields.items():
        _require(name in props, f"映射引用了无效属性 {name}")
        if bound_ancestors:
            _require(
                props[name].owner_type_id == obj.id, "不能覆盖有绑定祖先的继承属性"
            )
        if isinstance(binding, ColumnBinding):
            source = effective.sources.get(binding.source_id)
            _require(source is not None, "属性绑定来源不存在")
            _column(index, source.dataset_id, binding.column)
        else:
            resolve_field_expression(draft, mapping, binding.expression)
    for link_id, join in mapping.inherited_link_bindings.items():
        link = index.links.get(link_id)
        _require(
            not bound_ancestors and obj.extends is not None,
            "只有虚拟父的具体子对象能绑定继承关系",
        )
        _require(
            link is not None and link.source_type_id in index.ancestors(obj.id),
            "只能绑定从虚拟祖先继承的关系",
        )
        _join(draft, index, link, join, source_type_id=obj.id, path_prefix=f"inherited_link_bindings/{link_id}")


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
        kind = _column(index, dataset.id, dataset.snapshot_date_column)
        _require(
            is_valid_snapshot_column_type(kind),
            "快照日期列必须是日期类，或可按日期排序的文本/整数列",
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
            metric.id,
            *(m.id for m in components if m is not None),
        )
        _require(
            components[0].dataset_id == components[1].dataset_id,
            "比率分量必须属于同一数据集",
            metric.id,
            components[0].id,
            components[1].id,
        )
        _require(
            all(
                metric_value_kind(draft, m, index) in {*NUMERIC_KINDS, None}
                for m in components
            ),
            "比率分量必须是数值型",
            metric.id,
            components[0].id,
            components[1].id,
        )
        return
    _require(metric.dataset_id in index.datasets, "指标数据集不存在")
    if metric.time_field:
        kind = _column(index, metric.dataset_id, metric.time_field.column, path="time_field/column")
        if kind is not None and kind not in {ValueKind.DATE, ValueKind.DATETIME}:
            ds = index.datasets.get(metric.dataset_id)
            date_cols = [
                c.name
                for c in (ds.columns if ds else ())
                if physical_value_kind(c.physical_type) in {ValueKind.DATE, ValueKind.DATETIME}
            ][:10]
            raise GraphValidationError(
                f"指标时间字段必须是日期类（列 {metric.time_field.column} 为 {kind.value}）",
                path="time_field/column",
                code="invalid_time_field",
                fix=(
                    "请改用该数据集中的 date/datetime 列，或省略 time_field（文本/整数日期列只能作数据集 snapshot_date_column）"
                    if date_cols
                    else "该数据集无 date/datetime 列，请省略 time_field（文本/整数日期列只能作数据集 snapshot_date_column）"
                ),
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
                _require(kind is None or kind in NUMERIC_KINDS, "该聚合要求数值列")
            if metric.aggregation in {Aggregation.MIN, Aggregation.MAX}:
                _require(kind != ValueKind.BOOLEAN, "min/max 不接受布尔列")
        for idx, condition in enumerate(metric.filters):
            kind = _column(index, metric.dataset_id, condition.column.column, path=f"filters/{idx}/column/column")
            _condition(condition.operator, condition.values, kind)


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
