from sqlalchemy import select

from ontofoundry_api.db_models import (
    ModelingSessionRecord,
    ProposalBatchRecord,
    ProposalItemRecord,
)
from ontofoundry_api.services.errors import ConflictError, NotFoundError
from ontofoundry_api.services.instance_store import lock_workspace, require_open_session


def lock_session(db, workspace_id, session_id, *, allow_abandoned=False):
    lock_workspace(db, workspace_id)
    session = db.scalar(select(ModelingSessionRecord).where(
        ModelingSessionRecord.id == session_id,
        ModelingSessionRecord.workspace_id == workspace_id,
    ).with_for_update().execution_options(populate_existing=True))
    if session is None:
        raise NotFoundError("会话不存在")
    if not allow_abandoned:
        require_open_session(session)
    return session


# Legacy run-status columns (`task_status`, `result_state`, `dataagent_task_mode`,
# `dataagent_task_id`) are no longer updated after the Phase 2 conversation
# simplification (MM-04) and will be dropped in Phase 3. Ignore stale values so
# pre-upgrade sessions stuck in `running` can still edit drafts and publish.
SETTLED_RESULTS = frozenset({"done", "failed_permanent"})


def result_pending(session):
    """Deprecated in Phase 2; kept until Phase 3 removes legacy columns."""
    return False


def occupied(session):
    """Deprecated in Phase 2; conversation concurrency checks DataAgent directly."""
    return False


def has_pending(db, session):
    return db.scalar(select(ProposalItemRecord.id).where(
        ProposalItemRecord.workspace_id == session.workspace_id,
        ProposalItemRecord.session_id == session.id,
        ProposalItemRecord.status == "pending",
    ).limit(1)) is not None


def require_idle(session):
    require_open_session(session)


def require_draft_edit(db, session):
    require_idle(session)
    if has_pending(db, session):
        raise ConflictError("请先处理完待审提案，或在提案上修订", code="PENDING_PROPOSALS")


def require_current_batch(db, session, batch_id):
    batch = db.get(ProposalBatchRecord, batch_id)
    if batch is not None and batch_closed(session, batch):
        raise ConflictError("该批次已发布，提案只读", code="PROPOSAL_BATCH_PUBLISHED")
    if batch is None or batch_read_only(session, batch):
        raise ConflictError("新一轮已开始，旧批次只读", code="PROPOSAL_BATCH_READ_ONLY")


def batch_closed(session, batch):
    """Decided before the session's last publish: part of a published version."""
    return session.published_revision is not None and batch.source_session_revision < session.published_revision


def batch_read_only(session, batch):
    """Closed batches never change; an older agent batch is read-only once a newer run started."""
    if batch_closed(session, batch):
        return True
    manifest = session.run_manifest_json or {}
    # The next run can reuse the same pending material import after a retry,
    # and an explicit no-change Q&A turn keeps the latest open batch reviewable.
    if batch.id in (
        session.human_batch_id,
        manifest.get("session_material_import_batch_id"),
        manifest.get("preserved_batch_id") if manifest.get("no_changes") else None,
    ):
        return False
    return manifest.get("source_session_revision", -1) > batch.source_session_revision
