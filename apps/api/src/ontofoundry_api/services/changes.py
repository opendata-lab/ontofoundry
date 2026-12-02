"""Shared proposal/acceptance checks and direct draft human saves (MM-01, MM-05)."""

from uuid import uuid4

from fastapi.encoders import jsonable_encoder

from ontofoundry_api.contracts.proposals import ParsedItem, item_fingerprint
from ontofoundry_api.db_models import utc_now
from ontofoundry_api.domain.canonical import element_sha256
from ontofoundry_api.domain.evidence import EvidenceError, reconcile_draft_evidence
from ontofoundry_api.domain.models import COLLECTIONS, ElementKind
from ontofoundry_api.services.draft_writes import (
    DraftChangeOp,
    apply_changes,
    serialized_session,
)
from ontofoundry_api.services.element_diff import element_changes
from ontofoundry_api.services.element_save import (
    calculate_element_save,
    check_confirmations,
)
from ontofoundry_api.services.errors import ConflictError, ServiceError
from ontofoundry_api.services.materials_lookup import material_lookup
from ontofoundry_api.services.proposal_apply import trial_apply
from ontofoundry_api.services.session_gate import lock_session, require_draft_edit


def check_proposal(db, workspace_id, session, items, settings, **kwargs):
    """Structure, references, graph and boolean conditions, allowing incompleteness."""
    return trial_apply(db, workspace_id, session, items, settings, **kwargs)


def check_accept(db, workspace_id, session, items, settings, **kwargs):
    """The proposal checks plus the existing AC acceptance rules."""
    return trial_apply(db, workspace_id, session, items, settings, accepting=True, **kwargs)


def _items(before, after):
    items = []
    for ordinal, change in enumerate(element_changes(before, after)):
        kind, identity = change["element_kind"], change["element_id"]
        old, new = change["before"], change["after"]
        operation = {"created": "create", "updated": "update", "deleted": "delete"}[change["change"]]
        items.append(
            ParsedItem(
                id=str(uuid4()),
                ordinal=ordinal,
                client_ref=None,
                operation=operation,
                target_kind=kind,
                target_id=identity,
                expected_target_hash=(
                    element_sha256(old, collection=COLLECTIONS[ElementKind(kind)]) if old else None
                ),
                before=old,
                after=new,
                field_changes=change["field_changes"],
                evidence=[],
                reason="人工保存",
                fingerprint=item_fingerprint(operation, kind, identity, new),
            )
        )
    if len(items) > 1:
        group = str(uuid4())
        for item in items:
            item.atomic_group_id = group
    return items


def _ops_from_diff(before, after) -> list[DraftChangeOp]:
    ops: list[DraftChangeOp] = []
    for change in element_changes(before, after):
        kind, identity = change["element_kind"], change["element_id"]
        new = change["after"]
        if change["change"] == "created":
            ops.append(
                DraftChangeOp(
                    operation="create",
                    target_kind=kind,
                    target_id=identity,
                    fields={k: v for k, v in new.items() if k != "id"},
                    reason="人工保存",
                )
            )
        elif change["change"] == "updated":
            ops.append(
                DraftChangeOp(
                    operation="patch",
                    target_kind=kind,
                    target_id=identity,
                    fields={k: v for k, v in new.items() if k != "id"},
                    reason="人工保存",
                )
            )
        else:
            ops.append(
                DraftChangeOp(
                    operation="delete",
                    target_kind=kind,
                    target_id=identity,
                    reason="人工保存",
                )
            )
    return ops


def _calculate(db, workspace_id, session, body, settings, actor):
    if session.revision != body.expected_session_revision:
        raise ConflictError("草稿已更新，请重新打开后再保存", code="SESSION_REVISION_CHANGED")
    require_draft_edit(db, session)
    try:
        if body.draft.get("schema_version") != "core-1":
            raise ValueError("只接受 core-1 草稿")
        calculation = calculate_element_save(
            session.draft_json,
            body.draft,
            body.target_kind,
            body.target_id,
        )
        # Reconcile only the bounded candidate, so unrelated evidence cannot be
        # silently rewritten or used to mask an out-of-scope client edit.
        calculation.session_draft = reconcile_draft_evidence(
            session.draft_json,
            calculation.session_draft,
            lookup=material_lookup(db, settings, workspace_id),
            actor_id=actor,
            now=utc_now(),
        )
        return calculation
    except EvidenceError as exc:
        raise ServiceError(str(exc), code=exc.code, status_code=422) from exc
    except (ValueError, KeyError) as exc:
        raise ServiceError(
            "内容校验失败：" + str(exc), code="ELEMENT_VALIDATION_FAILED", status_code=422
        ) from exc


def preview_element_save(db, workspace_id, session_id, body, settings, actor):
    session = lock_session(db, workspace_id, session_id)
    calculation = _calculate(db, workspace_id, session, body, settings, actor)
    return {"session_revision": session.revision, "affected_items": calculation.affected_items}


def save_element(db, workspace_id, session_id, body, settings, actor):
    from ontofoundry_api.services.sessions import session_response

    with serialized_session(db, workspace_id, session_id) as session:
        calculation = _calculate(db, workspace_id, session, body, settings, actor)
        check_confirmations(calculation.affected_items, body.affected_items)
        ops = _ops_from_diff(session.draft_json, calculation.session_draft)
        issues = []
        if ops:
            result = apply_changes(
                db,
                session,
                ops,
                actor,
                settings=settings,
                actor_kind="human",
                expected_session_revision=body.expected_session_revision,
                atomic_group_all=True,
                commit=True,
            )
            issues = result["issues"]
            db.refresh(session)
        response = jsonable_encoder(session_response(db, session))
        response["write_issues"] = issues
        return response
