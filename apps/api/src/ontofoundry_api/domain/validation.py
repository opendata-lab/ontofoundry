"""Pure core-1 graph validation, separate from execution and readiness."""

from __future__ import annotations

import math
import re
import unicodedata
from datetime import date, datetime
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
        entries: list[dict[str, object]] | None = None,
    ):
        self.code = code
        self.path = path
        self.entries = entries or []
        super().__init__(f"{path}: {message}" if path else message)


def _require(
    ok: bool,
    message: str,
    *,
    target_ids: list[str] | None = None,
    field_path: str = "",
) -> None:
    if not ok:
        entries = (
            [{"target_ids": target_ids, "field_path": field_path, "message": message}]
            if target_ids
            else []
        )
        raise GraphValidationError(message, entries=entries)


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


def _column(index: DraftIndex, dataset_id: UUID, name: str) -> ValueKind | None:
    dataset = index.datasets.get(dataset_id)
    _require(dataset is not None, "引用的数据集不存在")
    if not dataset.columns:
        return None
    column = next((column for column in dataset.columns if column.name == name), None)
    _require(column is not None, f"数据集 {dataset.name} 不存在列 {name}")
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
    dups = [ids for ids in seen.values() if len(ids) > 1]
    if dups:
        msg = f"{label}英文标识重复（含继承）" if technical else f"{label}名称重复"
        raise GraphValidationError(
            msg,
            entries=[{"target_ids": ids, "field_path": "name", "message": msg} for ids in dups],
        )


def _unique_key(index: DraftIndex, type_id: UUID, ids: list[UUID]) -> bool:
    properties = {p.id: p for p in index.effective_properties(type_id)}
    if len(set(ids)) != len(ids) or any(pid not in properties for pid in ids):
        return False
    return (len(ids) == 1 and properties[ids[0]].unique) or (
        bool(ids) and set(ids) == {p.id for p in index.identifier(type_id)}
    )


def _join(draft, index, link, join: DataJoin, *, source_type_id=None):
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
        for type_id, columns, key in [
            (source_type_id, join.source_columns, join.source_key),
            (link.target_type_id, join.target_columns, join.target_key),
        ]:
            _require(len(set(columns)) == len(columns), "映射表键列不能重复")
            for column in columns:
                _column(index, join.dataset_id, column)
            if isinstance(key, MappingKey):
                main = resolve_binding(draft, type_id).main
                if main and main.key_columns:
                    _require(
                        len(columns) == len(main.key_columns),
                        "映射表列数与来源逻辑键宽不符",
                    )
            else:
                _require(
                    _unique_key(index, type_id, key.property_ids),
                    "映射表端点必须引用唯一属性或完整标识",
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
                )


class _Problems:
    """Collect independent per-element errors so one check reports them all."""

    LIMIT = 20

    def __init__(self) -> None:
        self.found: list[str] = []
        self.entries: list[dict[str, object]] = []

    def check(
        self,
        label: str,
        check,
        *args,
        target_ids: list[str] | None = None,
        field_path: str = "",
        **kwargs,
    ) -> None:
        try:
            check(*args, **kwargs)
        except ValueError as exc:
            message = f"{label}：{exc}"
            self.found.append(message)
            entry_field = field_path
            entry_targets = list(target_ids or [])
            if isinstance(exc, GraphValidationError) and exc.entries:
                first = exc.entries[0]
                if not entry_field and isinstance(first.get("field_path"), str):
                    entry_field = first["field_path"]
                extra_targets = first.get("target_ids")
                if isinstance(extra_targets, list):
                    for tid in extra_targets:
                        if str(tid) not in entry_targets:
                            entry_targets.append(str(tid))
            self.entries.append(
                {
                    "target_ids": entry_targets,
                    "field_path": entry_field,
                    "message": message,
                }
            )

    def raise_any(self) -> None:
        if self.found:
            shown = self.found[: self.LIMIT]
            more = len(self.found) - len(shown)
            raise GraphValidationError(
                "；".join(shown) + (f"；另有 {more} 处" if more else ""),
                entries=self.entries[: self.LIMIT],
            )


def _mappings(draft: CoreDraft, index: DraftIndex, problems: _Problems):
    by_type: dict[UUID, DataMapping] = {}
    for mapping in draft.mappings:
        _require(
            mapping.type_id in index.objects,
            "映射对象不存在",
            target_ids=[str(mapping.id), str(mapping.type_id)],
            field_path="type_id",
        )
        _require(
            mapping.type_id not in by_type,
            "每个对象只能有一个映射",
            target_ids=[str(by_type[mapping.type_id].id), str(mapping.id)]
            if mapping.type_id in by_type
            else [str(mapping.id)],
            field_path="type_id",
        )
        by_type[mapping.type_id] = mapping
    for mapping in draft.mappings:
        obj = index.objects[mapping.type_id]
        problems.check(
            f"对象 {obj.name} 的映射",
            _mapping,
            draft,
            index,
            by_type,
            mapping,
            obj,
            target_ids=[str(mapping.id)],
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
        _join(draft, index, link, join, source_type_id=obj.id)


def _value_types(draft: CoreDraft, index: DraftIndex) -> None:
    from ontofoundry_api.domain.value_types import RESERVED_NAMES

    _names(draft.value_types, "值类型")
    _names([*draft.object_types, *draft.value_types], "实体类型与值类型共享英文标识")
    for value_type in draft.value_types:
        _require(
            value_type.name.casefold() not in RESERVED_NAMES,
            f"值类型英文标识不能使用内置类型名：{value_type.name}",
            target_ids=[str(value_type.id)],
            field_path="name",
        )
    for prop in draft.properties:
        if prop.value_type_id is None:
            continue
        value_type = index.value_types.get(prop.value_type_id)
        _require(
            value_type is not None,
            f"属性 {prop.name} 引用的值类型不存在，请先改绑或一并保留值类型",
            target_ids=[str(prop.id), str(prop.value_type_id)],
            field_path="value_type_id",
        )
        _require(
            prop.value_kind == value_type.value_kind,
            f"属性 {prop.name} 的基础类型须与值类型 {value_type.name} 一致（{value_type.value_kind}）",
            target_ids=[str(prop.id), str(value_type.id)],
            field_path="value_kind",
        )
    for rule in draft.rules:
        if rule.owner_kind == RuleOwnerKind.VALUE_TYPE:
            _require(
                rule.owner_id in index.value_types,
                "规则归属的值类型不存在",
                target_ids=[str(rule.id), str(rule.owner_id)],
                field_path="owner_id",
            )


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
            kind is None
            or kind
            in {
                ValueKind.DATE,
                ValueKind.DATETIME,
                ValueKind.STRING,
                ValueKind.INTEGER,
            },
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
        )
        _require(
            components[0].dataset_id == components[1].dataset_id,
            "比率分量必须属于同一数据集",
        )
        _require(
            all(
                metric_value_kind(draft, m, index) in {*NUMERIC_KINDS, None}
                for m in components
            ),
            "比率分量必须是数值型",
        )
        return
    _require(metric.dataset_id in index.datasets, "指标数据集不存在")
    if metric.time_field:
        kind = _column(index, metric.dataset_id, metric.time_field.column)
        _require(
            kind is None or kind in {ValueKind.DATE, ValueKind.DATETIME},
            "指标时间字段必须是日期类",
        )
    if isinstance(metric, ExpressionMetric):
        resolve_metric_expression(draft, metric)
    else:
        if metric.measure:
            kind = _column(index, metric.dataset_id, metric.measure.column)
            if metric.aggregation in {
                Aggregation.SUM,
                Aggregation.AVG,
                Aggregation.MEDIAN,
            }:
                _require(kind is None or kind in NUMERIC_KINDS, "该聚合要求数值列")
            if metric.aggregation in {Aggregation.MIN, Aggregation.MAX}:
                _require(kind != ValueKind.BOOLEAN, "min/max 不接受布尔列")
        for condition in metric.filters:
            kind = _column(index, metric.dataset_id, condition.column.column)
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
                _require(
                    current.extends in index.objects,
                    "继承父对象不存在",
                    target_ids=[str(current.id), str(current.extends)],
                    field_path="extends",
                )
                _require(
                    current.extends not in seen,
                    "继承关系不能成环",
                    target_ids=[str(obj.id), str(current.id)],
                    field_path="extends",
                )
                seen.add(current.extends)
                current = index.objects[current.extends]
        _value_types(draft, index)
        for prop in draft.properties:
            _require(
                prop.owner_type_id in index.objects,
                "属性归属对象不存在",
                target_ids=[str(prop.id), str(prop.owner_type_id)],
                field_path="owner_type_id",
            )
        for link in draft.link_types:
            _require(
                link.source_type_id in index.objects,
                "关系端点不存在",
                target_ids=[str(link.id), str(link.source_type_id)],
                field_path="source_type_id",
            )
            _require(
                link.target_type_id in index.objects,
                "关系端点不存在",
                target_ids=[str(link.id), str(link.target_type_id)],
                field_path="target_type_id",
            )
        problems = _Problems()
        for obj in draft.object_types:
            props = index.effective_properties(obj.id)
            _names([*props, *index.outgoing_links(obj.id)], "属性与关系共享命名空间")
            if obj.title_property_id is not None:
                _require(
                    obj.title_property_id in {p.id for p in props},
                    "标题属性必须属于本对象或祖先",
                    target_ids=[str(obj.id), str(obj.title_property_id)],
                    field_path="title_property_id",
                )
            identifiers = index.identifier(obj.id)
            if len(identifiers) == 1:
                _require(
                    identifiers[0].unique,
                    "单属性标识必须声明 unique",
                    target_ids=[str(identifiers[0].id), str(obj.id)],
                    field_path="unique",
                )
            if obj.extends and index.identifier(obj.extends):
                extra_ids = [
                    str(p.id) for p in props if p.identifier and p.owner_type_id == obj.id
                ]
                _require(
                    not extra_ids,
                    "子对象不能增加已有父标识",
                    target_ids=[*extra_ids, str(obj.id)],
                    field_path="identifier",
                )
            if obj.derived_by:
                problems.check(
                    f"对象 {obj.name} 的派生条件",
                    _derived,
                    draft,
                    index,
                    obj,
                    target_ids=[str(obj.id)],
                    field_path="derived_by",
                )
        rule_keys: dict[tuple, str] = {}
        for rule in draft.rules:
            key = (rule.owner_kind, rule.owner_id, rule.name.casefold())
            _require(
                key not in rule_keys,
                "同一归属下规则英文标识重复",
                target_ids=[rule_keys[key], str(rule.id)] if key in rule_keys else [str(rule.id)],
                field_path="name",
            )
            rule_keys[key] = str(rule.id)
            problems.check(
                f"规则 {rule.name}",
                _rule,
                draft,
                rule,
                target_ids=[str(rule.id)],
                field_path="expression",
            )
        _mappings(draft, index, problems)
        for link in draft.link_types:
            if link.data_join is not None:
                problems.check(
                    f"关系 {link.name}",
                    _join,
                    draft,
                    index,
                    link,
                    link.data_join,
                    target_ids=[str(link.id)],
                    field_path="data_join",
                )
        for dataset in draft.datasets:
            problems.check(
                f"数据集 {dataset.name}",
                _dataset,
                index,
                dataset,
                target_ids=[str(dataset.id)],
                field_path="snapshot_date_column",
            )
        metrics = {metric.id: metric for metric in draft.metrics}
        for metric in draft.metrics:
            problems.check(
                f"指标 {metric.name}",
                _metric,
                draft,
                index,
                metrics,
                metric,
                target_ids=[str(metric.id)],
                field_path="expression" if isinstance(metric, ExpressionMetric) else "",
            )
        for action in draft.actions:
            problems.check(
                f"动作 {action.name}",
                _action,
                index,
                action,
                target_ids=[str(action.id)],
            )
        problems.raise_any()
    finally:
        if not had_index:
            object.__delattr__(draft, "_published_index")
    return draft
