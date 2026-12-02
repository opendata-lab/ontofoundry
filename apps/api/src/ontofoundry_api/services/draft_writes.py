"""Unified session draft write pipeline, whole-element cascading undo,
unpublished changes query, and live pre-publish issue checks (MM-01..MM-03).
"""

from __future__ import annotations

import threading
from collections import defaultdict
from contextlib import contextmanager, suppress
from copy import deepcopy
from typing import Any, Literal
from uuid import UUID, uuid4, uuid5

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError
from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.orm import Session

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
    MetadataSnapshotRecord,
    ModelingSessionRecord,
    UserRecord,
    WorkspaceRecord,
    utc_now,
)
from ontofoundry_api.domain.accept_checks import (
    Change,
    definition_issue_entries,
    instance_accept_checks,
)
from ontofoundry_api.domain.canonical import canonical, element_sha256
from ontofoundry_api.domain.core import CoreDraft, DatasetColumn
from ontofoundry_api.domain.dependencies import reference_index
from ontofoundry_api.domain.evidence import (
    EvidenceError,
    check_material_evidence,
    reconcile_draft_evidence,
)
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
from ontofoundry_api.domain.validation import physical_value_kind, validate_core_graph
from ontofoundry_api.services import change_log, instance_store
from ontofoundry_api.services.core_validation import validation_report
from ontofoundry_api.services.dataset_sources import resolve_dataset
from ontofoundry_api.services.dataset_sql import (
    TableReference,
    parse_query,
    physical_tables,
)
from ontofoundry_api.services.element_diff import element_label, field_changes, owner_label
from ontofoundry_api.services.errors import (
    ConflictError,
    DatasetSourceError,
    NotFoundError,
    ServiceError,
)
from ontofoundry_api.services.identities import check_identities, element_kinds
from ontofoundry_api.services.join_validation import (
    dataset_checks,
    datasets_to_check,
    validate_source_columns,
)
from ontofoundry_api.services.materials_lookup import material_lookup
from ontofoundry_api.services.proposal_apply import (
    _evidence as check_batch_evidence,
)
from ontofoundry_api.services.proposal_apply import (
    _no_required_rules,
    _unfold_groups,
)
from ontofoundry_api.services.session_gate import lock_session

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


class DraftChangeOp(BaseModel):
    """One typed draft mutation submitted to ``apply_changes``."""

    model_config = ConfigDict(extra="forbid")

    operation: Literal["create", "patch", "delete"]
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
    target_id: str | None = None
    client_ref: str | None = Field(default=None, pattern=CLIENT_REF_PATTERN)
    fields: dict[str, Any] | None = None
    reason: str = Field(default="", max_length=2000)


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
) -> None:
    """Fill server-owned fields on new evidence before Pydantic validation (MM-08).

    Existing manual evidence keeps its original author/time so ``reconcile_draft_evidence``
    can still reject tampering or unauthorized deletion."""
    raw_list = after_elem.get("evidence")
    if not raw_list:
        return
    old_by_id = {
        str(ev["id"]): ev for ev in (before_elem or {}).get("evidence") or [] if "id" in ev
    }
    for entry in raw_list:
        if not isinstance(entry, dict):
            continue
        kind = entry.get("kind")
        if kind == "material":
            _fill_material_sha(entry, lookup)
            if not entry.get("id"):
                entry["id"] = str(uuid5(UUID(target_id), canonical(entry)))
            check_material_evidence(entry, lookup, "证据")
        elif kind == "manual":
            if not entry.get("id"):
                entry["id"] = str(uuid4())
            if str(entry["id"]) not in old_by_id:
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
    for index, dataset in datasets_to_check(before_defs, after_defs):
        label = dataset.display_name or dataset.name
        if not dataset.connection_id:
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
        source = resolve_dataset(db, workspace_id, dataset, registered=False)
        if dataset.source_kind == "query":
            tree = parse_query(dataset.query_sql, source.connection.kind)
            refs = physical_tables(tree)
        else:
            refs = [TableReference(dataset.schema_name, dataset.table_name)]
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
                    "数据集不能跨连接或数据库引用", code="SOURCE_NOT_REGISTERED"
                )
            if schema.lower() in _SYSTEM_SCHEMAS or (allowed and schema not in allowed):
                raise DatasetSourceError(
                    "来源不在连接允许的业务范围", code="SOURCE_NOT_REGISTERED"
                )
            snapshot = db.get(MetadataSnapshotRecord, (source.connection.id, schema))
            table = (
                next(
                    (
                        t
                        for t in snapshot.snapshot_json.get("tables", [])
                        if t["name"] == ref.name
                    ),
                    None,
                )
                if snapshot
                else None
            )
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
                    raise DatasetSourceError(
                        "快照日期列不存在，或不是日期类、可按日期排序的文本/整数列",
                        code="COLUMN_NOT_FOUND",
                    )
            updated = dataset.model_copy(
                update={"columns": [DatasetColumn.model_validate(c) for c in synced_cols]}
            )
            after_defs["datasets"][index] = updated.model_dump(mode="json")

    validate_source_columns(after_defs)
    try:
        validate_core_graph(CoreDraft.model_validate(after_defs))
    except ValueError as exc:
        raise ServiceError(
            "定义引用校验失败：" + str(exc), code="VALIDATION_FAILED", status_code=422
        ) from exc
    return issues


def _parse_ops(
    ops: list[DraftChangeOp | dict[str, Any]],
    existing: dict[str, tuple[str, dict[str, Any]]],
    instance_entries: dict[str, dict[str, Any]],
    *,
    lookup,
    actor: str,
    now,
) -> tuple[list[ParsedItem], list[dict[str, Any]]]:
    """Validate and resolve typed ops into ``ParsedItem`` list plus noop records."""
    parsed_ops: list[DraftChangeOp] = []
    for index, raw in enumerate(ops):
        try:
            op = raw if isinstance(raw, DraftChangeOp) else DraftChangeOp.model_validate(raw)
        except ValidationError as exc:
            raise ServiceError(
                f"第 {index + 1} 项修改格式无效：{exc}",
                code="VALIDATION_FAILED",
                status_code=422,
            ) from exc
        parsed_ops.append(op)

    refs: dict[str, int] = {}
    targets: dict[int, str] = {}
    befores: dict[int, dict[str, Any] | None] = {}
    hashes: dict[int, str | None] = {}

    for n, op in enumerate(parsed_ops):
        if op.client_ref:
            if op.client_ref in refs:
                raise ServiceError(
                    f"client_ref {op.client_ref} 重复",
                    code="CLIENT_REF_DUPLICATE",
                    status_code=422,
                )
            refs[op.client_ref] = n
        if op.operation == "create":
            if op.fields is None:
                raise ServiceError(
                    "新增操作必须提供 fields", code="OPERATION_SHAPE", status_code=422
                )
            if op.target_id is not None:
                try:
                    tid = str(UUID(op.target_id))
                except ValueError as exc:
                    raise ServiceError(
                        "新增目标 UUID 格式无效", code="VALIDATION_FAILED", status_code=422
                    ) from exc
                if tid in existing:
                    raise ServiceError(
                        "新增目标已存在", code="TARGET_ALREADY_EXISTS", status_code=422
                    )
                targets[n] = tid
            else:
                targets[n] = str(uuid4())
            befores[n] = None
            hashes[n] = None
        else:
            if not op.target_id:
                raise ServiceError(
                    "更新或删除操作必须提供 target_id",
                    code="OPERATION_SHAPE",
                    status_code=422,
                )
            if op.target_id not in existing:
                raise ServiceError(
                    f"目标不存在：{op.target_id}",
                    code="TARGET_NOT_FOUND",
                    status_code=422,
                )
            kind_str, current = existing[op.target_id]
            if kind_str != op.target_kind:
                raise ServiceError(
                    f"目标类型不符：期望 {kind_str}，实际 {op.target_kind}",
                    code="TARGET_KIND_MISMATCH",
                    status_code=422,
                )
            if op.operation == "patch":
                if op.fields is None:
                    raise ServiceError(
                        "更新操作必须提供 fields", code="OPERATION_SHAPE", status_code=422
                    )
                if "id" in op.fields and str(op.fields["id"]) != op.target_id:
                    raise ServiceError(
                        "不能修改元素 id", code="VALIDATION_FAILED", status_code=422
                    )
            elif op.fields is not None:
                raise ServiceError(
                    "删除操作不能提供 fields", code="OPERATION_SHAPE", status_code=422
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
            "同一次写入不能重复作用于同一目标", code="TARGET_DUPLICATE", status_code=422
        )

    item_ids = [str(uuid4()) for _ in parsed_ops]
    all_ids = set(existing) | set(targets.values())
    items: list[ParsedItem] = []
    noops: list[dict[str, Any]] = []

    for n, op in enumerate(parsed_ops):
        deps: set[str] = set()

        def resolve(value, n=n, deps=deps):
            if isinstance(value, dict):
                if "client_ref" not in value or set(value) != {"client_ref"}:
                    raise ServiceError(
                        f"无效的 client_ref 引用：{value}",
                        code="VALIDATION_FAILED",
                        status_code=422,
                    )
                ref = value["client_ref"]
                if ref not in refs or parsed_ops[refs[ref]].operation != "create":
                    raise ServiceError(
                        f"未知新增引用 {ref}", code="CLIENT_REF_UNKNOWN", status_code=422
                    )
                target_index = refs[ref]
                if target_index != n:
                    deps.add(item_ids[target_index])
                return targets[target_index]
            if str(value) not in all_ids:
                raise ServiceError(
                    f"未知引用 {value}", code="REFERENCE_UNKNOWN", status_code=422
                )
            return str(value)

        after: dict[str, Any] | None = None
        if op.operation == "create":
            raw_after = deepcopy(op.fields)
            raw_after["id"] = targets[n]
            after = walk_references(op.target_kind, raw_after, resolve)
        elif op.operation == "patch":
            merged = {**deepcopy(befores[n]), **deepcopy(op.fields)}
            merged["id"] = targets[n]
            after = walk_references(op.target_kind, merged, resolve)

        if after is not None:
            try:
                _prepare_evidence(
                    targets[n], befores[n], after, lookup=lookup, actor=actor, now=now
                )
                after = (
                    TypeAdapter(ELEMENT_MODELS[ElementKind(op.target_kind)])
                    .validate_python(after)
                    .model_dump(mode="json")
                )
            except EvidenceError as exc:
                raise ServiceError(str(exc), code=exc.code, status_code=422) from exc
            except (ValidationError, ValueError) as exc:
                raise ServiceError(
                    f"元素校验失败：{exc}", code="VALIDATION_FAILED", status_code=422
                ) from exc

        if op.operation == "patch" and canonical(befores[n]) == canonical(after):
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
                    field_changes(befores[n], after) if befores[n] and after else []
                ),
                evidence=[],
                reason=op.reason,
                fingerprint=item_fingerprint(internal_op, op.target_kind, targets[n], after),
                depends_on=sorted(deps),
                expected_instance_revision=expected_inst_rev,
            )
        )

    return items, noops


def _validate_instance_structures(
    model: OntologyDraft,
    candidate: dict[str, Any],
    items: list[ParsedItem],
) -> None:
    """Structural (lenient) instance validation: reject unknown types/properties/endpoints."""
    changed = {i.target_id for i in items if i.target_kind in INSTANCE_KINDS}
    if not changed:
        return
    objects = {o["id"]: o for o in candidate.get("material_objects", [])}
    deleted = {i.target_id for i in items if i.operation == "delete"}
    links = [
        link
        for link in candidate.get("material_links", [])
        if (link["id"] in changed or {link["source_id"], link["target_id"]} & changed)
        and not {link["source_id"], link["target_id"]} & deleted
    ]
    ids = (changed & set(objects)) | {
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

        try:
            items, _noops = _parse_ops(
                ops, existing, instance_entries, lookup=lookup, actor=actor, now=now
            )
            if not items:
                return {
                    "written": [],
                    "issues": [],
                    "notices": [],
                    "session_revision": locked.revision,
                }
            if atomic_group_all and len(items) > 1:
                group = str(uuid4())
                for item in items:
                    item.atomic_group_id = group
                _unfold_groups(items)

            # Reconcile evidence ownership/immutability against before state.
            for item in items:
                if item.after is not None and item.target_kind in INSTANCE_KINDS:
                    item.after = instance_store.reconcile_evidence(
                        item.before,
                        item.after,
                        item.target_kind,
                        lookup=lookup,
                        actor=actor,
                        now=now,
                    )

            candidate = apply_items(before_combined, items)
            checked_defs = definitions(candidate)
            checked_defs = reconcile_draft_evidence(
                definitions(before_combined),
                checked_defs,
                lookup=lookup,
                actor_id=actor,
                now=now,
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

            group_items(before_combined, items, references_resolved=True)
            candidate = apply_items(before_combined, items)
            model = OntologyDraft.model_validate(definitions(candidate))
            _no_required_rules(model, items)
            _validate_instance_structures(model, candidate, items)
            check_batch_evidence(db, workspace_id, before_combined, candidate, items, lookup)
            check_identities(db, workspace_id, element_kinds(candidate))

            issues, notices = _completeness_issues_for_items(
                model, candidate, items, dataset_issues
            )

            # Persist definitions + staged instances + change_events in one transaction.
            new_revision = locked.revision + 1
            final_defs = model.model_dump(mode="json")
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
            raise ServiceError(str(exc), code=exc.code, status_code=422) from exc
        except ServiceError:
            if commit:
                db.rollback()
            raise
        except (ValidationError, ValueError) as exc:
            if commit:
                db.rollback()
            raise ServiceError(
                "候选图校验未通过：" + str(exc), code="VALIDATION_FAILED", status_code=422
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


def _active_draft_events(
    db: Session, workspace_id: str, session_id: str, published_seq: int
) -> list[ChangeEventRecord]:
    return list(
        db.scalars(
            select(ChangeEventRecord)
            .where(
                ChangeEventRecord.workspace_id == workspace_id,
                ChangeEventRecord.session_id == session_id,
                ChangeEventRecord.subject == "draft",
                ChangeEventRecord.seq > published_seq,
                ChangeEventRecord.undone_at.is_(None),
            )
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
    """Whether reverting an ``updated`` event can break an element referencing it."""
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
    if ev.target_kind == "object_type" and before.get("extends") != after.get("extends"):
        return True
    return (
        ev.target_kind == "dataset"
        and before.get("columns") != after.get("columns")
        and ref_column is not None
    )


def _compute_undo_closure(
    root_event_id: str,
    active_events: list[ChangeEventRecord],
    current_elements: dict[str, tuple[str, dict[str, Any]]],
    reverse_refs: dict[str, list[tuple[str, str, str | None]]],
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
        if event.subject != "draft":
            raise ServiceError("只能撤销草稿层的变更记录", code="CHANGE_NOT_UNDOABLE", status_code=422)
        published_seq = _last_published_seq(db, workspace_id, session_id)
        if event.seq <= published_seq:
            raise ConflictError("该修改已发布，不能撤销", code="CHANGE_ALREADY_PUBLISHED")
        if event.undone_at is not None:
            raise ConflictError("该修改已撤销", code="CHANGE_ALREADY_UNDONE")

        active_events = _active_draft_events(db, workspace_id, session_id, published_seq)
        baseline = instance_store.baseline(db, workspace_id, session_id)
        current_combined = combined_snapshot(locked.draft_json, baseline)
        current_elements = _snapshot_elements(current_combined)
        reverse_refs = _live_reverse_refs(current_combined)

        selected_ids = _compute_undo_closure(
            event_id, active_events, current_elements, reverse_refs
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

        try:
            restored_defs = definitions(restored_combined)
            model = OntologyDraft.model_validate(restored_defs)
            checked_defs = model.model_dump(mode="json")
            validate_source_columns(checked_defs)
            restored_combined = {**restored_combined, **checked_defs}

            # Validate surviving instances touching any undone instance or changed definition.
            instance_targets = {
                (kind, tid): group[-1].before
                for (kind, tid), group in by_target.items()
                if kind in INSTANCE_KINDS
            }
            if instance_targets:
                objects = {o["id"]: o for o in restored_combined.get("material_objects", [])}
                links = list(restored_combined.get("material_links", []))
                touched_obj_ids = {
                    tid for kind, tid in instance_targets if kind == "material_object"
                }
                touched_link_ids = {
                    tid for kind, tid in instance_targets if kind == "material_link"
                }
                relevant_links = [
                    link
                    for link in links
                    if link["id"] in touched_link_ids
                    or {link["source_id"], link["target_id"]} & touched_obj_ids
                ]
                needed_obj_ids = set(touched_obj_ids) | {
                    end for link in relevant_links for end in (link["source_id"], link["target_id"])
                }
                validate_instances(
                    model,
                    [objects[oid] for oid in needed_obj_ids if oid in objects],
                    relevant_links,
                )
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


def list_unpublished_changes(
    db: Session,
    workspace_id: str,
    session_id: str,
    *,
    target_id: str | None = None,
    actor_id: str | None = None,
    actor_kind: ActorKind | None = None,
    include_undone: bool = False,
    limit: int = 50,
    cursor: str | None = None,
) -> dict[str, Any]:
    """Return this session's unpublished draft changes (MM-03, plan §1.A.4)."""
    session = db.get(ModelingSessionRecord, session_id)
    if session is None or session.workspace_id != workspace_id:
        raise NotFoundError("建模会话不存在")

    published_seq = _last_published_seq(db, workspace_id, session_id)
    active_events = _active_draft_events(db, workspace_id, session_id, published_seq)
    total_active = len(active_events)

    baseline = instance_store.baseline(db, workspace_id, session_id)
    current_combined = combined_snapshot(session.draft_json, baseline)
    current_elements = _snapshot_elements(current_combined)
    reverse_refs = _live_reverse_refs(current_combined)

    query = select(ChangeEventRecord).where(
        ChangeEventRecord.workspace_id == workspace_id,
        ChangeEventRecord.session_id == session_id,
        ChangeEventRecord.subject == "draft",
        ChangeEventRecord.seq > published_seq,
    )
    if not include_undone:
        query = query.where(ChangeEventRecord.undone_at.is_(None))
    if target_id:
        query = query.where(ChangeEventRecord.target_id == target_id)
    if actor_id:
        query = query.where(ChangeEventRecord.actor_id == actor_id)
    if actor_kind:
        query = query.where(ChangeEventRecord.actor_kind == actor_kind)

    if cursor:
        anchor = db.get(ChangeEventRecord, cursor)
        if (
            anchor is None
            or anchor.workspace_id != workspace_id
            or anchor.session_id != session_id
            or anchor.subject != "draft"
            or anchor.seq <= published_seq
        ):
            raise ServiceError("游标无效", code="INVALID_CURSOR", status_code=422)
        query = query.where(
            or_(
                ChangeEventRecord.seq < anchor.seq,
                and_(
                    ChangeEventRecord.seq == anchor.seq,
                    ChangeEventRecord.id < anchor.id,
                ),
            )
        )

    rows = list(
        db.scalars(
            query.order_by(ChangeEventRecord.seq.desc(), ChangeEventRecord.id.desc()).limit(
                limit + 1
            )
        ).all()
    )
    page = rows[:limit]
    actor_ids = sorted({row.actor_id for row in page})
    names: dict[str, str] = {}
    if actor_ids:
        for user in db.scalars(select(UserRecord).where(UserRecord.id.in_(actor_ids))):
            names[user.id] = user.display_name or user.username

    # Build element context for labels (live snapshot + event before/after fallbacks).
    label_elements = dict(current_elements)
    for row in page:
        snap = row.after or row.before
        if snap and row.target_id and row.target_kind and row.target_id not in label_elements:
            label_elements[row.target_id] = (row.target_kind, snap)

    active_ids = {ev.id for ev in active_events}
    items: list[UnpublishedChangeRead] = []
    for row in page:
        snap = row.after or row.before or {}
        kind = row.target_kind or ""
        tid = row.target_id or ""
        dependents: list[str] = []
        if row.id in active_ids:
            closure = _compute_undo_closure(
                row.id, active_events, current_elements, reverse_refs
            )
            dependents = sorted(closure - {row.id})
        items.append(
            UnpublishedChangeRead(
                id=row.id,
                workspace_id=row.workspace_id,
                session_id=row.session_id,
                at=row.at,
                seq=row.seq,
                actor_id=row.actor_id,
                actor_display_name=names.get(row.actor_id),
                actor_kind=row.actor_kind,
                action=row.action,
                target_kind=kind,
                target_id=tid,
                display_name=element_label(kind, snap, label_elements),
                owner_label=owner_label(kind, snap, label_elements),
                before=row.before,
                after=row.after,
                field_changes=(
                    field_changes(row.before, row.after)
                    if row.before and row.after
                    else []
                ),
                atomic_group_id=row.atomic_group_id,
                undone=row.undone_at is not None,
                undone_at=row.undone_at,
                cause_id=row.cause_id,
                dependent_event_ids=dependents,
            )
        )

    return UnpublishedChangesPageRead(
        items=items,
        next_cursor=page[-1].id if len(rows) > limit else None,
        total_active=total_active,
    ).model_dump(mode="json")


# --- live pre-publish issue calculation (MM-02, plan §1.A.6) ------------------


def collect_publish_issues(
    db: Session,
    session: ModelingSessionRecord,
    *,
    settings=None,
) -> dict[str, Any]:
    """Compute all blocking pre-publish issues live from the current session draft."""
    from ontofoundry_api.services.sessions import _definition_changes, version_snapshot

    resolved_settings = settings if settings is not None else get_settings()
    workspace_id = session.workspace_id
    space = db.get(WorkspaceRecord, workspace_id)
    if space is None:
        raise NotFoundError("工作空间不存在")
    latest = version_snapshot(db, workspace_id, space.current_version_id)
    draft = deepcopy(session.draft_json)

    issues: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []

    report = validation_report(draft)
    warnings.extend(report.get("warnings") or [])
    for err in report.get("errors") or []:
        issues.append(
            {
                "target_kind": None,
                "target_id": None,
                "code": err.get("code") or "VALIDATION_FAILED",
                "message": err.get("message") or str(err),
                "category": "structure",
            }
        )

    for check in dataset_checks(db, workspace_id, latest, draft, resolved_settings):
        if not check["valid"]:
            for diag in check["diagnostics"]:
                if diag.get("severity", "error") == "error":
                    issues.append(
                        {
                            "target_kind": "dataset",
                            "target_id": check["dataset_id"],
                            "code": diag.get("code") or "DATASET_SOURCE_INVALID",
                            "message": f"数据集 {check.get('display_name') or check['name']}：{diag['message']}",
                            "category": "dataset",
                        }
                    )

    if report["publishable"]:
        model = OntologyDraft.model_validate(draft)
        changed_defs = [
            Change(c["kind"], c["id"], c.get("after"), c.get("before"))
            for c in _definition_changes(latest, draft)
            if c["kind"] not in INSTANCE_KINDS
        ]
        issues.extend(definition_issue_entries(model, changed_defs))

        impact, notices = instance_store.publish_impact_with_notices(
            db, workspace_id, draft, session.id
        )
        for item in impact["affected_instances"]:
            issues.append(
                {
                    "target_kind": item["target_kind"],
                    "target_id": item["target_id"],
                    "code": "INSTANCE_CHECK_FAILED",
                    "message": item["reason"],
                    "category": "instance",
                }
            )
        for notice in notices:
            warnings.append(
                {
                    "severity": "warning",
                    "code": "RULE_NOT_CHECKED",
                    "message": notice,
                }
            )

    return PublishIssuesRead(
        publishable=len(issues) == 0,
        issues=issues,
        warnings=warnings,
    ).model_dump(mode="json")
