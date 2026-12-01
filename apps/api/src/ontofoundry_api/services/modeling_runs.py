"""Modeling run lifecycle and idempotent result settlement."""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import update

from ontofoundry_api.db_models import ModelingSessionRecord, utc_now
from ontofoundry_api.services.dataagent import (
    DataAgentClient,
    DataAgentError,
    session_client,
)
from ontofoundry_api.services.model_result import reconcile_run
from ontofoundry_api.services.proposals import submitted_batch
from ontofoundry_api.services.run_status import (
    ACTIVE_RUN_STATUSES,
    TERMINAL_RUN_STATUSES,
    to_run_status,
)

logger = logging.getLogger(__name__)

def _detail(status: str, error: object = None) -> str:
    if status in {"waiting", "queued", "submitting"}:
        return "等待 DataAgent 调度"
    if status in {"waiting_input", "waiting_permission"}:
        return "DataAgent 正在等待用户确认"
    if status == "running":
        return "DataAgent 正在处理"
    if status == "finished":
        return "DataAgent 处理完成"
    if status in {"suspended", "cancelled"}:
        return "已取消"
    if isinstance(error, dict):
        return str(
            error.get("message")
            or error.get("detail")
            or error.get("code")
            or "DataAgent 执行失败"
        )
    return str(error or "DataAgent 执行失败")


def _is_stale(updated_at: datetime) -> bool:
    if updated_at.tzinfo is None:
        updated_at = updated_at.replace(tzinfo=UTC)
    return utc_now() - updated_at > timedelta(seconds=120)


def _fail_stale_submission(
    session_factory,
    item: ModelingSessionRecord,
    *,
    detail: str,
) -> bool:
    """Release only the stale submitting generation observed by this request.

    Re-read the locked session row before mutating so a /proposals or /no-change
    callback that committed while querying DataAgent is never overwritten.
    """
    from ontofoundry_api.services.errors import NotFoundError
    from ontofoundry_api.services.session_gate import lock_session

    token = str(item.dataagent_run_token or "")
    for _ in range(3):
        with session_factory() as db:
            try:
                current = lock_session(db, item.workspace_id, item.id, allow_abandoned=True)
            except NotFoundError:
                return False
            if (
                current.task_status != "submitting"
                or str(current.dataagent_run_token or "") != token
                or current.dataagent_task_id is not None
            ):
                return False
            expected_updated_at = current.updated_at
            expected_result_state = current.result_state
            manifest = dict(current.run_manifest_json or {})
            settled = (
                submitted_batch(db, current.workspace_id, current.id, token) is not None
                or bool(manifest.get("no_changes"))
            )
            values: dict[str, Any] = {
                "dataagent_task_id": None,
                "task_status": "failed",
                "updated_at": utc_now(),
            }
            if not settled:
                values.update(
                    task_detail=detail,
                    result_state="failed_permanent",
                    run_manifest_json={**manifest, "invalidated": True},
                )
            changed = db.execute(
                update(ModelingSessionRecord)
                .where(
                    ModelingSessionRecord.id == item.id,
                    ModelingSessionRecord.task_status == "submitting",
                    ModelingSessionRecord.dataagent_run_token == token,
                    ModelingSessionRecord.dataagent_task_id.is_(None),
                    ModelingSessionRecord.updated_at == expected_updated_at,
                    ModelingSessionRecord.result_state == expected_result_state,
                )
                .values(**values)
            )
            if changed.rowcount == 1:
                db.commit()
                return True
            db.rollback()
    return False


def _persist_task_projection(
    session_factory,
    session_id: str,
    *,
    task_id: str | None,
    upstream_status: str,
    detail: str,
) -> str | None:
    from ontofoundry_api.services.errors import NotFoundError
    from ontofoundry_api.services.session_gate import lock_session

    status = to_run_status(upstream_status)
    for _ in range(3):
        with session_factory() as db:
            probe = db.get(ModelingSessionRecord, session_id)
            if probe is None:
                return None
            try:
                current = lock_session(db, probe.workspace_id, session_id, allow_abandoned=True)
            except NotFoundError:
                return None
            if current.dataagent_task_id != task_id:
                return None
            expected_updated_at = current.updated_at
            expected_result_state = current.result_state
            manifest = dict(current.run_manifest_json or {})
            # A submitted batch or explicit no-change settles the run's result (SC-10):
            # a later finish, failure, or stop changes the run status only.
            settled = (
                submitted_batch(db, current.workspace_id, session_id, current.dataagent_run_token)
                is not None
                or bool(manifest.get("no_changes"))
            )
            values: dict[str, Any] = {
                "task_status": status,
                "updated_at": utc_now(),
            }
            if not settled:
                values["task_detail"] = detail
            if status in {"failed", "cancelled"} and not settled:
                values["result_state"] = "failed_permanent"
                values["last_result_task_id"] = task_id
                if status == "cancelled":
                    values["run_manifest_json"] = {**manifest, "invalidated": True}
            changed = db.execute(
                update(ModelingSessionRecord)
                .where(
                    ModelingSessionRecord.id == session_id,
                    ModelingSessionRecord.dataagent_task_id == task_id,
                    ModelingSessionRecord.updated_at == expected_updated_at,
                    ModelingSessionRecord.result_state == expected_result_state,
                )
                .values(**values)
            )
            if changed.rowcount == 1:
                db.commit()
                return status
            db.rollback()
    return None


def replacement_task_id(messages: list[dict[str, Any]], task_id: str) -> str | None:
    """The task DataAgent started to continue `task_id`'s turn, if any: the
    latest assistant message after it that belongs to another task."""
    seen = False
    found = None
    for message in messages:
        current = str(message.get("task_id") or "")
        if current == task_id:
            seen = True
        elif seen and current and message.get("sender_type") == "assistant":
            found = current
    return found


def _adopt_replacement(session_factory, session_id: str, old: str, new: str) -> bool:
    with session_factory() as db:
        changed = db.execute(
            update(ModelingSessionRecord)
            .where(
                ModelingSessionRecord.id == session_id,
                ModelingSessionRecord.dataagent_task_id == old,
            )
            .values(
                dataagent_task_id=new,
                task_status="running",
                task_detail="DataAgent 恢复了中断的任务，继续处理",
                updated_at=utc_now(),
            )
        )
        db.commit()
    return changed.rowcount == 1


async def _reconcile_stale_submission(
    app,
    item: ModelingSessionRecord,
    messages: list[dict[str, Any]],
    dataagent: DataAgentClient,
) -> tuple[str | None, dict[str, Any] | None]:
    token = str(item.dataagent_run_token or "")
    task_id = next(
        (
            str(message.get("task_id"))
            for message in reversed(messages)
            if message.get("task_id")
            and token
            and token in str(message.get("content") or "")
        ),
        None,
    )
    if task_id:
        from ontofoundry_api.services.errors import NotFoundError
        from ontofoundry_api.services.session_gate import lock_session

        task = await dataagent.task(task_id)
        upstream_status = str(task.get("task_status") or "")
        for _ in range(3):
            with app.state.session_factory() as db:
                try:
                    current = lock_session(db, item.workspace_id, item.id, allow_abandoned=True)
                except NotFoundError:
                    return None, None
                if (
                    current.task_status != "submitting"
                    or str(current.dataagent_run_token or "") != token
                    or current.dataagent_task_id is not None
                ):
                    return None, None
                expected_updated_at = current.updated_at
                expected_result_state = current.result_state
                manifest = current.run_manifest_json or {}
                settled = (
                    submitted_batch(db, current.workspace_id, current.id, token) is not None
                    or bool(manifest.get("no_changes"))
                )
                values: dict[str, Any] = {
                    "dataagent_task_id": task_id,
                    "task_status": to_run_status(upstream_status),
                    "updated_at": utc_now(),
                }
                if not settled:
                    values["task_detail"] = _detail(upstream_status, task.get("error"))
                else:
                    values["last_result_task_id"] = task_id
                claimed = db.execute(
                    update(ModelingSessionRecord)
                    .where(
                        ModelingSessionRecord.id == item.id,
                        ModelingSessionRecord.task_status == "submitting",
                        ModelingSessionRecord.dataagent_run_token == token,
                        ModelingSessionRecord.dataagent_task_id.is_(None),
                        ModelingSessionRecord.updated_at == expected_updated_at,
                        ModelingSessionRecord.result_state == expected_result_state,
                    )
                    .values(**values)
                )
                if claimed.rowcount == 1:
                    db.commit()
                    return task_id, task
                db.rollback()
        return None, None

    _fail_stale_submission(
        app.state.session_factory,
        item,
        detail="未找到上次提交对应的 DataAgent 任务，请重试",
    )
    return None, None


SYNCABLE_RUN_STATUSES = ACTIVE_RUN_STATUSES
_SYNC_INTERVAL_SECONDS = 3.0
_sync_lock = threading.Lock()
_syncing: set[str] = set()
_last_sync: dict[str, float] = {}


def needs_run_sync(app, item: ModelingSessionRecord) -> bool:
    """Whether a session's stored run state may lag DataAgent: a live task, or a
    finished model run whose result has not been claimed (or awaits a retry)."""
    if not app.state.settings.dataagent_base_url:
        return False
    if item.task_status == "submitting":
        return _is_stale(item.updated_at)
    if not item.dataagent_task_id:
        return False
    if item.task_status in SYNCABLE_RUN_STATUSES:
        return True
    return (
        item.task_status == "finished"
        and item.dataagent_task_mode == "model"
        and (
            item.last_result_task_id != item.dataagent_task_id
            or item.result_state == "processing"
        )
    )


async def sync_session_run(app, workspace_id: str, session_id: str) -> None:
    """Bring one session's run up to date without a conversation view open.

    Session reads schedule this after responding, so a run that finished while
    nobody watched still gets its status and its proposal batch. It reuses the
    view's guarded writes: a projection only lands on the task that still owns
    the session, and results are claimed under the result lease, so concurrent
    reads, views and workers converge on one outcome. Throttled per session.
    """
    now = time.monotonic()
    with _sync_lock:
        if (
            session_id in _syncing
            or now - _last_sync.get(session_id, -1e9) < _SYNC_INTERVAL_SECONDS
        ):
            return
        if len(_last_sync) > 1024:  # forget sessions no longer throttled
            for key in [
                k for k, at in _last_sync.items() if now - at >= _SYNC_INTERVAL_SECONDS
            ]:
                del _last_sync[key]
        _syncing.add(session_id)
        _last_sync[session_id] = now
    try:
        await _sync_session_run(app, workspace_id, session_id)
    except DataAgentError as exc:
        logger.warning("同步会话 %s 的 DataAgent 任务失败：%s", session_id, exc)
    finally:
        with _sync_lock:
            _syncing.discard(session_id)


async def settle_session_run(app, workspace_id: str, session_id: str) -> None:
    """Sync one session's run now, for a reader that needs its outcome.

    Unthrottled: the result lease keeps concurrent settlement to one writer,
    and a DataAgent outage leaves the stored state as it was."""
    try:
        await _sync_session_run(app, workspace_id, session_id)
    except DataAgentError as exc:
        logger.warning("同步会话 %s 的 DataAgent 任务失败：%s", session_id, exc)


async def _sync_session_run(app, workspace_id: str, session_id: str) -> None:
    with app.state.session_factory() as db:
        item = db.get(ModelingSessionRecord, session_id)
        if (
            item is None
            or item.workspace_id != workspace_id
            or not needs_run_sync(app, item)
        ):
            return
        task_id = str(item.dataagent_task_id or "")
        topic_id = str(item.dataagent_topic_id or "")
        status = str(item.task_status or "")

    dataagent = session_client(app, session_id)
    if status == "submitting":
        if not topic_id:
            _fail_stale_submission(app.state.session_factory, item, detail="上次提交未创建可对账的 DataAgent Topic，请重试")
            return
        try:
            recovered, task = await _reconcile_stale_submission(app, item, await dataagent.messages(topic_id), dataagent)
        except DataAgentError:
            _fail_stale_submission(app.state.session_factory, item, detail="上次提交超时，无法确认 DataAgent 任务，请重新发起")
            return
        if not recovered:
            return
        task_id = recovered
        status = to_run_status(str(task.get("task_status") or ""))
    if status in SYNCABLE_RUN_STATUSES:
        task = await dataagent.task(task_id)
        if (
            str(task.get("task_status") or "") == "suspended"
            and not task.get("cancel_requested_at")
            and topic_id
            and (
                replacement := replacement_task_id(
                    await dataagent.messages(topic_id), task_id
                )
            )
            and _adopt_replacement(
                app.state.session_factory, session_id, task_id, replacement
            )
        ):
            task_id = replacement
            task = await dataagent.task(replacement)
        upstream_status = str(task.get("task_status") or "")
        projected = _persist_task_projection(
            app.state.session_factory,
            session_id,
            task_id=task_id,
            upstream_status=upstream_status,
            detail=_detail(upstream_status, task.get("error")),
        )
        if projected is None or projected not in TERMINAL_RUN_STATUSES:
            return
    await settle_result(app, workspace_id, session_id, task_id)


async def settle_result(app, workspace_id: str, session_id: str, task_id: str) -> str:
    """Settle a finished run; wait briefly while another worker holds it."""
    result_state = await reconcile_run(app, workspace_id, session_id, task_id)
    for delay in (2, 4, 8):
        if result_state != "processing":
            break
        await asyncio.sleep(delay)
        result_state = await reconcile_run(app, workspace_id, session_id, task_id)
    return result_state


