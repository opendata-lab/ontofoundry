from __future__ import annotations

import hashlib
import json
import logging
import shutil
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal
from uuid import UUID, uuid4

from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ontofoundry_api.db_models import (
    Base,
    OntologyVersionRecord,
    UserRecord,
    WorkspaceMemberRecord,
    WorkspaceRecord,
)
from ontofoundry_api.domain.canonical import canonical, jcs
from ontofoundry_api.domain.models import OntologyDraft, WorkspaceCreate
from ontofoundry_api.services.core_validation import validation_report
from ontofoundry_api.services.identities import sync_identities

from .errors import ConflictError, NotFoundError, PublishValidationError

DEV_USER_ID = "00000000-0000-0000-0000-000000000001"
logger = logging.getLogger("ontofoundry_api.request")


def ensure_dev_user(session: Session) -> UserRecord:
    user = session.get(UserRecord, DEV_USER_ID)
    if user is None:
        user = UserRecord(
            id=DEV_USER_ID,
            username="dev",
            display_name="admin",
            email=None,
            last_login_at=datetime.now(UTC),
        )
        session.add(user)
        session.commit()
    return user


def upsert_oauth_user(
    session: Session,
    *,
    username: str,
    update_profile: bool = True,
    display_name: str,
    email: str | None,
) -> UserRecord:
    user = session.scalar(select(UserRecord).where(func.lower(UserRecord.username) == username.lower()))
    if user is None:
        user = UserRecord(
            id=str(uuid4()),
            username=username,
            display_name=display_name,
            email=email,
        )
        session.add(user)
    elif update_profile:
        user.display_name = display_name
        user.email = email
    user.last_login_at = datetime.now(UTC)
    try:
        session.commit()
    except IntegrityError:
        # A simultaneous local/SSO login or pre-creation may win the insert.
        session.rollback()
        user = session.scalar(select(UserRecord).where(func.lower(UserRecord.username) == username.lower()))
        if user is None:
            raise
        if update_profile:
            user.display_name = display_name
            user.email = email
        user.last_login_at = datetime.now(UTC)
        session.commit()
    return user


def create_workspace(
    session: Session,
    *,
    payload: WorkspaceCreate,
    user_id: str,
    workspace_id: UUID | None = None,
) -> WorkspaceRecord:
    normalized_name = payload.name.casefold()
    existing_names = session.scalars(select(WorkspaceRecord.name)).all()
    if any(item.casefold() == normalized_name for item in existing_names):
        raise ConflictError("工作空间名称已存在，请使用其他名称")
    if session.scalar(select(WorkspaceRecord).where(WorkspaceRecord.slug == payload.slug)):
        raise ConflictError("工作空间标识已存在，请使用其他标识")

    workspace = WorkspaceRecord(
        id=str(workspace_id or uuid4()),
        slug=payload.slug,
        name=payload.name,
        description=payload.description,
        created_by=user_id,
    )
    session.add(workspace)
    session.flush()
    session.add(
        WorkspaceMemberRecord(
            workspace_id=workspace.id,
            user_id=user_id,
            role="admin",
        )
    )
    try:
        session.commit()
    except IntegrityError as exc:
        session.rollback()
        raise ConflictError("工作空间名称或标识已存在") from exc
    return workspace


def get_workspace(session: Session, workspace_id: str) -> WorkspaceRecord:
    workspace = session.get(WorkspaceRecord, workspace_id)
    if workspace is None or workspace.disabled_at is not None:
        raise NotFoundError("没有找到该工作空间", code="WORKSPACE_NOT_FOUND")
    return workspace


def _get_workspace_any_status(session: Session, workspace_id: str) -> WorkspaceRecord:
    workspace = session.get(WorkspaceRecord, workspace_id)
    if workspace is None:
        raise NotFoundError("没有找到该工作空间", code="WORKSPACE_NOT_FOUND")
    return workspace


def membership_role(session: Session, workspace_id: str, user_id: str) -> str | None:
    return session.scalar(
        select(WorkspaceMemberRecord.role).where(
            WorkspaceMemberRecord.workspace_id == workspace_id,
            WorkspaceMemberRecord.user_id == user_id,
        )
    )


def workspace_summary(session: Session, workspace: WorkspaceRecord, user_id: str) -> dict:
    version = (
        session.get(OntologyVersionRecord, workspace.current_version_id)
        if workspace.current_version_id
        else None
    )
    from ontofoundry_api.services.access import platform_admin
    from ontofoundry_api.services.ontology_query import read_context

    role = membership_role(session, workspace.id, user_id)
    if role is None and platform_admin(session, user_id):
        role = "admin"
    draft = read_context(version).snapshot if version else {}
    disabled_at = workspace.disabled_at
    if disabled_at is not None and disabled_at.tzinfo is None:
        disabled_at = disabled_at.replace(tzinfo=UTC)
    return {
        "id": workspace.id,
        "slug": workspace.slug,
        "name": workspace.name,
        "description": workspace.description,
        "role": role,
        "visibility": "member" if role else "public",
        "is_public": workspace.is_public,
        "current_version": version.version_number if version else None,
        "version_id": version.id if version else None,
        "version_sha256": version.sha256 if version else None,
        "object_type_count": len(draft.get("object_types", [])),
        "link_type_count": len(draft.get("link_types", [])),
        "updated_at": workspace.updated_at,
        "disabled_at": disabled_at,
    }


def list_workspaces(
    session: Session,
    user_id: str,
    *,
    status: Literal["active", "disabled"] = "active",
) -> list[dict]:
    if status == "disabled":
        workspaces = session.scalars(
            select(WorkspaceRecord)
            .where(WorkspaceRecord.disabled_at.is_not(None))
            .order_by(WorkspaceRecord.disabled_at.desc(), WorkspaceRecord.updated_at.desc())
        ).all()
        return [workspace_summary(session, item, user_id) for item in workspaces]
    workspaces = session.scalars(
        select(WorkspaceRecord)
        .where(WorkspaceRecord.disabled_at.is_(None))
        .order_by(WorkspaceRecord.updated_at.desc())
    ).all()
    from ontofoundry_api.services.access import can_read_workspace

    return [
        workspace_summary(session, item, user_id)
        for item in workspaces
        if can_read_workspace(session, item.id, user_id)
    ]


def disable_workspace(session: Session, workspace_id: str, user_id: str) -> dict:
    workspace = _get_workspace_any_status(session, workspace_id)
    if workspace.disabled_at is None:
        workspace.disabled_at = datetime.now(UTC)
        session.commit()
    logger.info("workspace disabled workspace_id=%s actor_id=%s", workspace.id, user_id)
    return workspace_summary(session, workspace, user_id)


def restore_workspace(session: Session, workspace_id: str, user_id: str) -> dict:
    workspace = _get_workspace_any_status(session, workspace_id)
    if workspace.disabled_at is not None:
        workspace.disabled_at = None
        session.commit()
    logger.info("workspace restored workspace_id=%s actor_id=%s", workspace.id, user_id)
    return workspace_summary(session, workspace, user_id)


def purge_workspace_rows(session: Session, workspace_id: str) -> dict[str, int]:
    """Delete all rows owned by one workspace in reverse FK order within the current transaction."""
    tables = Base.metadata.sorted_tables
    owned = {table.name for table in tables if "workspace_id" in table.c}
    counts: dict[str, int] = {}
    for table in reversed(tables):
        if table.name == "workspaces":
            continue
        if "workspace_id" in table.c:
            result = session.execute(delete(table).where(table.c.workspace_id == workspace_id))
        else:
            # Rows reachable only through a workspace-owned parent.
            links = [
                (fk.parent, fk.column.table)
                for fk in table.foreign_keys
                if fk.column.table.name in owned
            ]
            if not links:
                continue
            column, parent = links[0]
            result = session.execute(
                delete(table).where(
                    column.in_(select(parent.c.id).where(parent.c.workspace_id == workspace_id))
                )
            )
        if result.rowcount:
            counts[table.name] = result.rowcount
    deleted = session.execute(
        delete(WorkspaceRecord.__table__).where(WorkspaceRecord.id == workspace_id)
    )
    if deleted.rowcount:
        counts["workspaces"] = deleted.rowcount
    return counts


def delete_workspace(
    session: Session,
    workspace_id: str,
    *,
    data_dir: Path | None = None,
    actor_id: str | None = None,
    require_disabled: bool = True,
) -> dict[str, int]:
    workspace = _get_workspace_any_status(session, workspace_id)
    if require_disabled and workspace.disabled_at is None:
        raise ConflictError("请先停用该工作空间，再彻底删除", code="WORKSPACE_NOT_DISABLED")
    target_id = workspace.id
    counts = purge_workspace_rows(session, target_id)
    session.commit()
    session.expire_all()
    # Remove disk files only after the database transaction commits (WD-05).
    if data_dir is not None:
        root = Path(data_dir).resolve()
        target_dir = (root / target_id).resolve()
        if target_dir.parent == root and target_dir.exists():
            shutil.rmtree(target_dir)
    logger.info("workspace deleted workspace_id=%s actor_id=%s", target_id, actor_id or "")
    return counts


def list_accessible_workspaces(
    session: Session, user_id: str, *, workspace_id: str | None = None
) -> list[dict]:
    return [item for item in list_workspaces(session, user_id) if workspace_id is None or item["id"] == workspace_id]


def publish_draft(
    session: Session,
    *,
    workspace_id: str,
    draft: OntologyDraft,
    user_id: str,
    message: str,
    commit: bool = True,
    session_id: str | None = None,
) -> OntologyVersionRecord:
    from ontofoundry_api.services import instance_store

    workspace = instance_store.lock_workspace(session, workspace_id)
    if session_id:
        from ontofoundry_api.db_models import ModelingSessionRecord

        editing = session.get(ModelingSessionRecord, session_id)
        if editing is None or editing.workspace_id != workspace_id:
            raise NotFoundError("会话不存在")
        instance_store.require_open_session(editing)
    previous_version_id = workspace.current_version_id
    if str(draft.workspace_id) != workspace.id:
        raise PublishValidationError(
            "草稿所属工作空间与发布目标不一致",
            {
                "publishable": False,
                "errors": [
                    {
                        "severity": "error",
                        "code": "WORKSPACE_MISMATCH",
                        "path": "$.workspace_id",
                        "message": "draft.workspace_id must match the route workspace",
                    }
                ],
                "warnings": [],
            },
        )
    from ontofoundry_api.services.access import require_edit

    require_edit(session, workspace_id, user_id)

    report = validation_report(draft.model_dump(mode="json"))
    if not report["publishable"]:
        raise PublishValidationError("核心校验未通过，版本未发布", report)

    instance_store.check_publish(
        session, workspace_id, draft.model_dump(mode="json"), session_id
    )
    next_version = (
        session.scalar(
            select(func.max(OntologyVersionRecord.version_number)).where(
                OntologyVersionRecord.workspace_id == workspace_id
            )
        )
        or 0
    ) + 1
    snapshot = draft.model_dump(mode="json")
    sha256 = hashlib.sha256(
        jcs({"snapshot": json.loads(canonical(snapshot)), "validation": report}).encode()
    ).hexdigest()
    version = OntologyVersionRecord(
        id=str(uuid4()),
        workspace_id=workspace_id,
        version_number=next_version,
        message=message,
        snapshot_json=snapshot,
        validation_json=report,
        sha256=sha256,
        published_by=user_id,
    )
    session.add(version)
    session.flush()
    sync_identities(session, workspace_id, snapshot, user_id=user_id, now=datetime.now(UTC))
    changed = session.execute(
        update(WorkspaceRecord)
        .where(
            WorkspaceRecord.id == workspace.id,
            WorkspaceRecord.current_version_id == previous_version_id,
        )
        .values(current_version_id=version.id, updated_at=datetime.now(UTC))
    )
    if changed.rowcount != 1:
        session.rollback()
        raise ConflictError("发布版本已变化，请重新比较后发布")
    if session_id:
        instance_store.activate(session, workspace_id, session_id, user_id, draft)
    if commit:
        session.commit()
    return version
