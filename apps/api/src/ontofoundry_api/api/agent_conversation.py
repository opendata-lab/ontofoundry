from __future__ import annotations

import asyncio
import codecs
import json
import logging
import re
import threading
from contextlib import suppress
from pathlib import Path
from typing import Any, Literal

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import FileResponse, Response, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from ontofoundry_api.api.auth import Principal, current_principal
from ontofoundry_api.database import get_db
from ontofoundry_api.db_models import MaterialRecord, ModelingSessionRecord, utc_now
from ontofoundry_api.services.access import require_edit, require_read
from ontofoundry_api.services.dataagent import (
    ACTIVE_TASK_STATUSES,
    USER_MESSAGE_MARK,
    DataAgentClient,
    DataAgentError,
    build_turn_prompt,
    has_turn_prompt_marker,
    parse_header_attachments,
    require_dataagent_configuration,
    session_client,
    split_turn_prompt,
)
from ontofoundry_api.services.errors import ConflictError, NotFoundError
from ontofoundry_api.services.instance_store import require_open_session
from ontofoundry_api.services.material_source import (
    MaterialSourceMissing,
    material_source_path,
)
from ontofoundry_api.services.material_types import material_media_type
from ontofoundry_api.services.run_status import to_run_status
from ontofoundry_api.services.sessions import get_modeling_session

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix=("/api/v1/workspaces/{workspace_id}/sessions/{session_id}/agent-conversation"),
    tags=["agent-conversation"],
)

MATERIAL_PATH_PREFIX = "materials"
_STATE_INIT_LOCK = threading.Lock()


class ConversationSettings(BaseModel):
    # The composer's permission-mode picker, passed to DataAgent as is. Other
    # composer settings (model, provider) are DataAgent's to choose and are
    # ignored here.
    permission_mode: Literal["plan", "acceptEdits"] | None = None


class ConversationAttachmentInput(BaseModel):
    model_config = ConfigDict(extra="ignore")

    material_id: str | None = None
    id: str | None = None
    relPath: str | None = None
    rel_path: str | None = None
    name: str | None = None
    mediaType: str | None = None
    size: int | None = None


class ConversationMessageRequest(BaseModel):
    content: str = Field(default="", max_length=12000)
    attachments: list[str | ConversationAttachmentInput] = Field(
        default_factory=list, max_length=50
    )
    metadata: dict[str, Any] = Field(default_factory=dict)
    settings: ConversationSettings = Field(default_factory=ConversationSettings)


class CancelRequest(BaseModel):
    task_id: str = Field(min_length=1)


class InteractionRequest(BaseModel):
    task_id: str = Field(min_length=1)
    kind: Literal["permission", "question"]
    request_id: str = Field(min_length=1)
    payload: dict[str, Any] = Field(default_factory=dict)


# Redact legacy run credentials that may still appear in pre-upgrade DataAgent
# history transcripts.
_RUN_CREDENTIAL = re.compile(r"ofrun\.[A-Za-z0-9_.\-]+")


def redact_credentials(text: str) -> str:
    return _RUN_CREDENTIAL.sub("ofrun.***", text)


def material_attachment_rel_path(material_id: str, name: str) -> str:
    """Stable relative path for a platform material, keeping its filename suffix
    so the conversation SDK recognizes previewable text formats."""
    safe_name = Path(name).name.replace("/", "_").replace("\\", "_") or material_id
    return f"{MATERIAL_PATH_PREFIX}/{material_id}/{safe_name}"


def _parse_material_rel_path(rel_path: str) -> str | None:
    """Extract material_id from `materials/{id}[/{name}]`, or None for DataAgent files."""
    cleaned = rel_path.lstrip("/")
    parts = [part for part in cleaned.split("/") if part]
    if ".." in parts:
        raise HTTPException(400, "非法文件路径")
    if parts and parts[0] == MATERIAL_PATH_PREFIX:
        if len(parts) < 2:
            raise HTTPException(404, "材料已删除或不存在")
        return parts[1]
    return None


def _extract_attachment_material_id(entry: str | ConversationAttachmentInput) -> str:
    if isinstance(entry, str):
        raw = entry.strip()
    else:
        raw = (
            entry.material_id
            or entry.id
            or entry.relPath
            or entry.rel_path
            or ""
        ).strip()
    if not raw:
        raise HTTPException(422, "无效的材料附件标识")
    if raw.lstrip("/").startswith(f"{MATERIAL_PATH_PREFIX}/"):
        try:
            material_id = _parse_material_rel_path(raw)
        except HTTPException as exc:
            raise HTTPException(422, "无效的材料附件标识") from exc
        if not material_id:
            raise HTTPException(422, "无效的材料附件标识")
        return material_id
    if "/" in raw or "\\" in raw or ".." in raw:
        raise HTTPException(422, "无效的材料附件标识")
    return raw


def _resolve_attachments(
    db: Session,
    workspace_id: str,
    raw_attachments: list[str | ConversationAttachmentInput],
) -> list[MaterialRecord]:
    if not raw_attachments:
        return []
    ordered_ids: list[str] = []
    seen: set[str] = set()
    for entry in raw_attachments:
        material_id = _extract_attachment_material_id(entry)
        if material_id not in seen:
            seen.add(material_id)
            ordered_ids.append(material_id)
    rows = db.scalars(
        select(MaterialRecord).where(
            MaterialRecord.workspace_id == workspace_id,
            MaterialRecord.id.in_(ordered_ids),
        )
    ).all()
    by_id = {row.id: row for row in rows}
    resolved: list[MaterialRecord] = []
    for material_id in ordered_ids:
        material = by_id.get(material_id)
        if material is None:
            raise HTTPException(422, f"附带材料不存在: {material_id}")
        resolved.append(material)
    return resolved


def _restored_attachment_item(
    material_id: str,
    name: str,
    material_sizes: dict[str, int] | None,
) -> dict[str, Any]:
    item: dict[str, Any] = {
        "name": name,
        "relPath": material_attachment_rel_path(material_id, name),
        "mediaType": material_media_type(name),
    }
    if material_sizes and material_id in material_sizes:
        item["size"] = material_sizes[material_id]
    return item


def _collect_header_material_ids(messages: list[dict[str, Any]]) -> set[str]:
    ids: set[str] = set()
    for message in messages:
        if not isinstance(message, dict):
            continue
        sender = message.get("sender_type") or message.get("role")
        if sender not in {"user", None}:
            continue
        content = message.get("content")
        if isinstance(content, str) and has_turn_prompt_marker(content):
            header, _ = split_turn_prompt(content)
            for att in parse_header_attachments(header):
                ids.add(att["id"])
        if sender == "user" and isinstance(message.get("blocks"), list):
            for block in message["blocks"]:
                if (
                    isinstance(block, dict)
                    and isinstance(block.get("text"), str)
                    and has_turn_prompt_marker(block["text"])
                ):
                    header, _ = split_turn_prompt(block["text"])
                    for att in parse_header_attachments(header):
                        ids.add(att["id"])
    return ids


def present_messages(
    messages: list[dict[str, Any]],
    *,
    material_sizes: dict[str, int] | None = None,
) -> list[dict[str, Any]]:
    shown = []
    for message in messages:
        if not isinstance(message, dict):
            shown.append(message)
            continue
        sender = message.get("sender_type") or message.get("role")
        content = message.get("content")
        restored_raw: list[dict[str, str]] = []
        if (
            (sender == "user" or sender is None)
            and isinstance(content, str)
            and has_turn_prompt_marker(content)
        ):
            header, body = split_turn_prompt(content)
            restored_raw = parse_header_attachments(header)
            message = {**message, "content": body}
        if sender == "user" and isinstance(message.get("blocks"), list):
            new_blocks = []
            for block in message["blocks"]:
                if (
                    isinstance(block, dict)
                    and isinstance(block.get("text"), str)
                    and has_turn_prompt_marker(block["text"])
                ):
                    header, body = split_turn_prompt(block["text"])
                    if not restored_raw:
                        restored_raw = parse_header_attachments(header)
                    new_blocks.append({**block, "text": body})
                else:
                    new_blocks.append(block)
            message = {**message, "blocks": new_blocks}
        if restored_raw:
            restored = [
                _restored_attachment_item(att["id"], att["name"], material_sizes)
                for att in restored_raw
            ]
            existing = message.get("attachments") if isinstance(message.get("attachments"), list) else []
            seen_paths = {item["relPath"] for item in restored}
            merged = [
                *restored,
                *[
                    item
                    for item in existing
                    if not (isinstance(item, dict) and item.get("relPath") in seen_paths)
                ],
            ]
            message = {**message, "attachments": merged}
        shown.append(json.loads(redact_credentials(json.dumps(message, ensure_ascii=False))))
    return shown


def _client(request: Request, workspace_id: str, session_id: str) -> DataAgentClient:
    return session_client(request.app, session_id)


def _require_creator(item, user: Principal) -> None:
    # A DataAgent conversation belongs to one user: only the session creator
    # sends, cancels or answers in it; other members can read it.
    if item.created_by != user.id:
        raise HTTPException(403, "只有会话创建人可以在此会话中发消息，请新建自己的会话")


def _require_configured(request: Request) -> None:
    settings = request.app.state.settings
    require_dataagent_configuration(settings.dataagent_base_url)


def _session_title(content: str, materials: list[MaterialRecord]) -> str:
    """Name a first turn without another model call or remote dependency."""
    lines = [line.strip() for line in content.splitlines() if line.strip()]
    candidates: list[str] = []
    for prefix in ("业务场景：", "业务场景:", "本次需求：", "本次需求:"):
        candidates.extend(
            line.removeprefix(prefix).strip() for line in lines if line.startswith(prefix)
        )
    candidates.extend(lines)
    title = next((value for value in candidates if value), "")
    if (not title or title == "基于已选材料开始建模") and materials:
        material_name = materials[0].name.rsplit("/", 1)[-1]
        title = material_name.rsplit(".", 1)[0] + "建模"
    title = " ".join(title.split()).strip("#*- ")
    if not title:
        return "未命名建模会话"
    return title if len(title) <= 36 else title[:35].rstrip() + "…"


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


def _run_ref(
    task_id: str | None,
    status: str,
    *,
    detail: str,
    finished_at: str | None = None,
) -> dict[str, Any]:
    run: dict[str, Any] = {
        "task_id": task_id or "",
        "status": status,
        "detail": detail,
    }
    # The SDK stamps the answer with DataAgent's finish time; without it the
    # live turn keeps the send time until the page is reloaded.
    if finished_at:
        run["finished_at"] = finished_at
    return run


def _raise_dataagent(exc: DataAgentError) -> None:
    raise exc


def _delivery_outcome_is_unknown(exc: DataAgentError) -> bool:
    """Whether deliver may have reached DataAgent before failing locally."""
    if exc.status_code == 408:
        return True
    if 400 <= exc.status_code < 500:
        return False
    return not isinstance(exc.__cause__, httpx.ConnectError)


def _app_in_flight(app: Any) -> tuple[threading.Lock, set[str]]:
    lock = getattr(app.state, "_agent_send_lock", None)
    sends = getattr(app.state, "_agent_in_flight_sends", None)
    if lock is not None and sends is not None:
        return lock, sends
    with _STATE_INIT_LOCK:
        lock = getattr(app.state, "_agent_send_lock", None)
        sends = getattr(app.state, "_agent_in_flight_sends", None)
        if lock is None:
            lock = threading.Lock()
            app.state._agent_send_lock = lock
        if sends is None:
            sends = set()
            app.state._agent_in_flight_sends = sends
        return lock, sends


def _acquire_send_slot(app: Any, session_id: str) -> None:
    lock, sends = _app_in_flight(app)
    with lock:
        if session_id in sends:
            raise ConflictError(
                "当前会话正在运行，请等待完成或取消后重试", code="SESSION_RUNNING"
            )
        sends.add(session_id)


def _release_send_slot(app: Any, session_id: str) -> None:
    lock, sends = _app_in_flight(app)
    with lock:
        sends.discard(session_id)


def _open_locked_session(
    session_factory: Any,
    workspace_id: str,
    session_id: str,
) -> tuple[Session, ModelingSessionRecord]:
    """Acquire a cross-process database lock on the session row before topic
    creation, idle check, and message delivery.

    PostgreSQL locks the single session row via `SELECT ... FOR UPDATE`.
    SQLite ignores `FOR UPDATE`, so a no-op `UPDATE` upgrades the connection to
    a cross-process write lock before reading the latest committed state.
    """
    lock_db = session_factory()
    try:
        if lock_db.get_bind().dialect.name == "sqlite":
            lock_db.execute(
                update(ModelingSessionRecord)
                .where(
                    ModelingSessionRecord.id == session_id,
                    ModelingSessionRecord.workspace_id == workspace_id,
                )
                .values(updated_at=ModelingSessionRecord.updated_at)
            )
        locked = lock_db.scalar(
            select(ModelingSessionRecord)
            .where(
                ModelingSessionRecord.id == session_id,
                ModelingSessionRecord.workspace_id == workspace_id,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if locked is None:
            raise NotFoundError("会话不存在")
        require_open_session(locked)
        return lock_db, locked
    except OperationalError as exc:
        lock_db.rollback()
        lock_db.close()
        raise ConflictError(
            "当前会话正在运行，请等待完成或取消后重试", code="SESSION_RUNNING"
        ) from exc
    except Exception:
        lock_db.rollback()
        lock_db.close()
        raise


@router.get("")
async def snapshot(
    workspace_id: str,
    session_id: str,
    request: Request,
    db: Session = Depends(get_db),
    user: Principal = Depends(current_principal),
) -> dict[str, Any]:
    require_read(db, str(workspace_id), user)
    item = get_modeling_session(db, workspace_id, session_id)
    if not item.dataagent_topic_id:
        return {"messages": [], "run": None}
    _require_configured(request)
    dataagent = _client(request, workspace_id, session_id)
    messages = await dataagent.messages(item.dataagent_topic_id)
    topic = await dataagent.topic(item.dataagent_topic_id)
    run = None
    task_id = str(topic.get("current_task_id") or "")
    if task_id:
        task = await dataagent.task(task_id)
        upstream_status = str(
            task.get("task_status") or topic.get("current_task_status") or ""
        )
        run = _run_ref(
            task_id,
            to_run_status(upstream_status),
            detail=_detail(upstream_status, task.get("error")),
            finished_at=task.get("finished_at"),
        )
    referenced_ids = _collect_header_material_ids(messages)
    material_sizes: dict[str, int] = {}
    if referenced_ids:
        rows = db.execute(
            select(MaterialRecord.id, MaterialRecord.byte_size).where(
                MaterialRecord.workspace_id == workspace_id,
                MaterialRecord.id.in_(referenced_ids),
            )
        ).all()
        material_sizes = {row[0]: row[1] for row in rows}
    return {
        "messages": present_messages(messages, material_sizes=material_sizes),
        "run": run,
    }


@router.post("/messages", status_code=202)
async def send_message(
    workspace_id: str,
    session_id: str,
    body: ConversationMessageRequest,
    request: Request,
    db: Session = Depends(get_db),
    user: Principal = Depends(current_principal),
) -> dict[str, Any]:
    require_edit(db, str(workspace_id), user)
    if not body.content.strip() and not body.attachments:
        raise HTTPException(422, "消息内容和附件不能同时为空")
    item = get_modeling_session(db, workspace_id, session_id)
    require_open_session(item)
    _require_creator(item, user)
    _require_configured(request)

    attached_materials = _resolve_attachments(db, workspace_id, body.attachments)
    attachment_refs = [
        {"id": material.id, "name": material.name}
        for material in attached_materials
    ]
    dataagent = _client(request, workspace_id, session_id)
    # Release any implicit read transaction on the request-scoped DB session
    # before opening the dedicated row-locking transaction (avoids SQLite
    # read-lock interference).
    db.rollback()

    _acquire_send_slot(request.app, item.id)
    try:
        lock_db, locked = await asyncio.to_thread(
            _open_locked_session,
            request.app.state.session_factory,
            workspace_id,
            item.id,
        )
        committed = False
        created_topic = False
        topic_id = locked.dataagent_topic_id
        current_title = locked.title
        title = (
            _session_title(body.content, attached_materials)
            if current_title in {"新的建模会话", "未命名建模会话"}
            else current_title
        )
        try:
            if topic_id:
                topic = await dataagent.topic(topic_id)
                if str(topic.get("current_task_status") or "") in ACTIVE_TASK_STATUSES:
                    raise ConflictError(
                        "当前会话正在运行，请等待完成或取消后重试", code="SESSION_RUNNING"
                    )
            else:
                topic = await dataagent.create_topic(
                    title, request.app.state.settings.dataagent_agent_id
                )
                topic_id = str(topic.get("topic_id") or "")
                if not topic_id:
                    raise DataAgentError("DataAgent 未返回 topic_id")
                created_topic = True
                locked.dataagent_topic_id = topic_id
                locked.title = title
                locked.updated_at = utc_now()
                await asyncio.to_thread(lock_db.flush)

            if not created_topic and title != current_title:
                locked.title = title
                locked.updated_at = utc_now()
                await asyncio.to_thread(lock_db.flush)

            prompt = build_turn_prompt(
                body.content,
                session_id=session_id,
                attachments=attachment_refs,
            )
            permission_mode = body.settings.permission_mode or "plan"
            try:
                submitted = await dataagent.deliver(
                    topic_id=topic_id,
                    content=prompt,
                    agent_id=request.app.state.settings.dataagent_agent_id,
                    permission_mode=permission_mode,
                )
                task_id = str(submitted.get("task_id") or "")
                if not task_id:
                    raise DataAgentError("DataAgent 未返回 task_id")
                upstream_status = str(submitted.get("task_status") or "waiting")
            except DataAgentError as exc:
                if created_topic and _delivery_outcome_is_unknown(exc):
                    await asyncio.to_thread(lock_db.commit)
                    committed = True
                else:
                    await asyncio.to_thread(lock_db.rollback)
                    if created_topic:
                        with suppress(DataAgentError):
                            await dataagent.delete_topic(topic_id)
                _raise_dataagent(exc)

            await asyncio.to_thread(lock_db.commit)
            committed = True
        finally:
            if not committed:
                await asyncio.to_thread(lock_db.rollback)
            await asyncio.to_thread(lock_db.close)
    finally:
        _release_send_slot(request.app, item.id)

    return _run_ref(
        task_id,
        to_run_status(upstream_status),
        detail=_detail(upstream_status),
    )


def _event_frames(buffer: str) -> tuple[list[str], str]:
    normalized = buffer.replace("\r\n", "\n")
    parts = normalized.split("\n\n")
    return parts[:-1], parts[-1]


def _data_payload(frame: str) -> str | None:
    lines = [line[5:].lstrip() for line in frame.splitlines() if line.startswith("data:")]
    return "\n".join(lines) if lines else None


def _done_frame(run: dict[str, Any]) -> str:
    return (
        "event: done\ndata: "
        + json.dumps(run, ensure_ascii=False, separators=(",", ":"))
        + "\n\n"
    )


@router.get("/events")
async def events(
    workspace_id: str,
    session_id: str,
    request: Request,
    after_id: int = Query(default=0, ge=0),
    task_id: str | None = Query(default=None, min_length=1),
    db: Session = Depends(get_db),
    user: Principal = Depends(current_principal),
) -> StreamingResponse:
    require_read(db, str(workspace_id), user)
    item = get_modeling_session(db, workspace_id, session_id)
    _require_configured(request)
    if not item.dataagent_topic_id:
        raise HTTPException(404, "当前会话没有 DataAgent 任务")

    dataagent = _client(request, workspace_id, session_id)
    if task_id is not None:
        task_info = await dataagent.task(task_id)
        if str(task_info.get("topic_id") or "") != item.dataagent_topic_id:
            raise HTTPException(409, "任务不属于当前会话")
        resolved_task_id = task_id
    else:
        topic = await dataagent.topic(item.dataagent_topic_id)
        resolved_task_id = str(topic.get("current_task_id") or "")
        if not resolved_task_id:
            raise HTTPException(404, "当前会话没有 DataAgent 任务")

    async def stream_events():
        cursor = after_id
        reconnect_delay = 0.25
        while True:
            buffer = ""
            decoder = codecs.getincrementaldecoder("utf-8")()
            saw_event = False
            async for chunk in dataagent.stream(resolved_task_id, cursor):
                buffer += decoder.decode(chunk)
                frames, buffer = _event_frames(buffer)
                for frame in frames:
                    payload = _data_payload(frame)
                    if payload is None:
                        continue
                    saw_event = True
                    with suppress(ValueError, TypeError):
                        event = json.loads(payload)
                        cursor = max(cursor, int(event.get("seq_id") or cursor))
                    yield f"event: agent-event\ndata: {redact_credentials(payload)}\n\n"

            buffer += decoder.decode(b"", final=True)
            payload = _data_payload(buffer)
            if payload is not None:
                saw_event = True
                with suppress(ValueError, TypeError):
                    event = json.loads(payload)
                    cursor = max(cursor, int(event.get("seq_id") or cursor))
                yield f"event: agent-event\ndata: {redact_credentials(payload)}\n\n"

            yield ": ping\n\n"
            task = await dataagent.task(resolved_task_id)
            upstream_status = str(task.get("task_status") or "")
            if upstream_status in ACTIVE_TASK_STATUSES:
                delay = 0.25 if saw_event else reconnect_delay
                await asyncio.sleep(delay)
                reconnect_delay = 0.25 if saw_event else min(delay * 2, 5.0)
                continue
            yield _done_frame(
                _run_ref(
                    resolved_task_id,
                    to_run_status(upstream_status),
                    detail=_detail(upstream_status, task.get("error")),
                    finished_at=task.get("finished_at"),
                )
            )
            return

    return StreamingResponse(
        stream_events(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.post("/cancel")
async def cancel(
    workspace_id: str,
    session_id: str,
    body: CancelRequest,
    request: Request,
    db: Session = Depends(get_db),
    user: Principal = Depends(current_principal),
) -> dict[str, Any]:
    require_edit(db, str(workspace_id), user)
    item = get_modeling_session(db, workspace_id, session_id)
    _require_creator(item, user)
    _require_configured(request)
    if not item.dataagent_topic_id:
        raise HTTPException(404, "当前会话没有 DataAgent 任务")
    dataagent = _client(request, workspace_id, session_id)
    topic = await dataagent.topic(item.dataagent_topic_id)
    current_task_id = str(topic.get("current_task_id") or "")
    if not current_task_id or body.task_id != current_task_id:
        raise HTTPException(409, "任务不属于当前会话")
    try:
        result = await dataagent.cancel(body.task_id)
    except DataAgentError as exc:
        _raise_dataagent(exc)
    upstream_status = str(result.get("task_status") or "suspended")
    return _run_ref(
        body.task_id,
        to_run_status(upstream_status),
        detail=_detail(upstream_status, result.get("error")),
        finished_at=result.get("finished_at"),
    )


@router.post("/interactions")
async def interact(
    workspace_id: str,
    session_id: str,
    body: InteractionRequest,
    request: Request,
    db: Session = Depends(get_db),
    user: Principal = Depends(current_principal),
) -> dict[str, Any]:
    require_edit(db, str(workspace_id), user)
    item = get_modeling_session(db, workspace_id, session_id)
    _require_creator(item, user)
    _require_configured(request)
    if not item.dataagent_topic_id:
        raise HTTPException(404, "当前会话没有 DataAgent 任务")
    dataagent = _client(request, workspace_id, session_id)
    topic = await dataagent.topic(item.dataagent_topic_id)
    current_task_id = str(topic.get("current_task_id") or "")
    if not current_task_id or body.task_id != current_task_id:
        raise HTTPException(409, "任务不属于当前会话")
    try:
        if body.kind == "permission":
            return await dataagent.permission_decision(
                body.task_id, body.request_id, body.payload
            )
        return await dataagent.question_answer(body.task_id, body.request_id, body.payload)
    except DataAgentError as exc:
        _raise_dataagent(exc)


@router.get("/files/{rel_path:path}")
async def download_file(
    workspace_id: str,
    session_id: str,
    rel_path: str,
    request: Request,
    db: Session = Depends(get_db),
    user: Principal = Depends(current_principal),
) -> Response:
    require_read(db, str(workspace_id), user)
    item = get_modeling_session(db, workspace_id, session_id)
    material_id = _parse_material_rel_path(rel_path)
    if material_id is not None:
        material = db.get(MaterialRecord, material_id)
        if material is None or material.workspace_id != workspace_id:
            raise HTTPException(404, "材料已删除或不存在")
        try:
            path = material_source_path(db, request.app.state.settings, material)
        except MaterialSourceMissing:
            raise HTTPException(404, "源文件缺失，请联系管理员恢复备份") from None
        return FileResponse(
            path, filename=material.name, media_type=material_media_type(material.name)
        )

    _require_configured(request)
    if not item.dataagent_topic_id:
        raise HTTPException(404, "当前会话没有 DataAgent Topic")
    try:
        content, content_type = await _client(request, workspace_id, session_id).download(
            item.dataagent_topic_id, rel_path
        )
    except DataAgentError as exc:
        _raise_dataagent(exc)
    return Response(content=content, media_type=content_type)


__all__ = [
    "USER_MESSAGE_MARK",
    "MATERIAL_PATH_PREFIX",
    "ConversationAttachmentInput",
    "ConversationMessageRequest",
    "ConversationSettings",
    "material_attachment_rel_path",
    "present_messages",
    "redact_credentials",
    "router",
]
