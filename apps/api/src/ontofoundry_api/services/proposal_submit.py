"""Check a run's result and store it as a batch in one transaction (SC-05).

The agent is still running when it submits, so every rejection reaches it as
tool output it can fix; nothing is checked again after the run ends."""

import logging
from datetime import UTC, timedelta

from sqlalchemy import select

from ontofoundry_api.contracts.proposal_submit import (
    NoChangeResponse,
    ProposalSubmitIssue,
    ProposalSubmitResponse,
)
from ontofoundry_api.contracts.proposals import (
    MAX_ITEMS,
    ParsedBatch,
    RunContext,
    result_digest,
)
from ontofoundry_api.db_models import ProposalBatchRecord, utc_now
from ontofoundry_api.services.changes import check_proposal
from ontofoundry_api.services.errors import ServiceError
from ontofoundry_api.services.material_store import discard_new_files, keep_new_files
from ontofoundry_api.services.pending_merge import merge, pending_items
from ontofoundry_api.services.proposal_apply import parse_agent
from ontofoundry_api.services.proposals import (
    batch_item_count,
    store_batch,
    submitted_batch,
)
from ontofoundry_api.services.run_status import ACTIVE_RUN_STATUSES
from ontofoundry_api.services.session_gate import lock_session

logger = logging.getLogger(__name__)

# Rejected submissions after the first that a run may repair (CO-02): ten
# submissions of different content in all (AI-10, 2026-11-16); checks happen on submit.
REPAIR_LIMIT = 9


def context_from_manifest(manifest):
    if manifest.get("invalidated") or "pinned_draft" not in manifest:
        raise ServiceError(
            "运行固定上下文已失效，请重新运行",
            code="RUN_CONTEXT_INVALIDATED",
            status_code=409,
        )
    return RunContext(
        **{
            key: manifest[key]
            for key in (
                "workspace_id",
                "session_id",
                "run_token",
                "base_version_sha256",
                "source_session_revision",
                "source_draft_sha256",
            )
        },
        base_version_id=manifest.get("base_version_id"),
        draft=manifest["pinned_draft"],
        instance_baseline=manifest.get("instance_baseline", {}),
    )


def _reason(exc):
    """The message plus its structured diagnostics: the agent can only fix
    what it can read (a bare "来源未就绪" hid SOURCE_NOT_REGISTERED)."""
    parts = [str(exc)]
    for item in (getattr(exc, "details", None) or {}).get("diagnostics") or []:
        if isinstance(item, dict) and item.get("message"):
            where = item.get("path") or ""
            parts.append(f"[{item.get('code', '')}] {where} {item['message']}".strip())
    return "；".join(parts)


def _rejected(code, message, repair_used=0, problems=None):
    problems = problems or [(code, message)]
    return ProposalSubmitResponse(
        passed=False,
        errors=[
            ProposalSubmitIssue(code=c, message=f"错误 [{c}]：{m}。本次整批提交未通过，未入库。")
            for c, m in problems
        ],
        reviewable_count=0,
        repair_used=repair_used,
        repair_limit=REPAIR_LIMIT,
    )


def _round(manifest, digest):
    """Rounds used if this submission is rejected: the first rejection is the
    check itself; each later rejection of different content is one repair."""
    used = int(manifest.get("repair_used") or 0)
    last = manifest.get("last_failed_sha256")
    return used + int(bool(last) and last != digest)


def _next_updated_at(previous):
    """Ensure updated_at strictly advances even within one microsecond for CAS checks."""
    now = utc_now()
    if previous is None:
        return now
    prev_utc = previous.replace(tzinfo=UTC) if previous.tzinfo is None else previous.astimezone(UTC)
    return now if now > prev_utc else prev_utc + timedelta(microseconds=1)


def _record_rejection(db, workspace_id, session_id, digest):
    """Persist the round in its own transaction; the batch attempt rolled back."""
    session = lock_session(db, workspace_id, session_id)
    manifest = dict(session.run_manifest_json or {})
    used = _round(manifest, digest)
    session.run_manifest_json = {**manifest, "repair_used": used, "last_failed_sha256": digest}
    session.updated_at = _next_updated_at(session.updated_at)
    db.commit()
    return used


def _receipt(db, batch, repair_used=0):
    return ProposalSubmitResponse(
        passed=True, errors=[], reviewable_count=batch_item_count(db, batch), batch_id=batch.id,
        repair_used=repair_used, repair_limit=REPAIR_LIMIT,
    )


def supersede(db, session, pending, fate, batch, actor_id):
    """The old pending items give way to the merged batch; each fate is in the change log."""
    from ontofoundry_api.services import change_log

    now = utc_now()
    for row in pending:
        before = change_log.proposal_snapshot(status=row.status, operation=row.operation,
                                              before=row.before_json, after=row.after_json)
        row.status = "superseded"
        row.status_reason = {"revised": "已由智能体修订", "withdrawn": "已由智能体撤回", "carried": "已并入新批次"}[fate[row.id]]
        change_log.record_proposal_event(
            db, workspace_id=session.workspace_id, session_id=session.id, actor_id=actor_id,
            actor_kind="agent", action="revised" if fate[row.id] == "revised" else "superseded",
            target_kind=row.target_kind, target_id=row.target_id, proposal_id=row.id,
            batch_id=row.batch_id, before=before,
            after=change_log.proposal_snapshot(status="superseded", operation=row.operation,
                                               before=row.before_json, after=row.after_json),
            cause_id=None, at=now, run_token=session.dataagent_run_token,
        )
    db.flush()


def submit_result(db, settings, workspace_id, session_id, run_token, raw, *, actor_id=None):
    """Returns the outcome; the caller has already verified the run credential."""
    session = lock_session(db, workspace_id, session_id)
    if session.dataagent_run_token != run_token:
        return _rejected("RUN_NOT_CURRENT", "本轮运行已不是会话的当前运行，请重新发起建模")
    digest = result_digest(run_token, raw)
    # Before the pending gate: a retry after a lost response finds its own batch.
    existing = submitted_batch(db, workspace_id, session_id, run_token)
    if existing is not None:
        if existing.result_sha256 == digest:
            used = int((session.run_manifest_json or {}).get("repair_used") or 0)
            return _receipt(db, existing, used)
        return _rejected("RUN_ALREADY_SUBMITTED", "本轮已提交过不同内容的结果，不能再次提交")
    if (session.run_manifest_json or {}).get("no_changes"):
        return _rejected("RUN_ALREADY_SUBMITTED", "本轮已登记为仅答复，不能再提交提案结果")
    if session.task_status not in ACTIVE_RUN_STATUSES:
        return _rejected("RUN_NOT_ACTIVE", "本轮运行已结束，不能再提交结果")
    manifest = dict(session.run_manifest_json or {})
    resolved_actor = (
        actor_id
        or manifest.get("started_by")
        or ((manifest.get("input_files") or {}).get("mcp_access") or {}).get("user_id")
        or session.created_by
    )
    if _round(manifest, digest) > REPAIR_LIMIT:
        return _rejected(
            "REPAIR_BUDGET_EXHAUSTED",
            f"本轮修正最多 {REPAIR_LIMIT} 轮，已用完，结果未提交。请在回答中说明未通过的问题；用户再次发送消息时，可在本轮成果上继续",
            int(manifest.get("repair_used") or 0),
        )
    try:
        context = context_from_manifest(manifest)
        pending = pending_items(db, session)
        parsed = parse_agent(db, settings, session, raw, context, check=not pending)
        fate: dict[str, str] = {}
        if pending:
            # One pending batch per session (AI-08): the result absorbs what is pending.
            parsed, fate = merge(
                parsed, pending, import_batch_id=manifest.get("session_material_import_batch_id"),
            )
            if len(parsed.items) > MAX_ITEMS:
                raise ServiceError(
                    f"与待审提案合并后超过 {MAX_ITEMS} 条", code="RESULT_SCHEMA_INVALID", status_code=422,
                )
            trial = check_proposal(db, workspace_id, session, parsed.items, settings)
            parsed = ParsedBatch(parsed.id, parsed.result_sha256, trial.items)
        batch = store_batch(
            db, workspace_id=workspace_id, session_id=session_id,
            task_id=session.dataagent_task_id, manifest=manifest, parsed=parsed,
            actor_id=resolved_actor, actor_kind="agent",
        )
        if pending:
            supersede(db, session, pending, fate, batch, resolved_actor)
    except ServiceError as exc:
        db.rollback()
        discard_new_files(db)
        return _rejected(exc.code, _reason(exc), _record_rejection(db, workspace_id, session_id, digest),
                         problems=(exc.details or {}).get("problems"))
    except Exception:
        # Reported to the agent like any rejection, so it never looks like an outage.
        logger.exception("Unexpected proposal submit failure")
        db.rollback()
        discard_new_files(db)
        used = _record_rejection(db, workspace_id, session_id, digest)
        return _rejected("RESULT_CHECK_FAILED", "建模结果校验异常，请按本轮契约重新生成", used)
    # A passing submission after a rejection is the repair that fixed it.
    used = _round(manifest, digest)
    session.run_manifest_json = {**manifest, "repair_used": used}
    receipt = _receipt(db, batch, used)
    session.result_state = "done"
    session.result_warnings = []
    session.task_detail = f"已生成 {receipt.reviewable_count} 条提案，请在“提案”中审阅"
    # Settled here, so reconcile_run has nothing left to claim for this task;
    # it only covers a submission made before the task id was registered.
    if session.dataagent_task_id:
        session.last_result_task_id = session.dataagent_task_id
    session.updated_at = _next_updated_at(session.updated_at)
    db.commit()
    keep_new_files(db)
    return receipt


NO_CHANGE_DETAIL = "本轮仅作答复，未修改提案"


def record_no_change(db, workspace_id, session_id, run_token, reason: str = "") -> NoChangeResponse:
    """Record an explicit answer-only turn so reconcile_run settles cleanly without proposals."""
    session = lock_session(db, workspace_id, session_id)
    if session.dataagent_run_token != run_token:
        return NoChangeResponse(
            passed=False,
            errors=[ProposalSubmitIssue(code="RUN_NOT_CURRENT", message="错误 [RUN_NOT_CURRENT]：本轮运行已不是会话的当前运行，请重新发起。")],
        )
    manifest = dict(session.run_manifest_json or {})
    if manifest.get("no_changes"):
        return NoChangeResponse(passed=True, detail=NO_CHANGE_DETAIL)
    if submitted_batch(db, workspace_id, session_id, run_token) is not None:
        return NoChangeResponse(
            passed=False,
            errors=[ProposalSubmitIssue(code="RUN_ALREADY_SUBMITTED", message="错误 [RUN_ALREADY_SUBMITTED]：本轮已提交过提案，不能再登记为仅答复。")],
        )
    if session.task_status not in ACTIVE_RUN_STATUSES or manifest.get("invalidated"):
        return NoChangeResponse(
            passed=False,
            errors=[ProposalSubmitIssue(code="RUN_NOT_ACTIVE", message="错误 [RUN_NOT_ACTIVE]：本轮运行已结束，不能再登记仅答复。")],
        )
    latest_query = (
        select(ProposalBatchRecord)
        .where(
            ProposalBatchRecord.workspace_id == workspace_id,
            ProposalBatchRecord.session_id == session_id,
        )
        .order_by(ProposalBatchRecord.created_at.desc(), ProposalBatchRecord.id.desc())
    )
    if session.human_batch_id:
        latest_query = latest_query.where(ProposalBatchRecord.id != session.human_batch_id)
    if session.published_revision is not None:
        latest_query = latest_query.where(
            ProposalBatchRecord.source_session_revision >= session.published_revision
        )
    latest_batch = db.scalar(latest_query.limit(1))
    cleaned = " ".join((reason or "").split())[:200]
    session.run_manifest_json = {
        **manifest,
        "no_changes": True,
        **({"no_changes_reason": cleaned} if cleaned else {}),
        **({"preserved_batch_id": latest_batch.id} if latest_batch is not None else {}),
    }
    session.result_state = "done"
    session.result_warnings = []
    session.task_detail = NO_CHANGE_DETAIL
    if session.dataagent_task_id:
        session.last_result_task_id = session.dataagent_task_id
    session.updated_at = _next_updated_at(session.updated_at)
    db.commit()
    return NoChangeResponse(passed=True, detail=NO_CHANGE_DETAIL)
