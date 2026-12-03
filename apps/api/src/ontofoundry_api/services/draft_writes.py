"""Unified session draft write pipeline, whole-element cascading undo,
unpublished changes query, and live pre-publish issue checks (MM-01..MM-03).
"""

from __future__ import annotations

import threading
from collections import defaultdict
from contextlib import contextmanager, suppress
from copy import deepcopy
from datetime import UTC, datetime
from typing import Any, Literal
from uuid import UUID, uuid4, uuid5

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError
from sqlalchemy import and_, func, select, update
from sqlalchemy.orm import Session, load_only

from ontofoundry_api.config import get_settings
from ontofoundry_api.contracts.proposals import (
    CLIENT_REF_PATTERN,
    ParsedItem,
    _fill_material_sha,
    apply_items,
    group_items,
    item_fingerprint,
    walk_references,
)
from ontofoundry_api.contracts.session_writes import (
    ActorKind,
    PublishIssuesRead,
    UnpublishedChangeRead,
    UnpublishedChangesPageRead,
)
from ontofoundry_api.db_models import (
    ChangeEventRecord,
    ChangeLogCutoffRecord,
    DocumentInstanceRecord,
    InstanceDraftRecord,
    InstanceEvidenceRecord,
    InstanceLinkRecord,
    MetadataSnapshotRecord,
    ModelingSessionRecord,
    UserRecord,
    utc_now,
)
from ontofoundry_api.domain.accept_checks import (
    Change,
    definition_issue_entries,
    instance_accept_checks,
)
from ontofoundry_api.domain.canonical import canonical, element_sha256
from ontofoundry_api.domain.core import (
    Aggregation,
    CoreDraft,
    DatasetColumn,
    ExpressionMetric,
    MaterialLink,
    MaterialObject,
    Multiplicity,
    Operator,
    RatioMetric,
    RuleKind,
    SimpleMetric,
    ValueKind,
)
from ontofoundry_api.domain.dependencies import reference_index
from ontofoundry_api.domain.evidence import (
    EvidenceError,
    check_material_evidence,
    reconcile_draft_evidence,
)
from ontofoundry_api.domain.graph import DraftIndex, draft_index, read_only_index
from ontofoundry_api.domain.instance_validation import valid_value
from ontofoundry_api.domain.instances import (
    INSTANCE_KINDS,
    combined_snapshot,
    definitions,
    instance_hash,
    instance_references,
    validate_instances,
)
from ontofoundry_api.domain.models import (
    COLLECTIONS,
    ELEMENT_MODELS,
    PROPOSAL_COLLECTIONS,
    ElementKind,
    OntologyDraft,
)
from ontofoundry_api.domain.snapshot import draft_sha256
from ontofoundry_api.domain.validation import (
    GraphValidationError,
    _action,
    _derived,
    _join,
    _mapping,
    _names,
    _rule,
    physical_value_kind,
    validate_core_graph,
)
from ontofoundry_api.services import change_log, instance_store
from ontofoundry_api.services.data_join_inference import (
    MAX_ERROR_CANDIDATES,
    build_temp_candidate_draft,
    infer_mapping_table_side_key,
    load_workspace_synced_tables,
    match_dataset_tables,
    rank_candidates,
)
from ontofoundry_api.services.dataset_sources import resolve_dataset
from ontofoundry_api.services.dataset_sql import (
    TableReference,
    parse_query,
    physical_tables,
)
from ontofoundry_api.services.element_diff import (
    element_changes,
    element_label,
    field_changes,
    owner_label,
)
from ontofoundry_api.services.errors import (
    ConflictError,
    DatasetSourceError,
    NotFoundError,
    ServiceError,
)
from ontofoundry_api.services.identities import check_identities, element_kinds
from ontofoundry_api.services.join_validation import (
    datasets_to_check,
    validate_source_columns,
)
from ontofoundry_api.services.materials_lookup import material_lookup
from ontofoundry_api.services.sessions import lock_session


def _unfold_groups(items: list[ParsedItem]) -> None:
    """Restore mutual edges folded into atomic_group_id so re-grouping finds the same groups."""
    groups: dict[str, set[str]] = {}
    for item in items:
        if item.atomic_group_id:
            groups.setdefault(item.atomic_group_id, set()).add(item.id)
    for item in items:
        peers = groups.get(item.atomic_group_id, set()) - {item.id}
        if peers:
            item.depends_on = sorted({*item.depends_on, *peers})


_METRIC_MODELS = {
    "simple": SimpleMetric,
    "ratio": RatioMetric,
    "expression": ExpressionMetric,
}

_OPERATOR_VALUES = [op.value for op in Operator]
_OPERATOR_ALIAS_MAP: dict[str, str] = {
    "gte": "ge",
    ">=": "ge",
    "lte": "le",
    "<=": "le",
    ">": "gt",
    "<": "lt",
    "=": "eq",
    "==": "eq",
    "equals": "eq",
    "!=": "ne",
    "<>": "ne",
    "neq": "ne",
    "not_eq": "ne",
    "is null": "is_null",
    "isnull": "is_null",
    "is not null": "not_null",
    "is_not_null": "not_null",
    "notnull": "not_null",
    "not in": "not_in",
    "notin": "not_in",
}
_OPERATOR_VALUE_RULE = "eq/ne/gt/ge/lt/le 需 1 个值；in/not_in 至少 1 个值；between 需 2 个值；is_null/not_null 需 0 个值"
_EXTRA_FIELD_HINTS: dict[str, dict[str, str]] = {
    "link_type": {
        "cardinality": "multiplicity",
        "source_object_id": "source_type_id",
        "target_object_id": "target_type_id",
        "source_id": "source_type_id",
        "target_id": "target_type_id",
    },
    "metric": {
        "measure_property_id": "measure",
        "filter": "filters",
        "time_column": "time_field",
    },
    "property": {
        "object_type_id": "owner_type_id",
        "type": "value_kind",
    },
}
_FIELD_ENUM_CANDIDATES: dict[str, list[str]] = {
    "multiplicity": [m.value for m in Multiplicity],
    "aggregation": [a.value for a in Aggregation],
    "value_kind": [k.value for k in ValueKind],
    "rule_kind": [r.value for r in RuleKind],
    "binding_mode": ["independent", "shared_parent"],
    "source_kind": ["table", "query"],
    "kind": ["simple", "ratio", "expression"],
}


def _operator_expected_count(op_value: str) -> str:
    if op_value in ("is_null", "not_null"):
        return "0 个值（传空数组 []）"
    if op_value == "between":
        return "2 个值"
    if op_value in ("in", "not_in"):
        return "至少 1 个值"
    return "1 个值"


def _operator_error(raw_op: Any, path: str) -> ServiceError:
    key = str(raw_op).strip().casefold() if isinstance(raw_op, str) else ""
    suggested = _OPERATOR_ALIAS_MAP.get(key)
    if suggested:
        ordered = [suggested, *(v for v in _OPERATOR_VALUES if v != suggested)]
        fix = (
            f"请将 operator 改为 '{suggested}'（需要 {_operator_expected_count(suggested)}）；"
            f"合法运算符与值个数：{_OPERATOR_VALUE_RULE}"
        )
    else:
        ordered = list(_OPERATOR_VALUES)
        fix = f"请改用合法运算符（{_OPERATOR_VALUE_RULE}）"
    msg = f"运算符 {raw_op!r} 无效"
    return ServiceError(
        msg,
        code="VALIDATION_FAILED",
        status_code=422,
        details={
            "errors": [
                {
                    "path": path,
                    "code": "invalid_operator",
                    "message": msg,
                    "fix": fix,
                    "candidates": ordered[:MAX_ERROR_CANDIDATES],
                }
            ]
        },
    )


def _check_condition_operator_and_values(cond: dict[str, Any], path: str) -> None:
    op_raw = cond.get("operator")
    if op_raw is None:
        return
    if not isinstance(op_raw, str) or op_raw not in _OPERATOR_VALUES:
        raise _operator_error(op_raw, f"{path}/operator")
    values = cond.get("values", [])
    if not isinstance(values, list):
        raise _field_type_error(
            f"{path}/values",
            "数组",
            fix=f"运算符 {op_raw} 需要数组类型的 values（{_operator_expected_count(op_raw)}）",
        )
    count = len(values)
    if op_raw in ("is_null", "not_null"):
        ok = count == 0
    elif op_raw == "between":
        ok = count == 2
    elif op_raw in ("in", "not_in"):
        ok = count >= 1
    else:
        ok = count == 1
    if not ok:
        msg = f"运算符 {op_raw} 的取值个数不对（当前 {count} 个）"
        raise ServiceError(
            msg,
            code="VALIDATION_FAILED",
            status_code=422,
            details={
                "errors": [
                    {
                        "path": f"{path}/values",
                        "code": "invalid_operator_values",
                        "message": msg,
                        "fix": f"运算符 {op_raw} 要求 {_operator_expected_count(op_raw)}",
                    }
                ]
            },
        )
    if op_raw == "not_in" and any(v is None for v in values):
        msg = "not_in 的取值不能包含 null"
        raise ServiceError(
            msg,
            code="VALIDATION_FAILED",
            status_code=422,
            details={
                "errors": [
                    {
                        "path": f"{path}/values",
                        "code": "invalid_operator_values",
                        "message": msg,
                        "fix": "请从 values 中移除 null，或单独添加 not_null 条件",
                    }
                ]
            },
        )


def _format_pydantic_error(
    err: dict[str, Any],
    data: Any,
    *,
    target_kind: str | None = None,
    op_index: int | None = None,
    scope: str = "fields",
) -> dict[str, Any]:
    err_type = str(err.get("type") or "validation_failed")
    parts = _clean_pydantic_loc(err["loc"], data, err_type)
    path = "/".join(parts)
    leaf = parts[-1] if parts else ""
    raw_msg = str(err.get("msg") or "参数无效")
    code = "validation_failed"
    fix = "请按字段要求修正参数后重试"
    candidates: list[Any] | None = None

    if err_type == "extra_forbidden":
        code = "extra_forbidden"
        hint = (_EXTRA_FIELD_HINTS.get(target_kind or "", {})).get(leaf)
        if leaf == "quote_text" or (len(parts) >= 2 and parts[-2] == "locator" and leaf == "quote"):
            fix = "quote 应放在证据顶层（与 locator 同级），不要写在 locator 内"
        elif hint:
            fix = f"字段 {leaf} 不受支持，请改用 {hint}"
        else:
            fix = f"请删除多余字段 {leaf}"
    elif err_type == "missing":
        code = "missing_field"
        cands = _FIELD_ENUM_CANDIDATES.get(leaf)
        if cands and not (leaf == "kind" and target_kind != "metric"):
            candidates = cands[:MAX_ERROR_CANDIDATES]
            fix = f"请补充必填字段 {leaf}，可选值：{', '.join(cands)}"
        else:
            fix = f"请补充必填字段 {leaf}"
    elif err_type == "enum":
        code = "invalid_enum"
        expected = (err.get("ctx") or {}).get("expected")
        if leaf == "operator":
            inp = err.get("input")
            op_err = _operator_error(inp, path).details["errors"][0]
            return {
                **op_err,
                **({"op_index": op_index, "scope": scope} if op_index is not None else {}),
            }
        if isinstance(expected, str):
            parsed_cands = [tok.strip(" '\"") for tok in expected.replace(" or ", ", ").split(",") if tok.strip(" '\"")]
            if parsed_cands:
                candidates = parsed_cands[:MAX_ERROR_CANDIDATES]
                fix = f"请将 {leaf} 改为合法枚举值之一"
        elif leaf in _FIELD_ENUM_CANDIDATES:
            candidates = _FIELD_ENUM_CANDIDATES[leaf][:MAX_ERROR_CANDIDATES]
            fix = f"请将 {leaf} 改为合法枚举值之一"
    elif err_type == "list_type":
        code = "invalid_type"
        if leaf == "verbalizes":
            fix = '请改为字符串数组，每条同时含 {source} 和 {target}，例如 ["{source}属于{target}"]'
        else:
            fix = f"请将 {leaf or path} 改为数组"
    elif err_type == "uuid_parsing":
        code = "invalid_uuid"
        fix = "请传入已有元素的有效 UUID，或本批新建元素的 {\"client_ref\": \"...\"}"
    elif err_type == "value_error":
        if "关系读法" in raw_msg:
            fix = '每条读法须同时包含 {source} 和 {target}，例如 ["{source}属于{target}", "{target}拥有{source}"]'
        elif "计数统计行数" in raw_msg:
            path = "measure"
            code = "count_with_measure"
            fix = "请明确计数口径：数行请删除 measure；去重计数请改 aggregation='count_distinct'；排空计数请改用 kind='expression'（如 COUNT(列名)）"
            candidates = ["count_distinct", "expression"]
        elif "必须指定度量列" in raw_msg:
            path = "measure"
            code = "measure_required"
            fix = '请传入 measure（如 {"column": "列名"}，与指标同数据集时可省略 dataset_id）'
        elif "指标只能引用自己数据集的列" in raw_msg:
            fix = "请省略列引用中的 dataset_id，或填写与指标一致的 dataset_id"
        elif "英文标识" in raw_msg:
            fix = "英文标识须以 ASCII 字母或下划线开头，仅含字母、数字和下划线"

    entry: dict[str, Any] = {
        "path": path,
        "code": code,
        "message": raw_msg,
        "fix": fix,
    }
    if candidates:
        entry["candidates"] = candidates[:MAX_ERROR_CANDIDATES]
    if op_index is not None:
        entry["op_index"] = op_index
        entry["scope"] = scope
    return entry


def _clean_pydantic_loc(loc: tuple[Any, ...], data: Any, err_type: str = "") -> list[str]:
    """Keep only segments that index into ``data`` plus a final missing/extra key."""
    parts: list[str] = []
    cur = data
    last = len(loc) - 1
    for i, seg in enumerate(loc):
        if (isinstance(cur, dict) and seg in cur) or (
            isinstance(cur, list) and isinstance(seg, int) and 0 <= seg < len(cur)
        ):
            parts.append(str(seg))
            cur = cur[seg]
        elif i == last and isinstance(seg, str) and err_type != "value_error":
            parts.append(seg)
    return parts


def _with_op_index(
    exc: ServiceError, op_index: int | None, *, scope: str = "fields", path: str = ""
) -> ServiceError:
    if op_index is None:
        return exc
    raw = exc.details.get("errors")
    tagged = (
        [
            {**e, "op_index": e.get("op_index", op_index), "scope": e.get("scope", scope)}
            for e in raw
            if isinstance(e, dict)
        ]
        if isinstance(raw, list) and raw
        else [
            {
                "path": path,
                "op_index": op_index,
                "scope": scope,
                "code": exc.code.lower(),
                "message": str(exc),
                **({"fix": exc.details["fix"]} if exc.details.get("fix") else {}),
                **(
                    {"candidates": exc.details["candidates"][:MAX_ERROR_CANDIDATES]}
                    if isinstance(exc.details.get("candidates"), list) and exc.details["candidates"]
                    else {}
                ),
            }
        ]
    )
    return ServiceError(
        str(exc), code=exc.code, status_code=exc.status_code,
        details={**exc.details, "op_index": op_index, "errors": tagged},
    )


def _validate_element(target_kind: str, after: dict[str, Any]) -> dict[str, Any]:
    if target_kind == "metric":
        kind = after.get("kind")
        model_cls = _METRIC_MODELS.get(kind) if isinstance(kind, str) else None
        if model_cls is None:
            msg = f"指标 kind 无效或缺失，合法 kind 为：{'、'.join(_METRIC_MODELS)}"
            raise ServiceError(
                msg,
                code="VALIDATION_FAILED",
                status_code=422,
                details={
                    "errors": [
                        {
                            "path": "kind",
                            "code": "invalid_metric_kind",
                            "message": msg,
                            "fix": "请将 kind 设为 simple、ratio 或 expression 之一",
                            "candidates": list(_METRIC_MODELS),
                        }
                    ]
                },
            )
        return model_cls.model_validate(after).model_dump(mode="json")
    return TypeAdapter(ELEMENT_MODELS[ElementKind(target_kind)]).validate_python(after).model_dump(mode="json")


def _extract_graph_error(exc: Exception) -> GraphValidationError | None:
    if isinstance(exc, GraphValidationError):
        return exc
    if isinstance(exc, ValidationError):
        for err in exc.errors():
            cause = (err.get("ctx") or {}).get("error")
            if isinstance(cause, GraphValidationError):
                return cause
    return None


def _extract_target_ids(exc: Exception) -> list[str]:
    gerr = _extract_graph_error(exc)
    return gerr.target_ids if gerr is not None else []


def _expand_graph_errors(
    exc: Exception,
    op_index_by_target_id: dict[str, int],
) -> tuple[list[dict[str, Any]], int | None]:
    """Attribute graph validation errors to ALL matching ops in the batch, preserving fix/candidates."""
    gerr = _extract_graph_error(exc)
    entries: list[dict[str, Any]] = []
    if gerr is not None and gerr.errors:
        raw_list = gerr.errors
    elif gerr is not None:
        raw_list = [
            {
                "path": gerr.path,
                "code": gerr.code if gerr.code != "invalid_core_graph" else "validation_failed",
                "message": str(gerr),
                "target_ids": gerr.target_ids,
                **({"fix": gerr.fix} if gerr.fix else {}),
                **({"candidates": gerr.candidates} if gerr.candidates else {}),
            }
        ]
    else:
        return [], None

    seen_keys: set[tuple[int | None, str, str]] = set()
    for raw in raw_list:
        tids = [t for t in (raw.get("target_ids") or ()) if t in op_index_by_target_id]
        op_indices = sorted({op_index_by_target_id[t] for t in tids})
        base_entry = {
            k: v
            for k, v in raw.items()
            if k not in {"target_ids"} and v is not None
        }
        if not op_indices:
            sig = (None, str(base_entry.get("path") or ""), str(base_entry.get("message") or ""))
            if sig not in seen_keys:
                seen_keys.add(sig)
                entries.append(base_entry)
        else:
            for oi in op_indices:
                sig = (oi, str(base_entry.get("path") or ""), str(base_entry.get("message") or ""))
                if sig not in seen_keys:
                    seen_keys.add(sig)
                    entries.append({**base_entry, "op_index": oi, "scope": "fields"})
    first_op = next((e["op_index"] for e in entries if "op_index" in e), None)
    return entries, first_op


def check_batch_evidence(db, workspace_id, before, candidate, items, lookup) -> None:
    owners: dict[str, str] = {}
    for snapshot in (before, candidate):
        seen: dict[str, str] = {}
        for collection in PROPOSAL_COLLECTIONS.values():
            for element in snapshot.get(collection, []):
                owner = element["id"]
                for evidence in element.get("evidence", []):
                    identity = evidence["id"]
                    if identity in seen or (identity in owners and owners[identity] != owner):
                        raise EvidenceError("EVIDENCE_ID_DUPLICATE", "证据 UUID 不能重复或转移归属", element_id=str(owner))
                    seen[identity] = owner
                    owners[identity] = owner
    for item in items:
        for evidence in [*item.evidence, *((item.after or {}).get("evidence", []))]:
            identity = evidence["id"]
            if identity in owners and owners[identity] != item.target_id:
                raise EvidenceError("EVIDENCE_ID_DUPLICATE", "同一批内的证据 UUID 不能复用于其他目标", element_id=item.target_id)
            owners[identity] = item.target_id
            collision = db.get(InstanceEvidenceRecord, identity)
            if collision and (
                collision.workspace_id != workspace_id
                or collision.owner_id != item.target_id
                or item.target_kind not in INSTANCE_KINDS
                or collision.owner_kind != instance_store.OWNERS[item.target_kind]
            ):
                raise EvidenceError("EVIDENCE_ID_DUPLICATE", "证据 UUID 不能转移到其他实例", element_id=item.target_id)
            if evidence["kind"] == "material":
                try:
                    check_material_evidence(evidence, lookup, "证据")
                except EvidenceError as exc:
                    exc.element_id = item.target_id
                    raise


def _no_required_rules(model: OntologyDraft, items: list[ParsedItem]) -> None:
    """Reject a new or changed rule that only enforces a property being non-empty."""
    from ontofoundry_api.domain.rule_evaluation import only_says_required, rule_label

    rules = {str(r.id): r for r in model.rules}
    culprits: dict[str, list[str]] = {}
    for item in items:
        rule = rules.get(item.target_id) if item.target_kind == "rule" and item.after is not None else None
        if rule is not None and (names := only_says_required(model, rule)):
            culprits[item.target_id] = [
                f"规则 {rule_label(rule)}（{rule.expression}）只要求 {'、'.join(names)} 不为空："
                "是否必填在属性上设置，不写成规则"
            ]
    if culprits:
        issues = [m for found in culprits.values() for m in found]
        raise ServiceError(
            "候选图校验未通过：" + "；".join(issues),
            code="VALIDATION_FAILED",
            status_code=422,
            details={
                "issues": issues,
                "culprits": culprits,
                "target_id": next(iter(culprits)),
                "target_ids": list(culprits),
                "fix": "请改在对应属性上设置 required=true，并删除仅检查非空的规则",
            },
        )

DRAFT_UNDO_CUTOFF_NAME = "draft_undo"
SESSION_UNDO_CUTOFF_PREFIX = "session_undo:"
_DIFF_ACTION_MAP: dict[str, Literal["added", "updated", "removed"]] = {
    "created": "added",
    "updated": "updated",
    "deleted": "removed",
}

_SYSTEM_SCHEMAS = frozenset(
    {"information_schema", "pg_catalog", "mysql", "sys", "performance_schema"}
)

_SESSION_LOCKS_GUARD = threading.Lock()
_SESSION_LOCKS: dict[str, threading.RLock] = {}


def _get_session_lock(session_id: str) -> threading.RLock:
    with _SESSION_LOCKS_GUARD:
        lock = _SESSION_LOCKS.get(session_id)
        if lock is None:
            lock = threading.RLock()
            _SESSION_LOCKS[session_id] = lock
        return lock


@contextmanager
def serialized_session(db: Session, workspace_id: str, session_id: str):
    """Serialize draft writes per session (in-process lock for SQLite + row lock for PG)."""
    lock = _get_session_lock(session_id)
    with lock:
        yield lock_session(db, workspace_id, session_id)


class DraftChangeTarget(BaseModel):
    model_config = ConfigDict(extra="forbid")

    target_kind: Literal[
        "object_type",
        "property",
        "link_type",
        "rule",
        "metric",
        "dataset",
        "mapping",
        "value_type",
        "action",
        "material_object",
        "material_link",
    ]
    client_ref: str | None = Field(default=None, pattern=CLIENT_REF_PATTERN)
    reason: str = Field(default="", max_length=2000)


class DraftChangeOp(DraftChangeTarget):
    """One typed mutation for the shared draft write pipeline."""

    operation: Literal["create", "patch", "delete"]
    target_id: str | None = None
    fields: dict[str, Any] | None = None


def _snapshot_elements(snapshot: dict[str, Any]) -> dict[str, tuple[str, dict[str, Any]]]:
    return {
        str(element["id"]): (kind.value, element)
        for kind, collection in PROPOSAL_COLLECTIONS.items()
        for element in snapshot.get(collection) or []
    }


def _prepare_evidence(
    target_id: str,
    before_elem: dict[str, Any] | None,
    after_elem: dict[str, Any],
    *,
    lookup,
    actor: str,
    now,
    preserve_manual_evidence: bool = False,
) -> None:
    """Fill server-owned fields on new evidence before Pydantic validation (MM-08).

    Existing manual evidence keeps its original author/time so ``reconcile_draft_evidence``
    can still reject tampering or unauthorized deletion. Native imports may pass
    ``preserve_manual_evidence=True`` to retain validated historical metadata."""
    raw_list = after_elem.get("evidence")
    if not raw_list:
        return
    old_by_id = {
        str(ev["id"]): ev for ev in (before_elem or {}).get("evidence") or [] if "id" in ev
    }
    for ev_idx, entry in enumerate(raw_list):
        if not isinstance(entry, dict):
            continue
        kind = entry.get("kind")
        if kind == "material":
            material_id = entry.get("material_id")
            if not isinstance(material_id, str) or not material_id.strip():
                raise ServiceError(
                    "材料证据缺少有效的 material_id",
                    code="VALIDATION_FAILED",
                    status_code=422,
                    details={
                        "errors": [
                            {
                                "path": f"evidence.{ev_idx}.material_id",
                                "code": "evidence_invalid",
                                "message": "材料证据缺少有效的 material_id",
                            }
                        ]
                    },
                )
            locator = entry.get("locator")
            if not isinstance(locator, dict):
                raise ServiceError(
                    "材料证据缺少有效的 locator",
                    code="VALIDATION_FAILED",
                    status_code=422,
                    details={
                        "errors": [
                            {
                                "path": f"evidence.{ev_idx}.locator",
                                "code": "evidence_invalid",
                                "message": "材料证据缺少有效的 locator",
                            }
                        ]
                    },
                )
            for bound_field in ("line_start", "line_end"):
                bound_val = locator.get(bound_field)
                if isinstance(bound_val, bool) or not isinstance(bound_val, int):
                    raise ServiceError(
                        f"材料证据 locator 缺少有效的整数 {bound_field}",
                        code="VALIDATION_FAILED",
                        status_code=422,
                        details={
                            "errors": [
                                {
                                    "path": f"evidence.{ev_idx}.locator.{bound_field}",
                                    "code": "evidence_invalid",
                                    "message": f"材料证据 locator 缺少有效的整数 {bound_field}",
                                }
                            ]
                        },
                    )
            _fill_material_sha(entry, lookup)
            if not entry.get("id"):
                entry["id"] = str(uuid5(UUID(target_id), canonical(entry)))
            check_material_evidence(entry, lookup, "证据")
        elif kind == "manual":
            if not entry.get("id"):
                entry["id"] = str(uuid4())
            if str(entry["id"]) not in old_by_id and not (
                preserve_manual_evidence
                and entry.get("created_by")
                and entry.get("created_at")
            ):
                entry["created_by"] = actor
                entry["created_at"] = now.isoformat()


def _check_datasets_for_write(
    db: Session,
    workspace_id: str,
    before_defs: dict[str, Any],
    after_defs: dict[str, Any],
) -> list[dict[str, str]]:
    """Reject unauthorized sources, bad dialects, unsafe SQL and known missing columns;
    return unbound/unsynced datasets as non-blocking completeness issues (MM-02)."""
    issues: list[dict[str, str]] = []
    snapshot_tables_cache: dict[tuple[str, str], dict[str, dict[str, Any]] | None] = {}
    for index, dataset in datasets_to_check(before_defs, after_defs):
        label = dataset.display_name or dataset.name
        if not dataset.connection_id:
            # Query datasets must still pass read-only SQL validation before a
            # connection is bound, using the explicit or default dialect (fix #7).
            if dataset.source_kind == "query":
                try:
                    parse_query(dataset.query_sql, dataset.dialect)
                except ServiceError as exc:
                    exc.details.setdefault("target_id", str(dataset.id))
                    raise
            issues.append(
                {
                    "target_kind": "dataset",
                    "target_id": str(dataset.id),
                    "code": "CONNECTION_UNBOUND",
                    "message": f"数据集 {label}：未绑定数据连接",
                    "category": "dataset",
                }
            )
            continue
        try:
            source = resolve_dataset(db, workspace_id, dataset, registered=False)
            if dataset.source_kind == "query":
                tree = parse_query(dataset.query_sql, source.connection.kind)
                refs = physical_tables(tree)
            else:
                refs = [TableReference(dataset.schema_name, dataset.table_name)]
        except ServiceError as exc:
            exc.details.setdefault("target_id", str(dataset.id))
            raise
        tables: dict[tuple[str, str], dict[str, Any]] = {}
        unsynced = False
        for ref in refs:
            schema = ref.schema or source.schema or ""
            config = source.connection.config_json
            allowed = config.get("schemas") or (
                [source.schema]
                if source.schema and source.connection.kind != "postgresql"
                else None
            )
            if ref.catalog and ref.catalog != source.database:
                raise DatasetSourceError(
                    "数据集不能跨连接或数据库引用",
                    code="SOURCE_NOT_REGISTERED",
                    details={"target_id": str(dataset.id)},
                )
            if schema.lower() in _SYSTEM_SCHEMAS or (allowed and schema not in allowed):
                raise DatasetSourceError(
                    "来源不在连接允许的业务范围",
                    code="SOURCE_NOT_REGISTERED",
                    details={"target_id": str(dataset.id)},
                )
            snap_key = (source.connection.id, schema)
            if snap_key not in snapshot_tables_cache:
                snapshot = db.get(MetadataSnapshotRecord, snap_key)
                snapshot_tables_cache[snap_key] = (
                    {t["name"]: t for t in snapshot.snapshot_json.get("tables", [])}
                    if snapshot
                    else None
                )
            snap_tables = snapshot_tables_cache[snap_key]
            table = snap_tables.get(ref.name) if snap_tables is not None else None
            if table is None:
                unsynced = True
                issues.append(
                    {
                        "target_kind": "dataset",
                        "target_id": str(dataset.id),
                        "code": "SOURCE_NOT_REGISTERED",
                        "message": f"数据集 {label}：表 {ref.name} 未同步，请先同步指定表",
                        "category": "dataset",
                    }
                )
                continue
            if table.get("missing"):
                unsynced = True
                issues.append(
                    {
                        "target_kind": "dataset",
                        "target_id": str(dataset.id),
                        "code": "SOURCE_REMOVED",
                        "message": f"数据集 {label}：表 {ref.name} 当前不可见或不存在",
                        "category": "dataset",
                    }
                )
                continue
            tables[(schema, ref.name)] = table

        if not unsynced and dataset.source_kind == "table" and tables:
            raw_cols = next(iter(tables.values())).get("columns", [])
            synced_cols = [
                {
                    "name": c["name"],
                    "physical_type": c.get("type"),
                    "comment": c.get("comment") or "",
                }
                for c in raw_cols
            ]
            if dataset.snapshot_date_column:
                snap = next(
                    (c for c in synced_cols if c["name"] == dataset.snapshot_date_column),
                    None,
                )
                if not snap or physical_value_kind(snap["physical_type"]) not in {
                    None,
                    "date",
                    "datetime",
                    "string",
                    "integer",
                }:
                    msg = "快照日期列不存在，或不是日期类、可按日期排序的文本/整数列"
                    allowed_cols = [
                        c["name"]
                        for c in synced_cols
                        if physical_value_kind(c["physical_type"])
                        in {None, "date", "datetime", "string", "integer"}
                    ]
                    cands = rank_candidates(dataset.snapshot_date_column, allowed_cols)
                    raise DatasetSourceError(
                        msg,
                        code="COLUMN_NOT_FOUND",
                        details={
                            "target_id": str(dataset.id),
                            "errors": [
                                {
                                    "path": "snapshot_date_column",
                                    "code": "column_not_found",
                                    "message": msg,
                                    "fix": "请改用表中的日期类，或可按日期排序的文本/整数列",
                                    **({"candidates": cands} if cands else {}),
                                }
                            ],
                        },
                    )
            updated = dataset.model_copy(
                update={"columns": [DatasetColumn.model_validate(c) for c in synced_cols]}
            )
            after_defs["datasets"][index] = updated.model_dump(mode="json")

    validate_source_columns(after_defs)
    try:
        validate_core_graph(CoreDraft.model_validate(after_defs))
    except ValueError as exc:
        gerr = _extract_graph_error(exc)
        target_ids = gerr.target_ids if gerr is not None else []
        details: dict[str, Any] = {}
        if target_ids:
            details["target_ids"] = target_ids
        if gerr is not None:
            details["_graph_error"] = gerr
        raise ServiceError(
            "定义引用校验失败：" + str(exc),
            code="VALIDATION_FAILED",
            status_code=422,
            details=details or None,
        ) from exc
    return issues


def _field_type_error(
    path: str, expected: str, *, code: str = "validation_failed", fix: str | None = None
) -> ServiceError:
    entry: dict[str, Any] = {
        "path": path,
        "code": code,
        "message": f"期望{expected}",
        "fix": fix or f"请将 {path} 改为{expected}",
    }
    return ServiceError(
        f"字段 {path} 类型无效：期望{expected}",
        code="VALIDATION_FAILED",
        status_code=422,
        details={"errors": [entry]},
    )


def _require_list_of_dicts(value: Any, path: str) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        raise _field_type_error(path, "数组")
    for idx, entry in enumerate(value):
        if not isinstance(entry, dict):
            raise _field_type_error(f"{path}[{idx}]", "对象")
    return value


_DIRECT_JOIN_KEYS = frozenset({"source_property_ids", "target_property_ids"})
_MAPPING_JOIN_KEYS = frozenset(
    {"dataset_id", "source_columns", "target_columns", "source_key", "target_key"}
)
_MINIMAL_JOIN_FIX = (
    'mapping_table 最小写法：{"dataset_id": "...", "source_columns": ["..."], "target_columns": ["..."]}（可省略 kind/source_key/target_key）；'
    'direct 最小写法：{"source_property_ids": ["..."], "target_property_ids": ["..."]}（可省略 kind）'
)


def _validate_data_join_shape(node: Any, path: str, *, allow_none: bool = True) -> bool:
    """Validate/normalize ``data_join`` shape before reference resolution.

    Infers omitted ``kind`` in place when unambiguous, and returns True if
    ``source_key`` or ``target_key`` is omitted and needs batch-final key inference.
    """
    if node is None:
        if allow_none:
            return False
        raise _field_type_error(path, "对象", fix=_MINIMAL_JOIN_FIX)
    if not isinstance(node, dict):
        raise _field_type_error(
            path,
            "对象或 null" if allow_none else "对象",
            fix=_MINIMAL_JOIN_FIX,
        )

    join_kind = node.get("kind")
    present_direct = _DIRECT_JOIN_KEYS & node.keys()
    present_mapping = _MAPPING_JOIN_KEYS & node.keys()
    unknown_keys = sorted(set(node) - _DIRECT_JOIN_KEYS - _MAPPING_JOIN_KEYS - {"kind"})
    if unknown_keys:
        raise ServiceError(
            f"字段 {path} 包含不支持的键：{', '.join(unknown_keys)}",
            code="VALIDATION_FAILED",
            status_code=422,
            details={
                "errors": [
                    {
                        "path": f"{path}/{unknown_keys[0]}",
                        "code": "extra_forbidden",
                        "message": f"data_join 不支持字段 {', '.join(unknown_keys)}",
                        "fix": _MINIMAL_JOIN_FIX,
                    }
                ]
            },
        )

    if "kind" not in node:
        if present_direct and present_mapping:
            raise ServiceError(
                f"字段 {path} 同时包含 direct 与 mapping_table 字段，无法推断 kind",
                code="VALIDATION_FAILED",
                status_code=422,
                details={
                    "errors": [
                        {
                            "path": path,
                            "code": "data_join_kind_conflict",
                            "message": "data_join 不能同时填写属性连接字段（source_property_ids/target_property_ids）与映射数据集字段（dataset_id/source_columns/target_columns）",
                            "fix": _MINIMAL_JOIN_FIX,
                        }
                    ]
                },
            )
        if present_direct:
            join_kind = "direct"
            node["kind"] = "direct"
        elif present_mapping:
            join_kind = "mapping_table"
            node["kind"] = "mapping_table"
        else:
            raise ServiceError(
                f"字段 {path} 缺少连接字段，无法推断 kind",
                code="VALIDATION_FAILED",
                status_code=422,
                details={
                    "errors": [
                        {
                            "path": path,
                            "code": "missing_field",
                            "message": "data_join 缺少连接字段",
                            "fix": _MINIMAL_JOIN_FIX,
                        }
                    ]
                },
            )
    elif join_kind not in ("direct", "mapping_table"):
        raise _field_type_error(
            f"{path}.kind",
            "'direct' 或 'mapping_table'",
            fix=_MINIMAL_JOIN_FIX,
        )

    if join_kind == "direct":
        if present_mapping:
            bad = sorted(present_mapping)
            raise ServiceError(
                f"direct 连接不支持字段 {', '.join(bad)}",
                code="VALIDATION_FAILED",
                status_code=422,
                details={
                    "errors": [
                        {
                            "path": f"{path}/{bad[0]}",
                            "code": "extra_forbidden",
                            "message": f"direct 连接不能填写 {', '.join(bad)}",
                            "fix": "使用物理列连接请改用 mapping_table（省略 kind 或填 kind='mapping_table'）；使用两端属性请仅填 source_property_ids 和 target_property_ids",
                        }
                    ]
                },
            )
        for name in ("source_property_ids", "target_property_ids"):
            if not isinstance(node.get(name), list):
                raise _field_type_error(
                    f"{path}.{name}",
                    "数组",
                    fix=f"direct 连接必须提供属性 UUID 数组 {name}（或改用 mapping_table 传入 dataset_id/source_columns/target_columns）",
                )
        return False

    if join_kind == "mapping_table":
        if present_direct:
            bad = sorted(present_direct)
            raise ServiceError(
                f"mapping_table 连接不支持字段 {', '.join(bad)}",
                code="VALIDATION_FAILED",
                status_code=422,
                details={
                    "errors": [
                        {
                            "path": f"{path}/{bad[0]}",
                            "code": "extra_forbidden",
                            "message": f"mapping_table 连接不能填写 {', '.join(bad)}",
                            "fix": "mapping_table 请仅填 dataset_id、source_columns、target_columns（及可选 source_key/target_key）",
                        }
                    ]
                },
            )
        if node.get("dataset_id") is None:
            raise ServiceError(
                f"字段 {path}.dataset_id 缺失",
                code="VALIDATION_FAILED",
                status_code=422,
                details={
                    "errors": [
                        {
                            "path": f"{path}/dataset_id",
                            "code": "missing_field",
                            "message": "mapping_table 连接缺少必填字段 dataset_id",
                            "fix": "请传入映射数据集（或复用的源表数据集）的 UUID 或 client_ref",
                        }
                    ]
                },
            )
        for col_field in ("source_columns", "target_columns"):
            cols = node.get(col_field)
            if not isinstance(cols, list) or not cols or not all(isinstance(c, str) and c for c in cols):
                raise _field_type_error(
                    f"{path}.{col_field}",
                    "非空列名字符串数组",
                    fix=f"请在 {col_field} 中提供按顺序排列的非空列名数组",
                )
        needs_inference = False
        for side in ("source_key", "target_key"):
            if side not in node:
                needs_inference = True
                continue
            key_node = node[side]
            if not isinstance(key_node, dict):
                raise _field_type_error(
                    f"{path}.{side}",
                    "对象",
                    fix=f"{side} 可省略由平台推断，或填写 {{\"kind\": \"mapping_key\"}} / {{\"kind\": \"properties\", \"property_ids\": [...]}}",
                )
            key_kind = key_node.get("kind")
            if key_kind not in ("mapping_key", "properties"):
                raise _field_type_error(
                    f"{path}.{side}.kind",
                    "'mapping_key' 或 'properties'",
                    fix=f"{side} 可省略由平台推断，或将 kind 设为 'mapping_key' 或 'properties'",
                )
            if key_kind == "properties" and not isinstance(key_node.get("property_ids"), list):
                raise _field_type_error(
                    f"{path}.{side}.property_ids",
                    "数组",
                    fix=f"{side}.kind='properties' 时必须提供属性 UUID 数组 property_ids",
                )
        return needs_inference

    raise _field_type_error(
        f"{path}.kind",
        "'direct' 或 'mapping_table'",
        fix=_MINIMAL_JOIN_FIX,
    )


def _normalize_column_ref(
    value: Any,
    *,
    path: str,
    metric_dataset_id: Any,
    allow_none: bool,
) -> None:
    if value is None:
        if allow_none:
            return
        raise _field_type_error(
            path,
            "对象",
            fix='请改为最小列引用对象 {"column": "列名"}（与指标同数据集时可省略 dataset_id）',
        )
    if isinstance(value, str):
        raise ServiceError(
            f"字段 {path} 必须是列引用对象，不能传裸字符串 {value!r}",
            code="VALIDATION_FAILED",
            status_code=422,
            details={
                "errors": [
                    {
                        "path": path,
                        "code": "invalid_column_reference",
                        "message": f"字段 {path} 必须是列引用对象，不能传裸字符串 {value!r}",
                        "fix": f'请改为最小列引用对象 {{"column": "{value}"}}（与指标同数据集时可省略 dataset_id）',
                    }
                ]
            },
        )
    if not isinstance(value, dict):
        raise _field_type_error(
            path,
            "对象或 null" if allow_none else "对象",
            fix='请改为最小列引用对象 {"column": "列名"}（与指标同数据集时可省略 dataset_id）',
        )
    if value.get("dataset_id") is None and metric_dataset_id is not None:
        value["dataset_id"] = deepcopy(metric_dataset_id)


def _check_metric_after_refs(value: dict[str, Any]) -> None:
    kind = value.get("kind")
    if kind not in ("simple", "expression"):
        return
    metric_ds = value.get("dataset_id")
    if kind == "simple" and value.get("aggregation") == "count" and value.get("measure") is not None:
        msg = "aggregation='count' 统计行数，不能指定 measure"
        raise ServiceError(
            msg,
            code="VALIDATION_FAILED",
            status_code=422,
            details={
                "errors": [
                    {
                        "path": "measure",
                        "code": "count_with_measure",
                        "message": msg,
                        "fix": "请明确计数口径：数行请删除 measure；去重计数请改 aggregation='count_distinct' 并保留 measure；排空计数请改用 kind='expression'（如 COUNT(列名)）",
                        "candidates": ["count_distinct", "expression"],
                    }
                ]
            },
        )
    if not isinstance(metric_ds, str):
        return
    for name in ("measure", "time_field"):
        ref = value.get(name)
        if isinstance(ref, dict) and ref.get("dataset_id") is not None and ref["dataset_id"] != metric_ds:
            msg = f"字段 {name}.dataset_id 必须与指标所属 dataset_id 一致"
            raise ServiceError(
                msg,
                code="VALIDATION_FAILED",
                status_code=422,
                details={
                    "errors": [
                        {
                            "path": f"{name}/dataset_id",
                            "code": "dataset_mismatch",
                            "message": msg,
                            "fix": f"请省略 {name}.dataset_id，或填写与指标一致的 {metric_ds}",
                        }
                    ]
                },
            )
    for idx, cond in enumerate(value.get("filters") or ()):
        if not isinstance(cond, dict):
            continue
        col = cond.get("column")
        if isinstance(col, dict) and col.get("dataset_id") is not None and col["dataset_id"] != metric_ds:
            msg = f"字段 filters[{idx}].column.dataset_id 必须与指标所属 dataset_id 一致"
            raise ServiceError(
                msg,
                code="VALIDATION_FAILED",
                status_code=422,
                details={
                    "errors": [
                        {
                            "path": f"filters/{idx}/column/dataset_id",
                            "code": "dataset_mismatch",
                            "message": msg,
                            "fix": f"请省略 filters[{idx}].column.dataset_id，或填写与指标一致的 {metric_ds}",
                        }
                    ]
                },
            )


def _validate_container_shapes(kind: str, value: dict[str, Any]) -> bool:
    """Validate nested container shapes before ``walk_references`` traverses them.

    Returns True when a ``link_type`` or ``mapping`` has omitted ``data_join`` keys
    that require batch-final inference.
    """
    needs_join_inference = False
    if "evidence" in value:
        _require_list_of_dicts(value["evidence"], "evidence")

    if kind == "object_type":
        if "derived_by" in value:
            for i, branch in enumerate(_require_list_of_dicts(value["derived_by"], "derived_by")):
                if "conditions" in branch:
                    for j, cond in enumerate(
                        _require_list_of_dicts(branch["conditions"], f"derived_by[{i}].conditions")
                    ):
                        path_node = cond.get("path")
                        if not isinstance(path_node, dict):
                            raise _field_type_error(
                                f"derived_by[{i}].conditions[{j}].path", "对象"
                            )
                        if "links" in path_node:
                            _require_list_of_dicts(
                                path_node["links"],
                                f"derived_by[{i}].conditions[{j}].path.links",
                            )
                        _check_condition_operator_and_values(
                            cond, f"derived_by/{i}/conditions/{j}"
                        )
    elif kind == "link_type":
        if "data_join" in value:
            needs_join_inference = _validate_data_join_shape(
                value["data_join"], "data_join", allow_none=True
            )
    elif kind == "metric":
        metric_ds = value.get("dataset_id") if value.get("kind") in ("simple", "expression") else None
        for name in ("measure", "time_field"):
            if name in value:
                _normalize_column_ref(
                    value[name], path=name, metric_dataset_id=metric_ds, allow_none=True
                )
        if "filters" in value:
            for i, cond in enumerate(_require_list_of_dicts(value["filters"], "filters")):
                _normalize_column_ref(
                    cond.get("column"),
                    path=f"filters[{i}].column",
                    metric_dataset_id=metric_ds,
                    allow_none=False,
                )
                _check_condition_operator_and_values(cond, f"filters/{i}")
    elif kind == "mapping":
        if "sources" in value:
            _require_list_of_dicts(value["sources"], "sources")
        if "inherited_link_bindings" in value:
            inherited = value["inherited_link_bindings"]
            if isinstance(inherited, list):
                for i, entry in enumerate(inherited):
                    if not isinstance(entry, dict):
                        raise _field_type_error(f"inherited_link_bindings[{i}]", "对象")
                    if "link_type_id" not in entry or "data_join" not in entry:
                        raise _field_type_error(
                            f"inherited_link_bindings[{i}]",
                            "包含 link_type_id 和 data_join 的对象",
                        )
                    if not isinstance(entry["link_type_id"], (str, dict)):
                        raise _field_type_error(
                            f"inherited_link_bindings[{i}].link_type_id",
                            "UUID 字符串或 client_ref 对象",
                        )
                    if _validate_data_join_shape(
                        entry["data_join"],
                        f"inherited_link_bindings[{i}].data_join",
                        allow_none=False,
                    ):
                        needs_join_inference = True
            elif isinstance(inherited, dict):
                for key, binding in inherited.items():
                    if _validate_data_join_shape(
                        binding, f"inherited_link_bindings.{key}", allow_none=False
                    ):
                        needs_join_inference = True
            else:
                raise _field_type_error("inherited_link_bindings", "数组或对象")
    elif kind == "action":
        if "parameters" in value:
            _require_list_of_dicts(value["parameters"], "parameters")
        if "effects" in value:
            _require_list_of_dicts(value["effects"], "effects")
    return needs_join_inference


def _parse_ops(
    ops: list[DraftChangeOp | dict[str, Any]],
    existing: dict[str, tuple[str, dict[str, Any]]],
    instance_entries: dict[str, dict[str, Any]],
    *,
    lookup,
    actor: str,
    now,
    preserve_manual_evidence: bool = False,
) -> tuple[list[ParsedItem], list[dict[str, Any]], set[int]]:
    """Validate and resolve typed ops into ``ParsedItem`` list, noop records, and pending join ordinals."""
    parsed_ops: list[DraftChangeOp] = []
    for index, raw in enumerate(ops):
        try:
            op = raw if isinstance(raw, DraftChangeOp) else DraftChangeOp.model_validate(raw)
        except ValidationError as exc:
            details = [
                _format_pydantic_error(err, raw, op_index=index, scope="op")
                for err in exc.errors()[:10]
            ]
            raise ServiceError(
                f"第 {index + 1} 项修改格式无效：{exc}",
                code="VALIDATION_FAILED",
                status_code=422,
                details={"op_index": index, "errors": details},
            ) from exc
        parsed_ops.append(op)

    refs: dict[str, int] = {}
    targets: dict[int, str] = {}
    befores: dict[int, dict[str, Any] | None] = {}
    hashes: dict[int, str | None] = {}

    for n, op in enumerate(parsed_ops):
        if op.client_ref:
            if op.client_ref in refs:
                raise _with_op_index(
                    ServiceError(
                        f"client_ref {op.client_ref} 重复",
                        code="CLIENT_REF_DUPLICATE",
                        status_code=422,
                        details={"fix": "同一批次内每个新增元素的 client_ref 必须唯一"},
                    ),
                    n,
                    scope="op",
                    path="client_ref",
                )
            refs[op.client_ref] = n
        if op.operation == "create":
            if op.fields is None:
                raise _with_op_index(
                    ServiceError(
                        "新增操作必须提供 fields",
                        code="OPERATION_SHAPE",
                        status_code=422,
                        details={"fix": "请在 fields 中填写新增元素的定义字段"},
                    ),
                    n,
                    scope="op",
                    path="fields",
                )
            if op.target_id is not None:
                try:
                    tid = str(UUID(op.target_id))
                except ValueError as exc:
                    raise _with_op_index(
                        ServiceError(
                            "新增目标 UUID 格式无效",
                            code="VALIDATION_FAILED",
                            status_code=422,
                            details={"fix": "请传入合法 UUID 或省略 target_id 由平台自动生成"},
                        ),
                        n,
                        scope="op",
                        path="target_id",
                    ) from exc
                if tid in existing:
                    raise _with_op_index(
                        ServiceError(
                            "新增目标已存在",
                            code="TARGET_ALREADY_EXISTS",
                            status_code=422,
                            details={"fix": "如需修改已有元素请改用 operation='patch'，或省略 target_id 新建"},
                        ),
                        n,
                        scope="op",
                        path="target_id",
                    )
                targets[n] = tid
            else:
                targets[n] = str(uuid4())
            befores[n] = None
            hashes[n] = None
        else:
            if not op.target_id:
                raise _with_op_index(
                    ServiceError(
                        "更新或删除操作必须提供 target_id",
                        code="OPERATION_SHAPE",
                        status_code=422,
                        details={"fix": "请先用 search_elements 获取目标 UUID 并填入 target_id"},
                    ),
                    n,
                    scope="op",
                    path="target_id",
                )
            if op.target_id not in existing:
                raise _with_op_index(
                    ServiceError(
                        f"目标不存在：{op.target_id}",
                        code="TARGET_NOT_FOUND",
                        status_code=422,
                        details={"fix": "请用 search_elements 确认当前草稿中存在的目标 UUID"},
                    ),
                    n,
                    scope="op",
                    path="target_id",
                )
            kind_str, current = existing[op.target_id]
            if kind_str != op.target_kind:
                raise _with_op_index(
                    ServiceError(
                        f"目标类型不符：期望 {kind_str}，实际 {op.target_kind}",
                        code="TARGET_KIND_MISMATCH",
                        status_code=422,
                        details={
                            "fix": f"请将 target_kind 改为 '{kind_str}'",
                            "candidates": [kind_str],
                        },
                    ),
                    n,
                    scope="op",
                    path="target_kind",
                )
            if op.operation == "patch":
                if op.fields is None:
                    raise _with_op_index(
                        ServiceError(
                            "更新操作必须提供 fields",
                            code="OPERATION_SHAPE",
                            status_code=422,
                            details={"fix": "请在 fields 中填写要更新的字段"},
                        ),
                        n,
                        scope="op",
                        path="fields",
                    )
                if "id" in op.fields and str(op.fields["id"]) != op.target_id:
                    raise _with_op_index(
                        ServiceError(
                            "不能修改元素 id",
                            code="VALIDATION_FAILED",
                            status_code=422,
                            details={"fix": "请从 fields 中移除 id 字段"},
                        ),
                        n,
                        scope="fields",
                        path="id",
                    )
            elif op.fields is not None:
                raise _with_op_index(
                    ServiceError(
                        "删除操作不能提供 fields",
                        code="OPERATION_SHAPE",
                        status_code=422,
                        details={"fix": "删除操作只需提供 operation、target_kind 和 target_id，请移除 fields"},
                    ),
                    n,
                    scope="op",
                    path="fields",
                )
            targets[n] = op.target_id
            befores[n] = deepcopy(current)
            if kind_str in INSTANCE_KINDS:
                hashes[n] = instance_hash(current, instance_entries[op.target_id]["revision"])
            else:
                hashes[n] = element_sha256(
                    current, collection=COLLECTIONS[ElementKind(kind_str)]
                )

    if len(set(targets.values())) != len(targets):
        raise ServiceError(
            "同一次写入不能重复作用于同一目标",
            code="TARGET_DUPLICATE",
            status_code=422,
            details={"fix": "请将针对同一 target_id 的修改合并为一条操作"},
        )

    item_ids = [str(uuid4()) for _ in parsed_ops]
    all_ids = set(existing) | set(targets.values())
    items: list[ParsedItem] = []
    noops: list[dict[str, Any]] = []
    pending_join_ordinals: set[int] = set()

    for n, op in enumerate(parsed_ops):
        deps: set[str] = set()

        def resolve(value, n=n, deps=deps):
            if isinstance(value, dict):
                if "client_ref" not in value or set(value) != {"client_ref"}:
                    raise ServiceError(
                        f"无效的 client_ref 引用：{value}",
                        code="VALIDATION_FAILED",
                        status_code=422,
                        details={"fix": '请使用 {"client_ref": "本批新增元素的client_ref"} 或已有 UUID'},
                    )
                ref = value["client_ref"]
                if ref not in refs or parsed_ops[refs[ref]].operation != "create":
                    known_refs = [r for r, idx in refs.items() if parsed_ops[idx].operation == "create"]
                    raise ServiceError(
                        f"未知新增引用 {ref}",
                        code="CLIENT_REF_UNKNOWN",
                        status_code=422,
                        details={
                            "fix": "请引用同一批次中 operation='create' 操作声明的 client_ref",
                            **(
                                {"candidates": rank_candidates(ref, known_refs)}
                                if known_refs
                                else {}
                            ),
                        },
                    )
                target_index = refs[ref]
                if target_index != n:
                    deps.add(item_ids[target_index])
                return targets[target_index]
            if not isinstance(value, str):
                raise ServiceError(
                    f"引用字段类型无效：{value!r}",
                    code="VALIDATION_FAILED",
                    status_code=422,
                    details={
                        "errors": [
                            {
                                "path": "reference",
                                "code": "invalid_reference",
                                "message": "期望 UUID 字符串或 client_ref 对象",
                                "fix": '请传入已有元素的 UUID 字符串，或本批新建元素的 {"client_ref": "..."}',
                            }
                        ]
                    },
                )
            if value not in all_ids:
                raise ServiceError(
                    f"未知引用 {value}",
                    code="REFERENCE_UNKNOWN",
                    status_code=422,
                    details={"fix": "请用 search_elements 核对草稿中存在的 UUID，或改用本批新建元素的 client_ref"},
                )
            return value

        after: dict[str, Any] | None = None
        needs_join_inference = False
        try:
            if op.operation == "create":
                raw_after = deepcopy(op.fields)
                raw_after["id"] = targets[n]
                needs_join_inference = _validate_container_shapes(op.target_kind, raw_after)
                after = walk_references(op.target_kind, raw_after, resolve)
            elif op.operation == "patch":
                merged = {**deepcopy(befores[n]), **deepcopy(op.fields)}
                merged["id"] = targets[n]
                needs_join_inference = _validate_container_shapes(op.target_kind, merged)
                after = walk_references(op.target_kind, merged, resolve)
            if after is not None:
                if op.target_kind == "metric":
                    _check_metric_after_refs(after)
                _prepare_evidence(
                    targets[n],
                    befores[n],
                    after,
                    lookup=lookup,
                    actor=actor,
                    now=now,
                    preserve_manual_evidence=preserve_manual_evidence,
                )
                if needs_join_inference:
                    # Validate all non-data_join fields immediately so syntax/field errors report now;
                    # data_join keys will be inferred against the batch-final candidate draft.
                    sanitized = deepcopy(after)
                    if op.target_kind == "link_type":
                        saved_join = sanitized["data_join"]
                        sanitized["data_join"] = None
                        validated = _validate_element(op.target_kind, sanitized)
                        validated["data_join"] = saved_join
                    else:
                        saved_inherited = sanitized.get("inherited_link_bindings", {})
                        sanitized["inherited_link_bindings"] = {}
                        validated = _validate_element(op.target_kind, sanitized)
                        validated["inherited_link_bindings"] = saved_inherited
                    after = validated
                    pending_join_ordinals.add(n)
                else:
                    after = _validate_element(op.target_kind, after)
        except EvidenceError as exc:
            raise _with_op_index(
                ServiceError(
                    str(exc),
                    code=exc.code,
                    status_code=422,
                    details={"fix": "请核对材料证据的 material_id、起止行号及引文，或保留已有人工证据不变"},
                ),
                n,
                path="evidence",
            ) from exc
        except ValidationError as exc:
            details = [
                _format_pydantic_error(err, after, target_kind=op.target_kind, op_index=n, scope="fields")
                for err in exc.errors()[:10]
            ]
            raise ServiceError(
                f"元素校验失败：{exc}",
                code="VALIDATION_FAILED",
                status_code=422,
                details={"op_index": n, "errors": details},
            ) from exc
        except ServiceError as exc:
            raise _with_op_index(exc, n) from exc
        except ValueError as exc:
            raise _with_op_index(
                ServiceError(f"元素校验失败：{exc}", code="VALIDATION_FAILED", status_code=422), n
            ) from exc

        if not needs_join_inference and op.operation == "patch" and canonical(befores[n]) == canonical(after):
            noops.append(
                {
                    "operation": "patch",
                    "target_kind": op.target_kind,
                    "target_id": targets[n],
                    "client_ref": op.client_ref,
                }
            )
            continue

        internal_op = "update" if op.operation == "patch" else op.operation
        expected_inst_rev = (
            instance_entries[targets[n]]["revision"]
            if op.target_kind in INSTANCE_KINDS and op.operation != "create"
            else None
        )
        items.append(
            ParsedItem(
                id=item_ids[n],
                ordinal=n,
                client_ref=op.client_ref,
                operation=internal_op,
                target_kind=op.target_kind,
                target_id=targets[n],
                expected_target_hash=hashes[n],
                before=befores[n],
                after=after,
                field_changes=(
                    field_changes(befores[n], after)
                    if not needs_join_inference and befores[n] and after
                    else []
                ),
                evidence=[],
                reason=op.reason,
                fingerprint=item_fingerprint(internal_op, op.target_kind, targets[n], after),
                depends_on=sorted(deps),
                expected_instance_revision=expected_inst_rev,
            )
        )

    return items, noops, pending_join_ordinals


def _resolve_pending_data_joins(
    db: Session,
    workspace_id: str,
    before_combined: dict[str, Any],
    items: list[ParsedItem],
    pending_join_ordinals: set[int],
) -> list[ParsedItem]:
    """Infer omitted ``source_key``/``target_key`` on mapping_table joins against the batch-final candidate draft."""
    temp_draft = build_temp_candidate_draft(
        before_combined,
        [
            {
                "target_kind": item.target_kind,
                "target_id": item.target_id,
                "after": item.after,
                "pending_join": item.ordinal in pending_join_ordinals,
            }
            for item in items
        ],
    )
    synced_tables = load_workspace_synced_tables(db, workspace_id)
    table_meta = match_dataset_tables(temp_draft, synced_tables)
    index = draft_index(temp_draft)

    final_items: list[ParsedItem] = []
    for item in items:
        if item.ordinal not in pending_join_ordinals or item.after is None:
            final_items.append(item)
            continue
        try:
            if item.target_kind == "link_type":
                join = item.after.get("data_join")
                if isinstance(join, dict) and join.get("kind") == "mapping_table":
                    src_type = UUID(item.after["source_type_id"])
                    tgt_type = UUID(item.after["target_type_id"])
                    ds_id = UUID(join["dataset_id"])
                    if join.get("source_key") is None:
                        join["source_key"] = infer_mapping_table_side_key(
                            temp_draft,
                            index,
                            side="source",
                            endpoint_type_id=src_type,
                            join_dataset_id=ds_id,
                            join_columns=join["source_columns"],
                            table_meta=table_meta,
                            path_prefix="data_join",
                        )
                    if join.get("target_key") is None:
                        join["target_key"] = infer_mapping_table_side_key(
                            temp_draft,
                            index,
                            side="target",
                            endpoint_type_id=tgt_type,
                            join_dataset_id=ds_id,
                            join_columns=join["target_columns"],
                            table_meta=table_meta,
                            path_prefix="data_join",
                        )
            elif item.target_kind == "mapping":
                src_type = UUID(item.after["type_id"])
                for link_id_str, join in (item.after.get("inherited_link_bindings") or {}).items():
                    if not isinstance(join, dict) or join.get("kind") != "mapping_table":
                        continue
                    if join.get("source_key") is not None and join.get("target_key") is not None:
                        continue
                    prefix = f"inherited_link_bindings/{link_id_str}"
                    link = index.links.get(UUID(link_id_str))
                    if link is None:
                        raise ServiceError(
                            f"继承关系 {link_id_str} 不存在",
                            code="VALIDATION_FAILED",
                            status_code=422,
                            details={
                                "errors": [
                                    {
                                        "path": prefix,
                                        "code": "reference_unknown",
                                        "message": f"继承关系 {link_id_str} 不存在",
                                        "fix": "请传入虚拟祖先上存在的关系 UUID",
                                    }
                                ]
                            },
                        )
                    ds_id = UUID(join["dataset_id"])
                    if join.get("source_key") is None:
                        join["source_key"] = infer_mapping_table_side_key(
                            temp_draft,
                            index,
                            side="source",
                            endpoint_type_id=src_type,
                            join_dataset_id=ds_id,
                            join_columns=join["source_columns"],
                            table_meta=table_meta,
                            path_prefix=prefix,
                        )
                    if join.get("target_key") is None:
                        join["target_key"] = infer_mapping_table_side_key(
                            temp_draft,
                            index,
                            side="target",
                            endpoint_type_id=link.target_type_id,
                            join_dataset_id=ds_id,
                            join_columns=join["target_columns"],
                            table_meta=table_meta,
                            path_prefix=prefix,
                        )
            item.after = _validate_element(item.target_kind, item.after)
        except ValidationError as exc:
            details = [
                _format_pydantic_error(
                    err, item.after, target_kind=item.target_kind, op_index=item.ordinal, scope="fields"
                )
                for err in exc.errors()[:10]
            ]
            raise ServiceError(
                f"元素校验失败：{exc}",
                code="VALIDATION_FAILED",
                status_code=422,
                details={"op_index": item.ordinal, "errors": details},
            ) from exc
        except ServiceError as exc:
            raise _with_op_index(exc, item.ordinal) from exc
        except ValueError as exc:
            raise _with_op_index(
                ServiceError(f"元素校验失败：{exc}", code="VALIDATION_FAILED", status_code=422),
                item.ordinal,
            ) from exc

        if item.operation == "update" and item.before is not None and canonical(item.before) == canonical(item.after):
            continue
        item.field_changes = (
            field_changes(item.before, item.after) if item.before and item.after else []
        )
        item.fingerprint = item_fingerprint(item.operation, item.target_kind, item.target_id, item.after)
        final_items.append(item)
    return final_items


def _propagate_descendants(
    roots: set[str], children_by_parent: dict[str, set[str]]
) -> set[str]:
    result = set(roots)
    frontier = list(roots)
    while frontier:
        parent = frontier.pop()
        for child in children_by_parent.get(parent, ()):
            if child not in result:
                result.add(child)
                frontier.append(child)
    return result


def _affected_staged_instance_ids(
    before_defs: dict[str, Any],
    after_defs: dict[str, Any],
    changed_defs: list[tuple[str, str, dict[str, Any] | None, dict[str, Any] | None]],
    baseline: dict[str, Any],
    deleted_ids: set[str],
) -> tuple[set[str], set[str]]:
    """Return ``(affected_object_ids, affected_link_ids)`` among staged instances
    referencing definitions touched by this write (fix2 #4).

    Unrelated pre-existing broken staged instances are excluded here so they do not
    block unrelated saves; publish checks still validate all instances."""
    if not changed_defs:
        return set(), set()

    children_by_parent: dict[str, set[str]] = defaultdict(set)
    prop_owners_by_vt: dict[str, set[str]] = defaultdict(set)
    for defs in (before_defs, after_defs):
        for obj in defs.get("object_types", []):
            if obj.get("extends"):
                children_by_parent[str(obj["extends"])].add(str(obj["id"]))
        for prop in defs.get("properties", []):
            if prop.get("value_type_id") and prop.get("owner_type_id"):
                prop_owners_by_vt[str(prop["value_type_id"])].add(str(prop["owner_type_id"]))

    affected_obj_types: set[str] = set()
    hierarchy_obj_types: set[str] = set()
    affected_link_types: set[str] = set()

    for kind, tid, before, after in changed_defs:
        if kind == "object_type":
            extends_changed = (before or {}).get("extends") != (after or {}).get("extends")
            if after is None or extends_changed:
                affected_obj_types.add(tid)
                hierarchy_obj_types.add(tid)
            if before is None or after is None or extends_changed:
                for snap in (before, after):
                    if snap and snap.get("extends"):
                        affected_obj_types.add(str(snap["extends"]))
        elif kind == "property":
            for snap in (before, after):
                if snap and snap.get("owner_type_id"):
                    affected_obj_types.add(str(snap["owner_type_id"]))
        elif kind == "value_type":
            affected_obj_types.update(prop_owners_by_vt.get(tid, ()))
        elif kind == "mapping":
            for snap in (before, after):
                if snap and snap.get("type_id"):
                    affected_obj_types.add(str(snap["type_id"]))
        elif kind == "link_type":
            affected_link_types.add(tid)

    affected_obj_types = _propagate_descendants(affected_obj_types, children_by_parent)
    hierarchy_obj_types = _propagate_descendants(hierarchy_obj_types, children_by_parent)

    obj_type_by_id = {
        entry["target_id"]: str(entry["element"].get("type_id", ""))
        for entry in baseline.get("items", [])
        if entry["target_kind"] == "material_object"
    }
    affected_object_ids: set[str] = set()
    affected_link_ids: set[str] = set()
    for entry in baseline.get("items", []):
        tid = entry["target_id"]
        if entry["state"] != "staged" or tid in deleted_ids:
            continue
        el = entry["element"]
        if entry["target_kind"] == "material_object":
            if str(el.get("type_id", "")) in affected_obj_types:
                affected_object_ids.add(tid)
        elif entry["target_kind"] == "material_link" and (
            str(el.get("type_id", "")) in affected_link_types
            or obj_type_by_id.get(str(el.get("source_id", "")), "") in hierarchy_obj_types
            or obj_type_by_id.get(str(el.get("target_id", "")), "") in hierarchy_obj_types
        ):
            affected_link_ids.add(tid)
    return affected_object_ids, affected_link_ids


def _validate_instance_structures(
    model: OntologyDraft,
    before_defs: dict[str, Any],
    candidate: dict[str, Any],
    items: list[ParsedItem],
    baseline: dict[str, Any],
) -> None:
    """Structural (lenient) instance validation: reject unknown types/properties/endpoints.

    Checks directly touched instances plus only staged instances affected by
    definitions changed or deleted in this write (fix #2, fix2 #4)."""
    deleted = {i.target_id for i in items if i.operation == "delete"}
    changed_obj_ids = {
        i.target_id
        for i in items
        if i.target_kind == "material_object" and i.operation != "delete"
    }
    changed_link_ids = {
        i.target_id
        for i in items
        if i.target_kind == "material_link" and i.operation != "delete"
    }
    changed_defs = [
        (i.target_kind, i.target_id, i.before, i.after)
        for i in items
        if i.target_kind not in INSTANCE_KINDS
    ]
    affected_staged_objs, affected_staged_links = _affected_staged_instance_ids(
        before_defs, definitions(candidate), changed_defs, baseline, deleted
    )
    check_obj_ids = changed_obj_ids | affected_staged_objs
    check_link_ids = changed_link_ids | affected_staged_links
    if not check_obj_ids and not check_link_ids:
        return
    objects = {o["id"]: o for o in candidate.get("material_objects", [])}
    links = [
        link
        for link in candidate.get("material_links", [])
        if (
            link["id"] in check_link_ids
            or {link["source_id"], link["target_id"]} & changed_obj_ids
        )
        and not {link["source_id"], link["target_id"]} & deleted
    ]
    ids = (check_obj_ids & set(objects)) | {
        end for link in links for end in (link["source_id"], link["target_id"])
    }
    validate_instances(model, [objects[key] for key in ids if key in objects], links)


def _completeness_issues_for_items(
    model: OntologyDraft,
    candidate: dict[str, Any],
    items: list[ParsedItem],
    dataset_issues: list[dict[str, str]],
) -> tuple[list[dict[str, str]], list[str]]:
    """Collect non-blocking completeness issues only for elements touched by this write."""
    issues = list(dataset_issues)
    def_changes = [
        Change(i.target_kind, i.target_id, i.after, i.before)
        for i in items
        if i.target_kind not in INSTANCE_KINDS
    ]
    if def_changes:
        issues.extend(definition_issue_entries(model, def_changes))

    deleted = {i.target_id for i in items if i.operation == "delete"}
    touched_objects = {
        i.target_id
        for i in items
        if i.target_kind == "material_object" and i.operation != "delete"
    }
    touched_links = {
        i.target_id
        for i in items
        if i.target_kind == "material_link" and i.operation != "delete"
    }
    notices: list[str] = []
    if touched_objects or touched_links:
        objects = {o["id"]: o for o in candidate.get("material_objects", [])}
        surviving = [
            link
            for link in candidate.get("material_links", [])
            if link["source_id"] in objects
            and link["target_id"] in objects
            and not {link["source_id"], link["target_id"]} & deleted
        ]
        # Deleting or editing an object can affect multiplicity of its surviving links too.
        relevant_links = set(touched_links) | {
            link["id"]
            for link in surviving
            if {link["source_id"], link["target_id"]} & touched_objects
        }
        inst_issues, notices = instance_accept_checks(
            model, objects, surviving, touched_objects, relevant_links
        )
        issues.extend(inst_issues)
    return issues, notices


def apply_changes(
    db: Session,
    session: ModelingSessionRecord,
    ops: list[DraftChangeOp | dict[str, Any]],
    actor: str,
    *,
    settings=None,
    actor_kind: ActorKind = "human",
    expected_session_revision: int | None = None,
    atomic_group_all: bool = False,
    preserve_manual_evidence: bool = False,
    commit: bool = True,
) -> dict[str, Any]:
    """Apply typed create/patch/delete ops directly to a session draft in one transaction.

    Structural errors reject the whole call (422/409). Completeness issues
    (definitions, unsynced tables, strict instance values, multiplicity, rules)
    are returned in ``issues`` without rejecting (MM-01, MM-02). All instances
    are kept staged until the session publishes (AI-11).
    """
    resolved_settings = settings if settings is not None else get_settings()
    workspace_id = session.workspace_id
    session_id = session.id

    with serialized_session(db, workspace_id, session_id) as locked:
        if expected_session_revision is not None and locked.revision != expected_session_revision:
            raise ConflictError("草稿已更新，请重新打开后再保存", code="SESSION_REVISION_CHANGED")
        if not ops:
            return {
                "written": [],
                "issues": [],
                "notices": [],
                "session_revision": locked.revision,
            }

        now = utc_now()
        baseline = instance_store.baseline(db, workspace_id, session_id)
        before_combined = combined_snapshot(locked.draft_json, baseline)
        existing = _snapshot_elements(before_combined)
        instance_entries = {e["target_id"]: e for e in baseline.get("items", [])}
        lookup = material_lookup(db, resolved_settings, workspace_id)

        op_index_by_target_id: dict[str, int] = {}
        try:
            items, _noops, pending_join_ordinals = _parse_ops(
                ops,
                existing,
                instance_entries,
                lookup=lookup,
                actor=actor,
                now=now,
                preserve_manual_evidence=preserve_manual_evidence,
            )
            if not items:
                return {
                    "written": [],
                    "issues": [],
                    "notices": [],
                    "session_revision": locked.revision,
                }
            op_index_by_target_id = {item.target_id: item.ordinal for item in items}
            if pending_join_ordinals:
                items = _resolve_pending_data_joins(
                    db, workspace_id, before_combined, items, pending_join_ordinals
                )
                if not items:
                    return {
                        "written": [],
                        "issues": [],
                        "notices": [],
                        "session_revision": locked.revision,
                    }
                op_index_by_target_id = {item.target_id: item.ordinal for item in items}
            if atomic_group_all and len(items) > 1:
                group = str(uuid4())
                for item in items:
                    item.atomic_group_id = group
                _unfold_groups(items)

            # Reconcile evidence ownership/immutability against before state and re-dump
            # to canonical Pydantic JSON (e.g. Z timestamps) so change_events.after matches
            # instance_store.content() during undo comparison.
            for item in items:
                if item.after is not None and item.target_kind in INSTANCE_KINDS:
                    reconciled = instance_store.reconcile_evidence(
                        item.before,
                        item.after,
                        item.target_kind,
                        lookup=lookup,
                        actor=actor,
                        now=now,
                    )
                    item.after = (
                        TypeAdapter(ELEMENT_MODELS[ElementKind(item.target_kind)])
                        .validate_python(reconciled)
                        .model_dump(mode="json")
                    )

            candidate = apply_items(before_combined, items)
            checked_defs = definitions(candidate)
            checked_defs = reconcile_draft_evidence(
                definitions(before_combined),
                checked_defs,
                lookup=lookup,
                actor_id=actor,
                now=now,
                preserve_manual_evidence=preserve_manual_evidence,
            )
            dataset_issues = _check_datasets_for_write(
                db, workspace_id, definitions(before_combined), checked_defs
            )
            normalized = {
                e["id"]: e for c in COLLECTIONS.values() for e in checked_defs.get(c, [])
            }
            for item in items:
                if item.after is not None and item.target_kind not in INSTANCE_KINDS:
                    item.after = normalized[item.target_id]

            group_items(
                before_combined, items, references_resolved=True, validate_per_group="mutations"
            )
            candidate = apply_items(before_combined, items)
            model = read_only_index(OntologyDraft.model_validate(definitions(candidate)))
            _no_required_rules(model, items)
            _validate_instance_structures(
                model, definitions(before_combined), candidate, items, baseline
            )
            check_batch_evidence(db, workspace_id, before_combined, candidate, items, lookup)
            check_identities(db, workspace_id, element_kinds(candidate))

            issues, notices = _completeness_issues_for_items(
                model, candidate, items, dataset_issues
            )

            # Persist definitions + staged instances + change_events in one transaction.
            new_revision = locked.revision + 1
            final_defs = model.model_dump(mode="json")
            final_by_id = {
                e["id"]: e for c in COLLECTIONS.values() for e in final_defs.get(c, [])
            }
            for item in items:
                if item.after is not None and item.target_kind not in INSTANCE_KINDS:
                    item.after = final_by_id[item.target_id]
            expected_rev = (
                expected_session_revision
                if expected_session_revision is not None
                else locked.revision
            )
            changed = db.execute(
                update(ModelingSessionRecord)
                .where(
                    ModelingSessionRecord.id == locked.id,
                    ModelingSessionRecord.revision == expected_rev,
                )
                .values(
                    draft_json=final_defs,
                    draft_sha256=draft_sha256(final_defs),
                    revision=new_revision,
                    updated_at=now,
                )
            )
            if changed.rowcount != 1:
                raise ConflictError("草稿已更新，请重新打开后再保存", code="SESSION_REVISION_CHANGED")

            # Write instances: object creates/updates -> links -> object deletes.
            # All instances stay staged until publish (AI-11).
            instance_items = sorted(
                (i for i in items if i.target_kind in INSTANCE_KINDS),
                key=lambda item: (
                    2
                    if item.target_kind == "material_object" and item.operation == "delete"
                    else 1
                    if item.target_kind == "material_link"
                    else 0
                ),
            )
            instance_cascades: list[dict[str, Any]] = []
            for item in instance_items:
                instance_store.write(
                    db,
                    workspace_id,
                    session_id,
                    item.target_kind,
                    item.target_id,
                    item.after,
                    expected_revision=item.expected_instance_revision,
                    actor=actor,
                    proposal_item_id=item.id,
                    state="staged" if item.after is not None else None,
                    operation=item.operation,
                    lookup=lookup,
                    model=model,
                    validated=True,
                    reconciled=True,
                    cascades=instance_cascades,
                )

            written: list[dict[str, Any]] = []
            event_by_item_id: dict[str, ChangeEventRecord] = {}
            for item in items:
                draft_action: Literal["added", "updated", "removed"] = (
                    "removed"
                    if item.after is None
                    else ("added" if item.before is None else "updated")
                )
                event = change_log.record_draft_event(
                    db,
                    workspace_id=workspace_id,
                    session_id=session_id,
                    actor_id=actor,
                    actor_kind=actor_kind,
                    action=draft_action,
                    target_kind=item.target_kind,
                    target_id=item.target_id,
                    before=item.before,
                    after=item.after,
                    atomic_group_id=item.atomic_group_id,
                    at=now,
                )
                event_by_item_id[item.id] = event
                written.append(
                    {
                        "event_id": event.id,
                        "operation": "patch" if item.operation == "update" else item.operation,
                        "action": draft_action,
                        "target_kind": item.target_kind,
                        "target_id": item.target_id,
                        "client_ref": item.client_ref,
                        "atomic_group_id": item.atomic_group_id,
                    }
                )

            for cascade in instance_cascades:
                trigger_event = event_by_item_id.get(cascade["proposal_id"])
                change_log.record_draft_event(
                    db,
                    workspace_id=workspace_id,
                    session_id=session_id,
                    actor_id=actor,
                    actor_kind=actor_kind,
                    action=cascade["action"],
                    target_kind=cascade["target_kind"],
                    target_id=cascade["target_id"],
                    before=cascade["before"],
                    after=cascade["after"],
                    cause_id=trigger_event.id if trigger_event else None,
                    atomic_group_id=trigger_event.atomic_group_id if trigger_event else None,
                    at=now,
                )

            db.flush()
            if commit:
                db.commit()
            db.refresh(locked)
            return {
                "written": written,
                "issues": issues,
                "notices": notices,
                "session_revision": locked.revision,
            }
        except EvidenceError as exc:
            if commit:
                db.rollback()
            op_idx = op_index_by_target_id.get(exc.element_id) if exc.element_id else None
            raise _with_op_index(
                ServiceError(
                    str(exc),
                    code=exc.code,
                    status_code=422,
                    details={"fix": "请核对证据 ID、材料行号与归属，不要复用其他元素的证据 ID"},
                ),
                op_idx,
                path="evidence",
            ) from exc
        except ServiceError as exc:
            if commit:
                db.rollback()
            graph_error = exc.details.get("_graph_error")
            if isinstance(graph_error, GraphValidationError):
                expanded, first_op = _expand_graph_errors(graph_error, op_index_by_target_id)
                clean_details = {k: v for k, v in exc.details.items() if k != "_graph_error"}
                if expanded:
                    clean_details["errors"] = expanded
                if first_op is not None:
                    clean_details["op_index"] = first_op
                raise ServiceError(
                    str(exc), code=exc.code, status_code=exc.status_code, details=clean_details
                ) from exc
            if exc.details.get("op_index") is None:
                cands = [*(exc.details.get("target_ids") or ()), exc.details.get("target_id")]
                matched_ops = sorted(
                    {op_index_by_target_id[t] for t in cands if t in op_index_by_target_id}
                )
                if len(matched_ops) == 1:
                    raise _with_op_index(exc, matched_ops[0]) from exc
                if len(matched_ops) > 1:
                    raw_errors = exc.details.get("errors")
                    base_entries = (
                        [e for e in raw_errors if isinstance(e, dict)]
                        if isinstance(raw_errors, list) and raw_errors
                        else [{"path": "", "code": exc.code.lower(), "message": str(exc)}]
                    )
                    tagged = [
                        {**entry, "op_index": oi, "scope": entry.get("scope", "fields")}
                        for oi in matched_ops
                        for entry in base_entries
                    ]
                    raise ServiceError(
                        str(exc),
                        code=exc.code,
                        status_code=exc.status_code,
                        details={**exc.details, "op_index": matched_ops[0], "errors": tagged},
                    ) from exc
            raise
        except (ValidationError, ValueError) as exc:
            if commit:
                db.rollback()
            expanded, first_op = _expand_graph_errors(exc, op_index_by_target_id)
            if expanded:
                details: dict[str, Any] = {"errors": expanded}
                if first_op is not None:
                    details["op_index"] = first_op
                raise ServiceError(
                    "候选图校验未通过：" + str(exc),
                    code="VALIDATION_FAILED",
                    status_code=422,
                    details=details,
                ) from exc
            op_idx = next(
                (op_index_by_target_id[t] for t in _extract_target_ids(exc) if t in op_index_by_target_id),
                None,
            )
            raise _with_op_index(
                ServiceError("候选图校验未通过：" + str(exc), code="VALIDATION_FAILED", status_code=422),
                op_idx,
            ) from exc
        except Exception:
            if commit:
                db.rollback()
            raise


# --- unpublished changes & cascading whole-element undo (MM-03) ---------------


def _last_published_seq(db: Session, workspace_id: str, session_id: str) -> int:
    return (
        db.scalar(
            select(func.max(ChangeEventRecord.seq)).where(
                ChangeEventRecord.workspace_id == workspace_id,
                ChangeEventRecord.session_id == session_id,
                ChangeEventRecord.subject == "version",
                ChangeEventRecord.action == "published",
            )
        )
        or 0
    )


def _utc(dt: datetime) -> datetime:
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def _session_undo_cutoff_name(session_id: str) -> str:
    return f"{SESSION_UNDO_CUTOFF_PREFIX}{session_id}"


def advance_session_undo_cutoff(
    db: Session,
    workspace_id: str,
    session_id: str,
    *,
    at: datetime | None = None,
) -> ChangeLogCutoffRecord:
    """Advance this session's undo boundary past its latest event (fix2 #2).

    Uses the same ``change_log_cutoffs`` mechanism as the global upgrade cutoff:
    edits at or before the boundary stay visible in the unpublished-changes diff
    list without being individually undoable."""
    now = _utc(at) if at is not None else utc_now()
    max_seq = (
        db.scalar(
            select(func.max(ChangeEventRecord.seq)).where(
                ChangeEventRecord.workspace_id == workspace_id,
                ChangeEventRecord.session_id == session_id,
            )
        )
        or 0
    )
    name = _session_undo_cutoff_name(session_id)
    record = db.get(ChangeLogCutoffRecord, name)
    if record is None:
        record = ChangeLogCutoffRecord(name=name, cutoff_at=now, cutoff_seq=max_seq)
        db.add(record)
    else:
        record.cutoff_at = max(_utc(record.cutoff_at), now)
        record.cutoff_seq = max(record.cutoff_seq or 0, max_seq)
    db.flush()
    return record


def _undo_boundaries(
    db: Session, workspace_id: str, session_id: str
) -> tuple[int, datetime | None, int | None, datetime | None]:
    """Return ``(published_seq, upgrade_cutoff_at, session_cutoff_seq, session_cutoff_at)``."""
    published_seq = _last_published_seq(db, workspace_id, session_id)
    upgrade_rec = db.get(ChangeLogCutoffRecord, DRAFT_UNDO_CUTOFF_NAME)
    upgrade_cutoff_at = _utc(upgrade_rec.cutoff_at) if upgrade_rec is not None else None
    session_rec = db.get(ChangeLogCutoffRecord, _session_undo_cutoff_name(session_id))
    session_cutoff_seq = session_rec.cutoff_seq if session_rec is not None else None
    session_cutoff_at = _utc(session_rec.cutoff_at) if session_rec is not None else None
    return published_seq, upgrade_cutoff_at, session_cutoff_seq, session_cutoff_at


def _undoable_event_conditions(
    workspace_id: str,
    session_id: str,
    *,
    published_seq: int,
    upgrade_cutoff_at: datetime | None,
    session_cutoff_seq: int | None,
    session_cutoff_at: datetime | None,
) -> list[Any]:
    """SQL WHERE conditions shared by active-event queries and undoable-event lookups."""
    min_seq = max(published_seq, session_cutoff_seq or 0)
    conditions: list[Any] = [
        ChangeEventRecord.workspace_id == workspace_id,
        ChangeEventRecord.session_id == session_id,
        ChangeEventRecord.subject == "draft",
        ChangeEventRecord.seq > min_seq,
        ChangeEventRecord.undone_at.is_(None),
    ]
    if upgrade_cutoff_at is not None:
        conditions.append(ChangeEventRecord.at > upgrade_cutoff_at)
    if session_cutoff_seq is None and session_cutoff_at is not None:
        conditions.append(ChangeEventRecord.at > session_cutoff_at)
    return conditions


def _check_undo_eligibility(
    event: ChangeEventRecord,
    *,
    published_seq: int,
    upgrade_cutoff_at: datetime | None,
    session_cutoff_seq: int | None,
    session_cutoff_at: datetime | None,
) -> None:
    """Validate that one event is eligible to undo (only after last publish,
    upgrade cutoff, and last merge-conflict resolution)."""
    if event.subject != "draft":
        raise ServiceError("只能撤销草稿层的变更记录", code="CHANGE_NOT_UNDOABLE", status_code=422)
    if event.seq <= published_seq:
        raise ConflictError("该修改已发布，不能撤销", code="CHANGE_ALREADY_PUBLISHED")
    if upgrade_cutoff_at is not None and _utc(event.at) <= upgrade_cutoff_at:
        raise ConflictError("升级前的修改不能逐条撤销", code="CHANGE_PRE_UPGRADE")
    if session_cutoff_seq is not None and event.seq <= session_cutoff_seq:
        raise ConflictError("解决合并冲突之前的修改不能逐条撤销", code="CHANGE_NOT_UNDOABLE")
    if (
        session_cutoff_seq is None
        and session_cutoff_at is not None
        and _utc(event.at) <= session_cutoff_at
    ):
        raise ConflictError("解决合并冲突之前的修改不能逐条撤销", code="CHANGE_NOT_UNDOABLE")
    if event.undone_at is not None:
        raise ConflictError("该修改已撤销", code="CHANGE_ALREADY_UNDONE")


def _active_draft_events(
    db: Session,
    workspace_id: str,
    session_id: str,
    *,
    published_seq: int,
    upgrade_cutoff_at: datetime | None,
    session_cutoff_seq: int | None,
    session_cutoff_at: datetime | None,
) -> list[ChangeEventRecord]:
    conditions = _undoable_event_conditions(
        workspace_id,
        session_id,
        published_seq=published_seq,
        upgrade_cutoff_at=upgrade_cutoff_at,
        session_cutoff_seq=session_cutoff_seq,
        session_cutoff_at=session_cutoff_at,
    )
    return list(
        db.scalars(
            select(ChangeEventRecord)
            .where(*conditions)
            .order_by(ChangeEventRecord.seq.asc(), ChangeEventRecord.id.asc())
        ).all()
    )


def _live_reverse_refs(
    combined: dict[str, Any],
) -> dict[str, list[tuple[str, str, str | None]]]:
    """Return ``target_id -> [(owner_id, path, column), ...]`` on the live draft + instances."""
    reverse: dict[str, list[tuple[str, str, str | None]]] = defaultdict(list)
    try:
        draft_model = CoreDraft.model_validate(definitions(combined))
    except ValidationError:
        return reverse
    all_refs = dict(reference_index(draft_model))
    with suppress(ValueError, KeyError):
        inst_refs = instance_references(
            draft_model,
            combined.get("material_objects", []),
            combined.get("material_links", []),
        )
        all_refs.update(inst_refs)
    for owner_id, refs in all_refs.items():
        owner_str = str(owner_id)
        for ref in refs:
            target_str = str(ref.target_id)
            if owner_str != target_str:
                reverse[target_str].append((owner_str, ref.path, ref.column))
    return reverse


def _direct_reference_ids(kind: str, element: dict[str, Any] | None) -> set[str]:
    """Extract UUID strings referenced by one element snapshot."""
    if not element:
        return set()
    found: set[str] = set()

    def collect(value):
        if isinstance(value, str):
            found.add(value)
        return value

    with suppress(KeyError, TypeError, ValueError):
        walk_references(kind, element, collect)
    return found


def _element_references_target(
    kind: str, element: dict[str, Any] | None, target_id: str
) -> bool:
    if element is None:
        return False
    return target_id in _direct_reference_ids(kind, element)


def _structural_change_affects_ref(
    ev: ChangeEventRecord, ref_path: str, ref_column: str | None
) -> bool:
    """Whether reverting an ``updated`` event can break an element referencing it.

    ``object_type.extends`` changes are validated against the candidate graph
    instead of blanket-cascading every referrer to the type.
    """
    before, after = ev.before or {}, ev.after or {}
    if before.get("name") != after.get("name") and (
        ref_path == "expression" or ref_path.startswith(("derived_by.", "fields.", "values."))
    ):
        return True
    if (
        ev.target_kind == "value_type"
        and before.get("value_kind") != after.get("value_kind")
        and (ref_path == "value_type_id" or ref_path.endswith(".value_type_id"))
    ):
        return True
    if (
        ev.target_kind == "property"
        and before.get("value_kind") != after.get("value_kind")
        and ref_path.startswith("values.")
    ):
        return True
    return (
        ev.target_kind == "dataset"
        and before.get("columns") != after.get("columns")
        and ref_column is not None
    )


def _descendants_inclusive(index: DraftIndex, type_id: UUID) -> list[UUID]:
    """Return ``type_id`` and all its descendants without looping on cycles."""
    seen: set[UUID] = set()
    order: list[UUID] = []
    stack = [type_id]
    while stack:
        current = stack.pop()
        if current in seen or current not in index.objects:
            continue
        seen.add(current)
        order.append(current)
        for child in index.children(current):
            if child.id not in seen:
                stack.append(child.id)
    return order


def _candidate_after_undo(
    current_combined: dict[str, Any],
    selected_ids: set[str],
    by_id: dict[str, ChangeEventRecord],
) -> dict[str, Any]:
    """Apply the oldest selected event's ``before`` snapshot per target onto a copy of the graph."""
    by_target: dict[tuple[str, str], list[ChangeEventRecord]] = defaultdict(list)
    for eid in selected_ids:
        ev = by_id[eid]
        by_target[(ev.target_kind or "", ev.target_id or "")].append(ev)
    candidate = deepcopy(current_combined)
    for (kind, tid), group in by_target.items():
        oldest = min(group, key=lambda e: (e.seq, e.id))
        _apply_element_state(candidate, kind, tid, oldest.before)
    return candidate


def _element_valid_in_candidate(
    kind: str,
    target_id: str,
    candidate_draft: CoreDraft,
    index: DraftIndex,
    objects_by_id: dict[str, dict[str, Any]],
    links_by_id: dict[str, dict[str, Any]],
    *,
    check_object_namespace: bool = False,
) -> bool:
    """Validate one element on a candidate graph without failing on unrelated broken elements."""
    try:
        uid = UUID(target_id)
    except ValueError:
        return False

    try:
        if kind == "object_type":
            obj = index.objects.get(uid)
            if obj is None:
                return True
            seen = {obj.id}
            curr = obj
            while curr.extends is not None:
                if curr.extends not in index.objects or curr.extends in seen:
                    return False
                seen.add(curr.extends)
                curr = index.objects[curr.extends]
            props = index.effective_properties(obj.id)
            if obj.title_property_id is not None and obj.title_property_id not in {
                p.id for p in props
            }:
                return False
            if obj.derived_by:
                _derived(candidate_draft, index, obj)
            if check_object_namespace:
                _names([*props, *index.outgoing_links(obj.id)], "属性与关系共享命名空间")
                identifiers = index.identifier(obj.id)
                if len(identifiers) == 1 and not identifiers[0].unique:
                    return False
                if (
                    obj.extends
                    and index.identifier(obj.extends)
                    and any(p.identifier and p.owner_type_id == obj.id for p in props)
                ):
                    return False
            return True

        if kind == "property":
            prop = index.properties.get(uid)
            if prop is None:
                return True
            if prop.owner_type_id not in index.objects:
                return False
            prop_key = prop.name.casefold()
            for type_id in _descendants_inclusive(index, prop.owner_type_id):
                eff_props = index.effective_properties(type_id)
                out_links = index.outgoing_links(type_id)
                if any(
                    other.id != prop.id and other.name.casefold() == prop_key
                    for other in eff_props
                ):
                    return False
                if any(link.name.casefold() == prop_key for link in out_links):
                    return False
                if prop.identifier:
                    owner = index.objects[type_id]
                    identifiers = index.identifier(type_id)
                    if len(identifiers) == 1 and not identifiers[0].unique:
                        return False
                    if (
                        owner.extends
                        and index.identifier(owner.extends)
                        and any(p.identifier and p.owner_type_id == type_id for p in eff_props)
                    ):
                        return False
            return True

        if kind == "link_type":
            link = index.links.get(uid)
            if link is None:
                return True
            if (
                link.source_type_id not in index.objects
                or link.target_type_id not in index.objects
            ):
                return False
            link_key = link.name.casefold()
            for type_id in _descendants_inclusive(index, link.source_type_id):
                if any(
                    p.name.casefold() == link_key for p in index.effective_properties(type_id)
                ):
                    return False
                if any(
                    other.id != link.id and other.name.casefold() == link_key
                    for other in index.outgoing_links(type_id)
                ):
                    return False
            if link.data_join is not None:
                _join(candidate_draft, index, link, link.data_join)
            return True

        if kind == "rule":
            rule = next((r for r in candidate_draft.rules if r.id == uid), None)
            if rule is None:
                return True
            _rule(candidate_draft, rule)
            return True

        if kind == "mapping":
            mapping = next((m for m in candidate_draft.mappings if m.id == uid), None)
            if mapping is None:
                return True
            obj = index.objects.get(mapping.type_id)
            if obj is None:
                return False
            _mapping(candidate_draft, index, index.mappings_by_type, mapping, obj)
            return True

        if kind == "action":
            action = index.actions.get(uid)
            if action is None:
                return True
            _action(index, action)
            return True

        if kind == "material_object":
            raw = objects_by_id.get(target_id)
            if raw is None:
                return True
            inst = MaterialObject.model_validate(raw)
            if inst.type_id not in index.objects:
                return False
            if index.children(inst.type_id) and inst.type_id not in index.mappings_by_type:
                return False
            eff_props = {p.name: p for p in index.effective_properties(inst.type_id)}
            if set(inst.values) - set(eff_props):
                return False
            for name, val in inst.values.items():
                if val is None or (isinstance(val, str) and not val.strip()):
                    continue
                if not valid_value(eff_props[name].value_kind, val, strict=False):
                    return False
            return True

        if kind == "material_link":
            raw = links_by_id.get(target_id)
            if raw is None:
                return True
            link = MaterialLink.model_validate(raw)
            definition = index.links.get(link.type_id)
            if definition is None:
                return False
            src_raw = objects_by_id.get(str(link.source_id))
            tgt_raw = objects_by_id.get(str(link.target_id))
            if src_raw is None or tgt_raw is None:
                return False
            src_type = UUID(str(src_raw["type_id"]))
            tgt_type = UUID(str(tgt_raw["type_id"]))
            return index.is_a(src_type, definition.source_type_id) and index.is_a(
                tgt_type, definition.target_type_id
            )
    except (ValidationError, ValueError, KeyError):
        return False

    return True


def _extends_undo_cascade_events(
    ev: ChangeEventRecord,
    *,
    selected: set[str],
    by_id: dict[str, ChangeEventRecord],
    events_by_target: dict[str, list[ChangeEventRecord]],
    reverse_refs: dict[str, list[tuple[str, str, str | None]]],
    current_combined: dict[str, Any] | None,
) -> set[str]:
    """Return later events whose elements actually become invalid after reverting ``ev``."""
    target_id = ev.target_id or ""
    if current_combined is None:
        return {
            owner_ev.id
            for owner_id, _path, _col in reverse_refs.get(target_id, ())
            for owner_ev in events_by_target.get(owner_id, ())
            if owner_ev.seq > ev.seq and owner_ev.id not in selected
        }

    candidate_combined = _candidate_after_undo(current_combined, selected, by_id)
    try:
        candidate_draft = CoreDraft.model_validate(definitions(candidate_combined))
    except ValidationError:
        return {
            owner_ev.id
            for owner_id, _path, _col in reverse_refs.get(target_id, ())
            for owner_ev in events_by_target.get(owner_id, ())
            if owner_ev.seq > ev.seq and owner_ev.id not in selected
        }

    candidate_index = DraftIndex(candidate_draft)
    objects_by_id = {o["id"]: o for o in candidate_combined.get("material_objects", [])}
    links_by_id = {lk["id"]: lk for lk in candidate_combined.get("material_links", [])}

    current_cache: tuple[CoreDraft, DraftIndex, dict[str, dict[str, Any]], dict[str, dict[str, Any]]] | None = None

    def _valid_on_current(kind: str, oid: str) -> bool:
        nonlocal current_cache
        if current_cache is None:
            try:
                cur_draft = CoreDraft.model_validate(definitions(current_combined))
            except ValidationError:
                return True
            current_cache = (
                cur_draft,
                DraftIndex(cur_draft),
                {o["id"]: o for o in current_combined.get("material_objects", [])},
                {lk["id"]: lk for lk in current_combined.get("material_links", [])},
            )
        cur_draft, cur_index, cur_objs, cur_links = current_cache
        return _element_valid_in_candidate(
            kind, oid, cur_draft, cur_index, cur_objs, cur_links
        )

    cascaded: set[str] = set()
    for owner_id, owner_events in events_by_target.items():
        if owner_id == target_id:
            continue
        later = [e for e in owner_events if e.seq > ev.seq and e.id not in selected]
        if not later:
            continue
        kind = later[-1].target_kind or ""
        if not kind:
            continue
        extends_changed = kind == "object_type" and any(
            (e.before or {}).get("extends") != (e.after or {}).get("extends") for e in later
        )
        if _element_valid_in_candidate(
            kind,
            owner_id,
            candidate_draft,
            candidate_index,
            objects_by_id,
            links_by_id,
            check_object_namespace=extends_changed,
        ):
            continue
        if kind in INSTANCE_KINDS and not _valid_on_current(kind, owner_id):
            continue

        # Walk back newest-first only as far as needed to restore a valid snapshot.
        for idx in range(len(later) - 1, -1, -1):
            owner_ev = later[idx]
            cascaded.add(owner_ev.id)
            restored = owner_ev.before
            if restored is None:
                break
            remaining_extends_changed = kind == "object_type" and any(
                (e.before or {}).get("extends") != (e.after or {}).get("extends")
                for e in later[:idx]
            )
            if kind == "material_object":
                trial_objs = {**objects_by_id, owner_id: restored}
                if _element_valid_in_candidate(
                    kind, owner_id, candidate_draft, candidate_index, trial_objs, links_by_id
                ):
                    break
            elif kind == "material_link":
                trial_links = {**links_by_id, owner_id: restored}
                if _element_valid_in_candidate(
                    kind, owner_id, candidate_draft, candidate_index, objects_by_id, trial_links
                ):
                    break
            else:
                trial_combined = deepcopy(candidate_combined)
                _apply_element_state(trial_combined, kind, owner_id, restored)
                try:
                    trial_draft = CoreDraft.model_validate(definitions(trial_combined))
                except ValidationError:
                    continue
                if _element_valid_in_candidate(
                    kind,
                    owner_id,
                    trial_draft,
                    DraftIndex(trial_draft),
                    objects_by_id,
                    links_by_id,
                    check_object_namespace=remaining_extends_changed,
                ):
                    break
    return cascaded


def _compute_undo_closure(
    root_event_id: str,
    active_events: list[ChangeEventRecord],
    current_elements: dict[str, tuple[str, dict[str, Any]]],
    reverse_refs: dict[str, list[tuple[str, str, str | None]]],
    current_combined: dict[str, Any] | None = None,
) -> set[str]:
    """Compute the full set of active draft events that must be undone together (MM-03)."""
    by_id = {ev.id: ev for ev in active_events}
    events_by_target: dict[str, list[ChangeEventRecord]] = defaultdict(list)
    events_by_group: dict[str, list[ChangeEventRecord]] = defaultdict(list)
    children_by_cause: dict[str, list[ChangeEventRecord]] = defaultdict(list)
    for ev in active_events:
        if ev.target_id:
            events_by_target[ev.target_id].append(ev)
        if ev.atomic_group_id:
            events_by_group[ev.atomic_group_id].append(ev)
        if ev.cause_id:
            children_by_cause[ev.cause_id].append(ev)

    selected: set[str] = {root_event_id}
    changed = True
    while changed:
        changed = False
        for eid in list(selected):
            ev = by_id[eid]
            # 1. Atomic group peers always undo together.
            if ev.atomic_group_id:
                for peer in events_by_group[ev.atomic_group_id]:
                    if peer.id not in selected:
                        selected.add(peer.id)
                        changed = True
            # 2. Cascade cause links (e.g. deleted object + cascade-deleted links).
            for child in children_by_cause.get(ev.id, ()):
                if child.id not in selected:
                    selected.add(child.id)
                    changed = True
            if ev.cause_id and ev.cause_id in by_id and ev.cause_id not in selected:
                selected.add(ev.cause_id)
                changed = True
            # 3. Any later change on the same element must undo first (including other actors).
            for other in events_by_target.get(ev.target_id or "", ()):
                if (
                    other.target_kind == ev.target_kind
                    and other.seq > ev.seq
                    and other.id not in selected
                ):
                    selected.add(other.id)
                    changed = True
            # 4. Dependents in the live reference graph.
            target_id = ev.target_id or ""
            if ev.action == "added":
                # Undoing creation removes target_id: revert every live referrer
                # back to a snapshot that does not reference target_id.
                for owner_id, _path, _col in reverse_refs.get(target_id, ()):
                    owner_events = events_by_target.get(owner_id, [])
                    for owner_ev in reversed(owner_events):
                        if owner_ev.id in selected:
                            if not _element_references_target(
                                owner_ev.target_kind or "", owner_ev.before, target_id
                            ):
                                break
                            continue
                        selected.add(owner_ev.id)
                        changed = True
                        if not _element_references_target(
                            owner_ev.target_kind or "", owner_ev.before, target_id
                        ):
                            break
            elif ev.action == "updated":
                for owner_id, ref_path, ref_col in reverse_refs.get(target_id, ()):
                    if not _structural_change_affects_ref(ev, ref_path, ref_col):
                        continue
                    for owner_ev in events_by_target.get(owner_id, ()):
                        if owner_ev.seq > ev.seq and owner_ev.id not in selected:
                            selected.add(owner_ev.id)
                            changed = True
                if ev.target_kind == "object_type" and (ev.before or {}).get(
                    "extends"
                ) != (ev.after or {}).get("extends"):
                    for extra_id in _extends_undo_cascade_events(
                        ev,
                        selected=selected,
                        by_id=by_id,
                        events_by_target=events_by_target,
                        reverse_refs=reverse_refs,
                        current_combined=current_combined,
                    ):
                        if extra_id not in selected:
                            selected.add(extra_id)
                            changed = True
            elif ev.action == "removed":
                # Restoring a deleted element also restores any deleted target it references.
                for ref_id in _direct_reference_ids(ev.target_kind or "", ev.before):
                    if ref_id in current_elements:
                        continue
                    ref_events = events_by_target.get(ref_id, [])
                    if (
                        ref_events
                        and ref_events[-1].action == "removed"
                        and ref_events[-1].id not in selected
                    ):
                        selected.add(ref_events[-1].id)
                        changed = True
    return selected


def _check_undo_current_state(
    current_elements: dict[str, tuple[str, dict[str, Any]]],
    newest_event: ChangeEventRecord,
) -> None:
    target_id = newest_event.target_id or ""
    target_kind = newest_event.target_kind or ""
    found = current_elements.get(target_id)
    if newest_event.after is None:
        unchanged = found is None
    elif target_kind in INSTANCE_KINDS:
        unchanged = bool(
            found
            and found[0] == target_kind
            and canonical(found[1]) == canonical(newest_event.after)
        )
    else:
        collection = PROPOSAL_COLLECTIONS[ElementKind(target_kind)]
        unchanged = bool(
            found
            and found[0] == target_kind
            and element_sha256(found[1], collection=collection)
            == element_sha256(newest_event.after, collection=collection)
        )
    if not unchanged:
        raise ConflictError("该元素在修改后又被改动，不能直接撤销", code="UNDO_CONFLICT")


def _apply_element_state(
    draft: dict[str, Any], target_kind: str, target_id: str, restored: dict[str, Any] | None
) -> None:
    collection = PROPOSAL_COLLECTIONS[ElementKind(target_kind)]
    elements = draft.get(collection, [])
    at = next((idx for idx, e in enumerate(elements) if e["id"] == target_id), None)
    if restored is None:
        if at is not None:
            draft[collection] = elements[:at] + elements[at + 1 :]
    elif at is None:
        draft[collection] = [*elements, deepcopy(restored)]
    else:
        draft[collection] = [*elements[:at], deepcopy(restored), *elements[at + 1 :]]


def _format_undo_blockers(
    blockers: list[dict[str, Any]],
    fallback_reason: str,
) -> ServiceError:
    """Build an actionable 409 error naming each blocking element and event id (fix #4)."""
    parts = []
    for blocker in blockers:
        name = blocker["display_name"]
        eid = blocker.get("event_id")
        reason = blocker.get("reason") or fallback_reason
        if eid:
            parts.append(f"「{name}」（事件 {eid}，原因：{reason}）")
        else:
            parts.append(f"「{name}」（{blocker['target_id']}，原因：{reason}）")
    message = f"无法撤销：被 {'、'.join(parts)} 依赖，请先撤销对应修改"
    return ServiceError(
        message,
        code="UNDO_BLOCKED",
        status_code=409,
        details={"blockers": blockers},
    )


def _blocking_event_for_target(
    target_id: str,
    events_by_target: dict[str, list[ChangeEventRecord]],
    selected_ids: set[str],
) -> ChangeEventRecord | None:
    """Pick the event that created the blocking element (or its earliest active
    modification if it predated the cutoff), not a later evidence patch (fix2 #6)."""
    candidates = [
        ev for ev in events_by_target.get(target_id, ()) if ev.id not in selected_ids
    ]
    if not candidates:
        return None
    for ev in reversed(candidates):
        if ev.action == "added":
            return ev
    return candidates[0]


def _find_instance_undo_blockers(
    model: OntologyDraft,
    objects: dict[str, dict[str, Any]],
    relevant_links: list[dict[str, Any]],
    needed_obj_ids: set[str],
    *,
    selected_ids: set[str],
    active_events: list[ChangeEventRecord],
    label_elements: dict[str, tuple[str, dict[str, Any]]],
) -> list[dict[str, Any]]:
    """Pinpoint the specific surviving link or object blocking an undo."""
    events_by_target: dict[str, list[ChangeEventRecord]] = defaultdict(list)
    for ev in active_events:
        if ev.target_id:
            events_by_target[ev.target_id].append(ev)

    blockers: list[dict[str, Any]] = []
    seen_targets: set[str] = set()
    for link in relevant_links:
        ends = [
            objects[eid]
            for eid in (link["source_id"], link["target_id"])
            if eid in objects
        ]
        try:
            validate_instances(model, ends, [link])
        except ValueError as exc:
            lid = str(link["id"])
            if lid in seen_targets:
                continue
            seen_targets.add(lid)
            ev = _blocking_event_for_target(lid, events_by_target, selected_ids)
            blockers.append(
                {
                    "target_kind": "material_link",
                    "target_id": lid,
                    "display_name": element_label("material_link", link, label_elements),
                    "event_id": ev.id if ev is not None else None,
                    "reason": str(exc),
                }
            )
    for oid in sorted(needed_obj_ids):
        obj = objects.get(oid)
        if obj is None or oid in seen_targets:
            continue
        try:
            validate_instances(model, [obj], [])
        except ValueError as exc:
            seen_targets.add(oid)
            ev = _blocking_event_for_target(oid, events_by_target, selected_ids)
            blockers.append(
                {
                    "target_kind": "material_object",
                    "target_id": oid,
                    "display_name": element_label("material_object", obj, label_elements),
                    "event_id": ev.id if ev is not None else None,
                    "reason": str(exc),
                }
            )
    return blockers


def _find_definition_undo_blockers(
    undone_target_ids: set[str],
    reverse_refs: dict[str, list[tuple[str, str, str | None]]],
    *,
    selected_ids: set[str],
    active_events: list[ChangeEventRecord],
    label_elements: dict[str, tuple[str, dict[str, Any]]],
    reason: str,
) -> list[dict[str, Any]]:
    """Identify active non-selected referrers that block reverting a definition."""
    events_by_target: dict[str, list[ChangeEventRecord]] = defaultdict(list)
    for ev in active_events:
        if ev.target_id:
            events_by_target[ev.target_id].append(ev)

    blockers: list[dict[str, Any]] = []
    seen: set[str] = set()
    for tid in sorted(undone_target_ids):
        for owner_id, _path, _col in reverse_refs.get(tid, ()):
            if owner_id in seen or owner_id in undone_target_ids:
                continue
            ev = _blocking_event_for_target(owner_id, events_by_target, selected_ids)
            if ev is None:
                continue
            seen.add(owner_id)
            kind = ev.target_kind or label_elements.get(owner_id, ("", {}))[0]
            elem = label_elements.get(owner_id, (kind, ev.after or ev.before or {}))[1]
            blockers.append(
                {
                    "target_kind": kind,
                    "target_id": owner_id,
                    "display_name": element_label(kind, elem, label_elements),
                    "event_id": ev.id,
                    "reason": reason,
                }
            )
    return blockers


def undo_change(
    db: Session,
    session: ModelingSessionRecord,
    event_id: str,
    actor: str,
    *,
    settings=None,
    expected_session_revision: int | None = None,
    commit: bool = True,
) -> dict[str, Any]:
    """Undo one unpublished draft change with whole-element cascade (MM-03).

    Restores the element's full pre-change state, cascading first to any later
    changes on the same element, same atomic group peers, and live dependents.
    """
    resolved_settings = settings if settings is not None else get_settings()
    workspace_id = session.workspace_id
    session_id = session.id

    with serialized_session(db, workspace_id, session_id) as locked:
        if expected_session_revision is not None and locked.revision != expected_session_revision:
            raise ConflictError("草稿已更新，请刷新后重试", code="SESSION_REVISION_CHANGED")

        event = db.get(ChangeEventRecord, event_id)
        if (
            event is None
            or event.workspace_id != workspace_id
            or event.session_id != session_id
        ):
            raise NotFoundError("变更记录不存在")
        published_seq, upgrade_cutoff_at, session_cutoff_seq, session_cutoff_at = (
            _undo_boundaries(db, workspace_id, session_id)
        )
        _check_undo_eligibility(
            event,
            published_seq=published_seq,
            upgrade_cutoff_at=upgrade_cutoff_at,
            session_cutoff_seq=session_cutoff_seq,
            session_cutoff_at=session_cutoff_at,
        )

        active_events = _active_draft_events(
            db,
            workspace_id,
            session_id,
            published_seq=published_seq,
            upgrade_cutoff_at=upgrade_cutoff_at,
            session_cutoff_seq=session_cutoff_seq,
            session_cutoff_at=session_cutoff_at,
        )
        baseline = instance_store.baseline(db, workspace_id, session_id)
        current_combined = combined_snapshot(locked.draft_json, baseline)
        current_elements = _snapshot_elements(current_combined)
        reverse_refs = _live_reverse_refs(current_combined)

        selected_ids = _compute_undo_closure(
            event_id, active_events, current_elements, reverse_refs, current_combined
        )
        by_id = {ev.id: ev for ev in active_events}
        selected_events = sorted(
            (by_id[eid] for eid in selected_ids),
            key=lambda ev: (-ev.seq, ev.id),
        )

        # Group selected events by target (newest first within each target).
        by_target: dict[tuple[str, str], list[ChangeEventRecord]] = defaultdict(list)
        for ev in selected_events:
            by_target[(ev.target_kind or "", ev.target_id or "")].append(ev)

        restored_combined = deepcopy(current_combined)
        for (target_kind, target_id), group in by_target.items():
            newest, oldest = group[0], group[-1]
            _check_undo_current_state(current_elements, newest)
            _apply_element_state(restored_combined, target_kind, target_id, oldest.before)

        label_elements = dict(current_elements)
        for ev in active_events:
            snap = ev.after or ev.before
            if snap and ev.target_id and ev.target_kind and ev.target_id not in label_elements:
                label_elements[ev.target_id] = (ev.target_kind, snap)
        undone_target_ids = {tid for _, tid in by_target}

        try:
            restored_defs = definitions(restored_combined)
            try:
                model = OntologyDraft.model_validate(restored_defs)
            except (ValidationError, ValueError) as exc:
                blockers = _find_definition_undo_blockers(
                    undone_target_ids,
                    reverse_refs,
                    selected_ids=selected_ids,
                    active_events=active_events,
                    label_elements=label_elements,
                    reason=str(exc),
                )
                if blockers:
                    raise _format_undo_blockers(blockers, str(exc)) from exc
                raise
            checked_defs = model.model_dump(mode="json")
            validate_source_columns(checked_defs)
            restored_combined = {**restored_combined, **checked_defs}

            # Validate surviving instances touching undone instances or staged instances
            # affected by undone definitions (fix2 #4).
            instance_targets = {
                (kind, tid): group[-1].before
                for (kind, tid), group in by_target.items()
                if kind in INSTANCE_KINDS
            }
            undone_def_changes = [
                (kind, tid, group[0].after, group[-1].before)
                for (kind, tid), group in by_target.items()
                if kind not in INSTANCE_KINDS
            ]
            undone_deleted_ids = {
                tid for (_kind, tid), restored in instance_targets.items() if restored is None
            }
            affected_staged_objs, affected_staged_links = _affected_staged_instance_ids(
                definitions(current_combined),
                checked_defs,
                undone_def_changes,
                baseline,
                undone_deleted_ids,
            )
            direct_obj_ids = {
                tid
                for (kind, tid), restored in instance_targets.items()
                if kind == "material_object" and restored is not None
            }
            direct_link_ids = {
                tid
                for (kind, tid), restored in instance_targets.items()
                if kind == "material_link" and restored is not None
            }
            touched_obj_ids = direct_obj_ids | affected_staged_objs
            touched_link_ids = direct_link_ids | affected_staged_links
            if touched_obj_ids or touched_link_ids or undone_deleted_ids:
                objects = {o["id"]: o for o in restored_combined.get("material_objects", [])}
                links = list(restored_combined.get("material_links", []))
                relevant_links = [
                    link
                    for link in links
                    if link["id"] in touched_link_ids
                    or {link["source_id"], link["target_id"]} & direct_obj_ids
                    or {link["source_id"], link["target_id"]} & undone_deleted_ids
                ]
                needed_obj_ids = (touched_obj_ids & set(objects)) | {
                    end
                    for link in relevant_links
                    for end in (link["source_id"], link["target_id"])
                }
                try:
                    validate_instances(
                        model,
                        [objects[oid] for oid in needed_obj_ids if oid in objects],
                        relevant_links,
                    )
                except ValueError as exc:
                    blockers = _find_instance_undo_blockers(
                        model,
                        objects,
                        relevant_links,
                        needed_obj_ids,
                        selected_ids=selected_ids,
                        active_events=active_events,
                        label_elements=label_elements,
                    )
                    if blockers:
                        raise _format_undo_blockers(blockers, str(exc)) from exc
                    raise
            check_identities(db, workspace_id, element_kinds(restored_combined))

            now = utc_now()
            lookup = material_lookup(db, resolved_settings, workspace_id)

            # Write instance restorations in dependency-safe order:
            # 1) delete links, 2) delete objects, 3) restore objects, 4) restore links.
            def _instance_undo_order(entry: tuple[tuple[str, str], dict[str, Any] | None]) -> int:
                (kind, _tid), restored = entry
                if restored is None:
                    return 0 if kind == "material_link" else 1
                return 2 if kind == "material_object" else 3

            ordered_instances = sorted(instance_targets.items(), key=_instance_undo_order)
            for (kind, target_id), restored in ordered_instances:
                cls = instance_store.RECORDS[kind]
                row = db.scalar(
                    select(cls)
                    .where(cls.workspace_id == workspace_id, cls.id == target_id)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
                pending = instance_store.session_drafts(
                    db, workspace_id, session_id, kind
                ).get(target_id)
                current_rev = (
                    pending.revision
                    if pending is not None
                    else (row.revision if row is not None else None)
                )
                if row is None or (row.state == "staged" and row.session_id != session_id):
                    raise ConflictError("实例在修改后又被改动，不能直接撤销", code="UNDO_CONFLICT")
                instance_store.write(
                    db,
                    workspace_id,
                    session_id,
                    kind,
                    target_id,
                    restored,
                    expected_revision=current_rev,
                    actor=actor,
                    state="staged" if restored is not None else None,
                    operation="undo",
                    lookup=lookup,
                    model=model,
                    validated=True,
                    reconciled=True,
                )

            new_revision = locked.revision + 1
            changed = db.execute(
                update(ModelingSessionRecord)
                .where(
                    ModelingSessionRecord.id == locked.id,
                    ModelingSessionRecord.revision == locked.revision,
                )
                .values(
                    draft_json=checked_defs,
                    draft_sha256=draft_sha256(checked_defs),
                    revision=new_revision,
                    updated_at=now,
                )
            )
            if changed.rowcount != 1:
                raise ConflictError("草稿已更新，请刷新后重试", code="SESSION_REVISION_CHANGED")

            change_log.mark_undone(selected_events, at=now)
            db.flush()
            if commit:
                db.commit()
            db.refresh(locked)
            return {
                "undone_event_ids": [ev.id for ev in selected_events],
                "undone_targets": [
                    {"target_kind": kind, "target_id": tid}
                    for kind, tid in by_target
                ],
                "session_revision": locked.revision,
            }
        except ServiceError:
            if commit:
                db.rollback()
            raise
        except (ValidationError, ValueError) as exc:
            if commit:
                db.rollback()
            raise ServiceError(
                "撤销后草稿校验未通过：" + str(exc),
                code="VALIDATION_FAILED",
                status_code=422,
            ) from exc
        except Exception:
            if commit:
                db.rollback()
            raise


def _latest_draft_events_for_targets(
    db: Session,
    workspace_id: str,
    session_id: str,
    published_seq: int,
    target_ids: list[str] | None = None,
    *,
    actor_id: str | None = None,
    actor_kind: ActorKind | None = None,
) -> dict[str, ChangeEventRecord]:
    """Fetch only metadata columns of the latest non-undone draft event per target
    after ``published_seq`` (never loading before/after JSON blobs)."""
    if target_ids is not None and not target_ids:
        return {}
    base_conds: list[Any] = [
        ChangeEventRecord.workspace_id == workspace_id,
        ChangeEventRecord.session_id == session_id,
        ChangeEventRecord.subject == "draft",
        ChangeEventRecord.seq > published_seq,
        ChangeEventRecord.undone_at.is_(None),
    ]
    if target_ids is not None:
        base_conds.append(ChangeEventRecord.target_id.in_(target_ids))

    latest_sq = (
        select(
            ChangeEventRecord.target_id.label("target_id"),
            func.max(ChangeEventRecord.seq).label("max_seq"),
        )
        .where(*base_conds)
        .group_by(ChangeEventRecord.target_id)
        .subquery()
    )
    stmt = (
        select(ChangeEventRecord)
        .join(
            latest_sq,
            and_(
                ChangeEventRecord.target_id == latest_sq.c.target_id,
                ChangeEventRecord.seq == latest_sq.c.max_seq,
            ),
        )
        .options(
            load_only(
                ChangeEventRecord.id,
                ChangeEventRecord.target_id,
                ChangeEventRecord.seq,
                ChangeEventRecord.actor_id,
                ChangeEventRecord.actor_kind,
                ChangeEventRecord.at,
                ChangeEventRecord.atomic_group_id,
            )
        )
        .where(*base_conds)
    )
    if actor_id is not None:
        stmt = stmt.where(ChangeEventRecord.actor_id == actor_id)
    if actor_kind is not None:
        stmt = stmt.where(ChangeEventRecord.actor_kind == actor_kind)

    rows = db.scalars(stmt).all()
    return {row.target_id: row for row in rows if row.target_id}


def _undoable_events_for_targets(
    db: Session,
    workspace_id: str,
    session_id: str,
    target_ids: list[str],
    *,
    published_seq: int,
    upgrade_cutoff_at: datetime | None,
    session_cutoff_seq: int | None,
    session_cutoff_at: datetime | None,
) -> dict[str, list[ChangeEventRecord]]:
    """Fetch only metadata columns of undoable draft events for the current page's targets."""
    if not target_ids:
        return {}
    conditions = _undoable_event_conditions(
        workspace_id,
        session_id,
        published_seq=published_seq,
        upgrade_cutoff_at=upgrade_cutoff_at,
        session_cutoff_seq=session_cutoff_seq,
        session_cutoff_at=session_cutoff_at,
    )
    conditions.append(ChangeEventRecord.target_id.in_(target_ids))
    rows = db.scalars(
        select(ChangeEventRecord)
        .options(
            load_only(
                ChangeEventRecord.id,
                ChangeEventRecord.target_id,
                ChangeEventRecord.seq,
                ChangeEventRecord.atomic_group_id,
            )
        )
        .where(*conditions)
        .order_by(ChangeEventRecord.seq.asc(), ChangeEventRecord.id.asc())
    ).all()
    grouped: dict[str, list[ChangeEventRecord]] = defaultdict(list)
    for row in rows:
        if row.target_id:
            grouped[row.target_id].append(row)
    return grouped


def _load_instance_evidence_map(
    db: Session, workspace_id: str, owner_kind: str, owner_ids: list[str]
) -> dict[str, list[InstanceEvidenceRecord]]:
    if not owner_ids:
        return {}
    grouped: dict[str, list[InstanceEvidenceRecord]] = defaultdict(list)
    for entry in db.scalars(
        select(InstanceEvidenceRecord)
        .where(
            InstanceEvidenceRecord.workspace_id == workspace_id,
            InstanceEvidenceRecord.owner_kind == owner_kind,
            InstanceEvidenceRecord.owner_id.in_(owner_ids),
        )
        .order_by(InstanceEvidenceRecord.id)
    ):
        grouped[entry.owner_id].append(entry)
    return grouped


def _cursor_exists_in_session_diffs(
    db: Session,
    workspace_id: str,
    session_id: str,
    cursor: str,
    def_diffs_by_id: dict[str, dict[str, Any]],
    *,
    target_id: str | None,
) -> bool:
    if target_id is not None and cursor != target_id:
        return False
    if cursor in def_diffs_by_id:
        return True
    if (
        db.scalar(
            select(DocumentInstanceRecord.id).where(
                DocumentInstanceRecord.workspace_id == workspace_id,
                DocumentInstanceRecord.session_id == session_id,
                DocumentInstanceRecord.state == "staged",
                DocumentInstanceRecord.id == cursor,
            )
        )
        is not None
    ):
        return True
    if (
        db.scalar(
            select(InstanceLinkRecord.id).where(
                InstanceLinkRecord.workspace_id == workspace_id,
                InstanceLinkRecord.session_id == session_id,
                InstanceLinkRecord.state == "staged",
                InstanceLinkRecord.id == cursor,
            )
        )
        is not None
    ):
        return True
    return (
        db.scalar(
            select(InstanceDraftRecord.target_id).where(
                InstanceDraftRecord.workspace_id == workspace_id,
                InstanceDraftRecord.session_id == session_id,
                InstanceDraftRecord.target_id == cursor,
            )
        )
        is not None
    )


def _materialize_page_diffs(
    db: Session,
    workspace_id: str,
    session_id: str,
    page_stubs: list[tuple[str, str, Any]],
    draft_defs: dict[str, Any],
    base_defs: dict[str, Any],
) -> list[dict[str, Any]]:
    """Materialize full diff dicts (before/after/labels/field_changes) only for the
    current page's entries."""
    staged_obj_rows = [
        payload for src, _tid, payload in page_stubs if src == "staged_obj"
    ]
    staged_link_rows = [
        payload for src, _tid, payload in page_stubs if src == "staged_link"
    ]
    inst_draft_rows = [
        payload for src, _tid, payload in page_stubs if src == "inst_draft"
    ]

    draft_obj_ids = [d.target_id for d in inst_draft_rows if d.kind == "material_object"]
    draft_link_ids = [d.target_id for d in inst_draft_rows if d.kind == "material_link"]
    active_objs_by_id = (
        {
            r.id: r
            for r in db.scalars(
                select(DocumentInstanceRecord).where(
                    DocumentInstanceRecord.workspace_id == workspace_id,
                    DocumentInstanceRecord.id.in_(draft_obj_ids),
                )
            )
        }
        if draft_obj_ids
        else {}
    )
    active_links_by_id = (
        {
            r.id: r
            for r in db.scalars(
                select(InstanceLinkRecord).where(
                    InstanceLinkRecord.workspace_id == workspace_id,
                    InstanceLinkRecord.id.in_(draft_link_ids),
                )
            )
        }
        if draft_link_ids
        else {}
    )

    obj_ev = _load_instance_evidence_map(
        db,
        workspace_id,
        "instance",
        [r.id for r in staged_obj_rows] + list(active_objs_by_id),
    )
    link_ev = _load_instance_evidence_map(
        db,
        workspace_id,
        "link",
        [r.id for r in staged_link_rows] + list(active_links_by_id),
    )

    # Pre-build raw instance entries so we can gather endpoint object IDs for link labels.
    raw_entries: list[dict[str, Any]] = []
    label_elements: dict[str, tuple[str, dict[str, Any]]] = {
        **_snapshot_elements(base_defs),
        **_snapshot_elements(draft_defs),
    }
    needed_endpoint_ids: set[str] = set()

    for src, tid, payload in page_stubs:
        if src == "def":
            raw_entries.append(
                {
                    "target_kind": payload["element_kind"],
                    "target_id": tid,
                    "action": _DIFF_ACTION_MAP[payload["change"]],
                    "display_name": payload["label"],
                    "owner_label": payload["owner_label"],
                    "before": payload["before"],
                    "after": payload["after"],
                    "field_changes": payload["field_changes"],
                    "_needs_label": False,
                }
            )
        elif src == "staged_obj":
            elem = instance_store.content(
                db, "material_object", payload, obj_ev.get(tid, [])
            )
            label_elements[tid] = ("material_object", elem)
            raw_entries.append(
                {
                    "target_kind": "material_object",
                    "target_id": tid,
                    "action": "added",
                    "before": None,
                    "after": elem,
                    "field_changes": [],
                    "_needs_label": True,
                }
            )
        elif src == "staged_link":
            elem = instance_store.content(
                db, "material_link", payload, link_ev.get(tid, [])
            )
            needed_endpoint_ids.update((elem["source_id"], elem["target_id"]))
            raw_entries.append(
                {
                    "target_kind": "material_link",
                    "target_id": tid,
                    "action": "added",
                    "before": None,
                    "after": elem,
                    "field_changes": [],
                    "_needs_label": True,
                }
            )
        elif src == "inst_draft":
            kind = payload.kind
            row = (
                active_objs_by_id.get(tid)
                if kind == "material_object"
                else active_links_by_id.get(tid)
            )
            ev_map = obj_ev if kind == "material_object" else link_ev
            before_elem = (
                instance_store.content(db, kind, row, ev_map.get(tid, []))
                if row is not None
                else None
            )
            after_elem = payload.content_json
            action: Literal["added", "updated", "removed"] = (
                "removed"
                if after_elem is None
                else ("added" if before_elem is None else "updated")
            )
            snap = after_elem or before_elem or {}
            if kind == "material_object" and snap:
                label_elements[tid] = ("material_object", snap)
            elif kind == "material_link" and snap:
                needed_endpoint_ids.update((snap["source_id"], snap["target_id"]))
            raw_entries.append(
                {
                    "target_kind": kind,
                    "target_id": tid,
                    "action": action,
                    "before": before_elem,
                    "after": after_elem,
                    "field_changes": (
                        field_changes(before_elem, after_elem)
                        if before_elem and after_elem
                        else []
                    ),
                    "_needs_label": True,
                }
            )

    missing_endpoints = sorted(needed_endpoint_ids - set(label_elements))
    if missing_endpoints:
        ep_rows = list(
            db.scalars(
                select(DocumentInstanceRecord).where(
                    DocumentInstanceRecord.workspace_id == workspace_id,
                    DocumentInstanceRecord.id.in_(missing_endpoints),
                )
            ).all()
        )
        ep_drafts = {
            d.target_id: d
            for d in db.scalars(
                select(InstanceDraftRecord).where(
                    InstanceDraftRecord.workspace_id == workspace_id,
                    InstanceDraftRecord.session_id == session_id,
                    InstanceDraftRecord.kind == "material_object",
                    InstanceDraftRecord.target_id.in_(missing_endpoints),
                )
            )
        }
        ep_ev = _load_instance_evidence_map(
            db, workspace_id, "instance", [r.id for r in ep_rows]
        )
        for ep in ep_rows:
            draft_override = ep_drafts.get(ep.id)
            if draft_override is not None and draft_override.content_json is not None:
                elem = draft_override.content_json
            else:
                elem = instance_store.content(
                    db, "material_object", ep, ep_ev.get(ep.id, [])
                )
            label_elements[ep.id] = ("material_object", elem)

    for entry in raw_entries:
        if entry.pop("_needs_label"):
            snap = entry["after"] or entry["before"] or {}
            kind = entry["target_kind"]
            entry["display_name"] = element_label(kind, snap, label_elements)
            entry["owner_label"] = owner_label(kind, snap, label_elements)
    return raw_entries


def list_unpublished_changes(
    db: Session,
    workspace_id: str,
    session_id: str,
    *,
    target_id: str | None = None,
    actor_id: str | None = None,
    actor_kind: ActorKind | None = None,
    limit: int = 50,
    cursor: str | None = None,
) -> dict[str, Any]:
    """Return this session's unpublished changes computed as the diff between
    the current draft (definitions + staged/pending instances) and the session's
    published baseline (fix2 #1, #2, #5).

    Each item carries ``undo_event_id`` only when it has an eligible change event
    after the last publish, upgrade cutoff, and last merge-conflict resolution.
    Instance and change-event queries push filtering, cursor, and limit into SQL.
    """
    from ontofoundry_api.services.sessions import version_snapshot

    session = db.get(ModelingSessionRecord, session_id)
    if session is None or session.workspace_id != workspace_id:
        raise NotFoundError("建模会话不存在")

    base_defs = version_snapshot(db, workspace_id, session.base_version_id)
    draft_defs = session.draft_json
    all_def_diffs = element_changes(base_defs, draft_defs)
    if target_id is not None:
        all_def_diffs = [d for d in all_def_diffs if d["element_id"] == target_id]
    def_diffs_by_id = {d["element_id"]: d for d in all_def_diffs}

    published_seq, upgrade_cutoff_at, session_cutoff_seq, session_cutoff_at = (
        _undo_boundaries(db, workspace_id, session_id)
    )

    page_stubs: list[tuple[str, str, Any]] = []
    next_cursor: str | None = None
    total = 0

    if actor_id is None and actor_kind is None:
        if cursor is not None and not _cursor_exists_in_session_diffs(
            db, workspace_id, session_id, cursor, def_diffs_by_id, target_id=target_id
        ):
            raise ServiceError("游标无效", code="INVALID_CURSOR", status_code=422)

        obj_conds: list[Any] = [
            DocumentInstanceRecord.workspace_id == workspace_id,
            DocumentInstanceRecord.session_id == session_id,
            DocumentInstanceRecord.state == "staged",
        ]
        link_conds: list[Any] = [
            InstanceLinkRecord.workspace_id == workspace_id,
            InstanceLinkRecord.session_id == session_id,
            InstanceLinkRecord.state == "staged",
        ]
        draft_conds: list[Any] = [
            InstanceDraftRecord.workspace_id == workspace_id,
            InstanceDraftRecord.session_id == session_id,
        ]
        if target_id is not None:
            obj_conds.append(DocumentInstanceRecord.id == target_id)
            link_conds.append(InstanceLinkRecord.id == target_id)
            draft_conds.append(InstanceDraftRecord.target_id == target_id)

        total = (
            len(all_def_diffs)
            + (db.scalar(select(func.count()).select_from(DocumentInstanceRecord).where(*obj_conds)) or 0)
            + (db.scalar(select(func.count()).select_from(InstanceLinkRecord).where(*link_conds)) or 0)
            + (db.scalar(select(func.count()).select_from(InstanceDraftRecord).where(*draft_conds)) or 0)
        )

        # Fetch at most limit + 1 candidates strictly after cursor from each source in SQL.
        fetch_n = limit + 1
        candidates: list[tuple[str, str, Any]] = []
        for d in all_def_diffs:
            if cursor is None or d["element_id"] > cursor:
                candidates.append(("def", d["element_id"], d))
                if len(candidates) >= fetch_n:
                    break

        obj_page_conds = list(obj_conds)
        link_page_conds = list(link_conds)
        draft_page_conds = list(draft_conds)
        if cursor is not None:
            obj_page_conds.append(DocumentInstanceRecord.id > cursor)
            link_page_conds.append(InstanceLinkRecord.id > cursor)
            draft_page_conds.append(InstanceDraftRecord.target_id > cursor)

        for row in db.scalars(
            select(DocumentInstanceRecord)
            .where(*obj_page_conds)
            .order_by(DocumentInstanceRecord.id.asc())
            .limit(fetch_n)
        ):
            candidates.append(("staged_obj", row.id, row))
        for row in db.scalars(
            select(InstanceLinkRecord)
            .where(*link_page_conds)
            .order_by(InstanceLinkRecord.id.asc())
            .limit(fetch_n)
        ):
            candidates.append(("staged_link", row.id, row))
        for row in db.scalars(
            select(InstanceDraftRecord)
            .where(*draft_page_conds)
            .order_by(InstanceDraftRecord.target_id.asc())
            .limit(fetch_n)
        ):
            candidates.append(("inst_draft", row.target_id, row))

        candidates.sort(key=lambda item: item[1])
        page_stubs = candidates[:limit]
        if len(candidates) > limit and page_stubs:
            next_cursor = page_stubs[-1][1]
    else:
        # Push actor_id / actor_kind filtering into SQL over latest non-undone draft events.
        actor_events = _latest_draft_events_for_targets(
            db,
            workspace_id,
            session_id,
            published_seq,
            [target_id] if target_id is not None else None,
            actor_id=actor_id,
            actor_kind=actor_kind,
        )
        actor_target_ids = sorted(actor_events)
        matching_source: dict[str, str] = {}
        if actor_target_ids:
            for tid in actor_target_ids:
                if tid in def_diffs_by_id:
                    matching_source[tid] = "def"
            remaining_ids = [tid for tid in actor_target_ids if tid not in matching_source]
            if remaining_ids:
                for tid in db.scalars(
                    select(DocumentInstanceRecord.id).where(
                        DocumentInstanceRecord.workspace_id == workspace_id,
                        DocumentInstanceRecord.session_id == session_id,
                        DocumentInstanceRecord.state == "staged",
                        DocumentInstanceRecord.id.in_(remaining_ids),
                    )
                ):
                    matching_source[tid] = "staged_obj"
                for tid in db.scalars(
                    select(InstanceLinkRecord.id).where(
                        InstanceLinkRecord.workspace_id == workspace_id,
                        InstanceLinkRecord.session_id == session_id,
                        InstanceLinkRecord.state == "staged",
                        InstanceLinkRecord.id.in_(remaining_ids),
                    )
                ):
                    matching_source[tid] = "staged_link"
                for tid in db.scalars(
                    select(InstanceDraftRecord.target_id).where(
                        InstanceDraftRecord.workspace_id == workspace_id,
                        InstanceDraftRecord.session_id == session_id,
                        InstanceDraftRecord.target_id.in_(remaining_ids),
                    )
                ):
                    matching_source[tid] = "inst_draft"

        ordered_ids = sorted(matching_source)
        if cursor is not None:
            if cursor not in matching_source:
                raise ServiceError("游标无效", code="INVALID_CURSOR", status_code=422)
            idx = ordered_ids.index(cursor)
            after_cursor = ordered_ids[idx + 1 :]
        else:
            after_cursor = ordered_ids
        total = len(ordered_ids)
        page_ids = after_cursor[:limit]
        if len(after_cursor) > limit and page_ids:
            next_cursor = page_ids[-1]

        staged_obj_page_ids = [tid for tid in page_ids if matching_source[tid] == "staged_obj"]
        staged_link_page_ids = [tid for tid in page_ids if matching_source[tid] == "staged_link"]
        inst_draft_page_ids = [tid for tid in page_ids if matching_source[tid] == "inst_draft"]
        staged_objs_map = (
            {
                r.id: r
                for r in db.scalars(
                    select(DocumentInstanceRecord).where(
                        DocumentInstanceRecord.workspace_id == workspace_id,
                        DocumentInstanceRecord.id.in_(staged_obj_page_ids),
                    )
                )
            }
            if staged_obj_page_ids
            else {}
        )
        staged_links_map = (
            {
                r.id: r
                for r in db.scalars(
                    select(InstanceLinkRecord).where(
                        InstanceLinkRecord.workspace_id == workspace_id,
                        InstanceLinkRecord.id.in_(staged_link_page_ids),
                    )
                )
            }
            if staged_link_page_ids
            else {}
        )
        inst_drafts_map = (
            {
                r.target_id: r
                for r in db.scalars(
                    select(InstanceDraftRecord).where(
                        InstanceDraftRecord.workspace_id == workspace_id,
                        InstanceDraftRecord.session_id == session_id,
                        InstanceDraftRecord.target_id.in_(inst_draft_page_ids),
                    )
                )
            }
            if inst_draft_page_ids
            else {}
        )
        for tid in page_ids:
            src = matching_source[tid]
            if src == "def":
                page_stubs.append(("def", tid, def_diffs_by_id[tid]))
            elif src == "staged_obj" and tid in staged_objs_map:
                page_stubs.append(("staged_obj", tid, staged_objs_map[tid]))
            elif src == "staged_link" and tid in staged_links_map:
                page_stubs.append(("staged_link", tid, staged_links_map[tid]))
            elif src == "inst_draft" and tid in inst_drafts_map:
                page_stubs.append(("inst_draft", tid, inst_drafts_map[tid]))

    if not page_stubs:
        return UnpublishedChangesPageRead(
            items=[], next_cursor=None, total=total, session_revision=session.revision
        ).model_dump(mode="json")

    page_diffs = _materialize_page_diffs(
        db, workspace_id, session_id, page_stubs, draft_defs, base_defs
    )
    page_target_ids = [d["target_id"] for d in page_diffs]

    latest_events = _latest_draft_events_for_targets(
        db, workspace_id, session_id, published_seq, page_target_ids
    )
    undoable_by_target = _undoable_events_for_targets(
        db,
        workspace_id,
        session_id,
        page_target_ids,
        published_seq=published_seq,
        upgrade_cutoff_at=upgrade_cutoff_at,
        session_cutoff_seq=session_cutoff_seq,
        session_cutoff_at=session_cutoff_at,
    )

    actor_ids = sorted({ev.actor_id for ev in latest_events.values() if ev.actor_id})
    names: dict[str, str] = {}
    if actor_ids:
        for user in db.scalars(select(UserRecord).where(UserRecord.id.in_(actor_ids))):
            names[user.id] = user.display_name or user.username

    has_undoable_on_page = any(undoable_by_target.get(tid) for tid in page_target_ids)
    active_events: list[ChangeEventRecord] = []
    current_elements: dict[str, tuple[str, dict[str, Any]]] = {}
    reverse_refs: dict[str, list[tuple[str, str, str | None]]] = {}
    current_combined: dict[str, Any] | None = None
    if has_undoable_on_page:
        active_events = _active_draft_events(
            db,
            workspace_id,
            session_id,
            published_seq=published_seq,
            upgrade_cutoff_at=upgrade_cutoff_at,
            session_cutoff_seq=session_cutoff_seq,
            session_cutoff_at=session_cutoff_at,
        )
        baseline = instance_store.baseline(db, workspace_id, session_id)
        current_combined = combined_snapshot(draft_defs, baseline)
        current_elements = _snapshot_elements(current_combined)
        reverse_refs = _live_reverse_refs(current_combined)
    active_ids = {ev.id for ev in active_events}

    items: list[UnpublishedChangeRead] = []
    for entry in page_diffs:
        tid = entry["target_id"]
        latest_ev = latest_events.get(tid)
        target_undoable = undoable_by_target.get(tid, [])
        undo_event = target_undoable[0] if target_undoable else None
        undo_event_id = undo_event.id if undo_event is not None else None
        dependents: list[str] = []
        if undo_event_id is not None and undo_event_id in active_ids:
            closure = _compute_undo_closure(
                undo_event_id, active_events, current_elements, reverse_refs, current_combined
            )
            dependents = sorted(closure - {undo_event_id})
        items.append(
            UnpublishedChangeRead(
                target_kind=entry["target_kind"],
                target_id=tid,
                action=entry["action"],
                display_name=entry["display_name"],
                owner_label=entry["owner_label"],
                before=entry["before"],
                after=entry["after"],
                field_changes=entry["field_changes"],
                undo_event_id=undo_event_id,
                undoable_event_ids=[ev.id for ev in target_undoable],
                atomic_group_id=undo_event.atomic_group_id if undo_event is not None else None,
                dependent_event_ids=dependents,
                actor_id=latest_ev.actor_id if latest_ev is not None else None,
                actor_display_name=(
                    names.get(latest_ev.actor_id) if latest_ev is not None else None
                ),
                actor_kind=latest_ev.actor_kind if latest_ev is not None else None,
                at=latest_ev.at if latest_ev is not None else None,
            )
        )

    return UnpublishedChangesPageRead(
        items=items,
        next_cursor=next_cursor,
        total=total,
        session_revision=session.revision,
    ).model_dump(mode="json")


# --- live pre-publish issue calculation (MM-02, plan §1.A.6) ------------------


def collect_publish_issues(
    db: Session,
    session: ModelingSessionRecord,
    *,
    settings=None,
) -> dict[str, Any]:
    """Compute all blocking pre-publish issues live on the 3-way merged result,
    reusing the exact same checks as publish-preview (MM-02, fix #6)."""
    from ontofoundry_api.services.sessions import evaluate_merged_publish

    resolved_settings = settings if settings is not None else get_settings()
    evaluated = evaluate_merged_publish(db, session.workspace_id, session, resolved_settings)
    return PublishIssuesRead(
        publishable=len(evaluated["issues"]) == 0,
        issues=evaluated["issues"],
        warnings=evaluated["warnings"],
    ).model_dump(mode="json")
