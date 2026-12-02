from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    PrimaryKeyConstraint,
    String,
    Text,
    UniqueConstraint,
    false,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .database import Base


def utc_now() -> datetime:
    return datetime.now(UTC)


class UserRecord(Base):
    __tablename__ = "users"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    username: Mapped[str] = mapped_column(String(255))
    __table_args__ = (Index("ix_users_username_lower", func.lower(username), unique=True),)
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    display_name: Mapped[str] = mapped_column(String(120))
    email: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, nullable=False
    )


class WorkspaceRecord(Base):
    __tablename__ = "workspaces"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    slug: Mapped[str] = mapped_column(String(80), unique=True, index=True)
    name: Mapped[str] = mapped_column(String(120), unique=True)
    description: Mapped[str] = mapped_column(Text, default="")
    is_public: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false(), nullable=False)
    created_by: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    instance_change_sequence: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    current_version_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, onupdate=utc_now, nullable=False
    )

    versions: Mapped[list[OntologyVersionRecord]] = relationship(
        back_populates="workspace",
        cascade="all, delete-orphan",
        order_by="OntologyVersionRecord.version_number",
    )


class WorkspaceMemberRecord(Base):
    __tablename__ = "workspace_members"
    __table_args__ = (UniqueConstraint("workspace_id", "user_id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    workspace_id: Mapped[str] = mapped_column(ForeignKey("workspaces.id"), index=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    role: Mapped[str] = mapped_column(String(20), default="member")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, nullable=False
    )


class OntologyVersionRecord(Base):
    __tablename__ = "ontology_versions"
    __table_args__ = (UniqueConstraint("workspace_id", "version_number"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    workspace_id: Mapped[str] = mapped_column(
        ForeignKey("workspaces.id"), index=True, nullable=False
    )
    version_number: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(String(20), default="published", nullable=False)
    message: Mapped[str] = mapped_column(String(240), default="", nullable=False)
    snapshot_json: Mapped[dict] = mapped_column(JSON, nullable=False)
    validation_json: Mapped[dict] = mapped_column(JSON, nullable=False)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    published_by: Mapped[str] = mapped_column(ForeignKey("users.id"), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, nullable=False
    )

    workspace: Mapped[WorkspaceRecord] = relationship(back_populates="versions")


class ModelingSessionRecord(Base):
    __tablename__ = "modeling_sessions"
    # Target of composite foreign keys, so proposal rows can only ever point at
    # a session of their own workspace.
    __table_args__ = (
        UniqueConstraint("workspace_id", "id", name="uq_modeling_sessions_ws_id"),
        UniqueConstraint("workspace_id", "personal_owner_id", name="uq_personal_session"),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    workspace_id: Mapped[str] = mapped_column(ForeignKey("workspaces.id"), index=True)
    created_by: Mapped[str] = mapped_column(ForeignKey("users.id"))
    # AI-03/AI-08 workflow bookkeeping, outside the semantic model.
    personal_owner_id: Mapped[str | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    human_batch_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    # Session revision right after its last publish; batches from before it are closed.
    published_revision: Mapped[int | None] = mapped_column(Integer, nullable=True)
    abandoned_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    abandoned_by: Mapped[str | None] = mapped_column(String(36), nullable=True)
    title: Mapped[str] = mapped_column(String(240), default="新的建模会话")
    base_version_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    revision: Mapped[int] = mapped_column(Integer, default=0)
    draft_json: Mapped[dict] = mapped_column(JSON)
    # normalized_snapshot_sha256 of the base version, pinned at creation, and
    # the domain hash of draft_json, kept in step with every draft write.
    base_version_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    draft_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    # What the current run was pinned to when it was claimed (design §6.2).
    run_manifest_json: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    candidates_json: Mapped[list] = mapped_column(JSON, default=list)
    material_ids: Mapped[list] = mapped_column(JSON, default=list)
    # Resolve all registered tables at run start, or retain an explicit selection.
    table_scope: Mapped[str] = mapped_column(String(16), nullable=False, server_default="all")
    linked_tables: Mapped[list] = mapped_column(JSON, nullable=False, server_default="[]")
    # model: builds and refines the ontology; chat: asks about it. Fixed once
    # the conversation starts.
    mode: Mapped[str] = mapped_column(String(8), nullable=False, server_default="model")
    task_status: Mapped[str] = mapped_column(String(24), default="idle")
    task_detail: Mapped[str] = mapped_column(Text, default="")
    dataagent_topic_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    dataagent_task_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    dataagent_task_mode: Mapped[str] = mapped_column(
        String(8), nullable=False, server_default=""
    )
    dataagent_run_token: Mapped[str | None] = mapped_column(String(32), nullable=True)
    uploaded_material_ids: Mapped[list] = mapped_column(
        JSON, nullable=False, server_default="[]"
    )
    last_result_task_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    result_state: Mapped[str] = mapped_column(String(20), nullable=False, server_default="")
    result_warnings: Mapped[list] = mapped_column(JSON, nullable=False, server_default="[]")
    result_claimed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class MaterialRecord(Base):
    __tablename__ = "materials"
    __table_args__ = (UniqueConstraint("workspace_id", "sha256"),)
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    workspace_id: Mapped[str] = mapped_column(ForeignKey("workspaces.id"), index=True)
    name: Mapped[str] = mapped_column(String(240))
    sha256: Mapped[str] = mapped_column(String(64))
    origin: Mapped[str] = mapped_column(
        String(20), nullable=False, default="upload", server_default="upload"
    )
    byte_size: Mapped[int] = mapped_column(Integer)
    chunk_count: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    # Referenced material is archived, never deleted: evidence must stay
    # recoverable for every proposal, draft and published version.
    archived_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    archived_by: Mapped[str | None] = mapped_column(ForeignKey("users.id"), nullable=True)


class MaterialChunkRecord(Base):
    __tablename__ = "material_chunks"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    material_id: Mapped[str] = mapped_column(ForeignKey("materials.id"), index=True)
    ordinal: Mapped[int] = mapped_column(Integer)
    line_start: Mapped[int] = mapped_column(Integer)
    line_end: Mapped[int] = mapped_column(Integer)
    text: Mapped[str] = mapped_column(Text)


class ConnectionRecord(Base):
    __tablename__ = "data_connections"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    workspace_id: Mapped[str] = mapped_column(ForeignKey("workspaces.id"), index=True)
    name: Mapped[str] = mapped_column(String(120))
    kind: Mapped[str] = mapped_column(String(16))
    config_json: Mapped[dict] = mapped_column(JSON)
    # Stored as entered (intranet tool, no key management). The column keeps its
    # historical name to avoid a migration.
    secret_encrypted: Mapped[str] = mapped_column(Text)


class MetadataSnapshotRecord(Base):
    __tablename__ = "metadata_snapshots"
    connection_id: Mapped[str] = mapped_column(
        ForeignKey("data_connections.id"), primary_key=True
    )
    schema_name: Mapped[str] = mapped_column(String(240), primary_key=True, default="")
    snapshot_json: Mapped[dict] = mapped_column(JSON, default=dict)
    changes_json: Mapped[list] = mapped_column(JSON, default=list)
    observed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    error: Mapped[str | None] = mapped_column(Text, nullable=True)


class OntologyElementIdentityRecord(Base):
    """Which kind an element id was minted as. Never reused across kinds.

    Content lives in drafts and version snapshots; this only pins identity.
    `retired_at` marks ids absent from the current head; they stay registered.
    """

    __tablename__ = "ontology_element_identities"
    __table_args__ = (
        PrimaryKeyConstraint("workspace_id", "element_id"),
        UniqueConstraint(
            "workspace_id", "element_id", "kind", name="uq_element_identity_kind"
        ),
    )
    workspace_id: Mapped[str] = mapped_column(ForeignKey("workspaces.id"))
    element_id: Mapped[str] = mapped_column(String(36))
    kind: Mapped[str] = mapped_column(String(24), nullable=False)
    created_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, default=utc_now
    )
    created_by: Mapped[str | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    retired_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


class ProposalBatchRecord(Base):
    __tablename__ = "proposal_batches"
    __table_args__ = (
        UniqueConstraint("workspace_id", "session_id", "run_token", name="uq_batch_run"),
        UniqueConstraint(
            "workspace_id", "session_id", "result_sha256", name="uq_batch_result"
        ),
        UniqueConstraint("workspace_id", "session_id", "id", name="uq_batch_scope"),
        ForeignKeyConstraint(
            ["workspace_id", "session_id"],
            ["modeling_sessions.workspace_id", "modeling_sessions.id"],
            name="fk_batch_session",
        ),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    workspace_id: Mapped[str] = mapped_column(ForeignKey("workspaces.id"), index=True)
    session_id: Mapped[str] = mapped_column(String(36), index=True)
    dataagent_task_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    run_token: Mapped[str] = mapped_column(String(128))
    schema_version: Mapped[str] = mapped_column(String(64))
    base_version_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    base_version_sha256: Mapped[str] = mapped_column(String(64))
    source_session_revision: Mapped[int] = mapped_column(Integer)
    source_draft_sha256: Mapped[str] = mapped_column(String(64))
    material_manifest_json: Mapped[list | None] = mapped_column(
        JSON, nullable=True, default=list
    )
    producer_json: Mapped[dict | None] = mapped_column(JSON, nullable=True, default=dict)
    result_sha256: Mapped[str] = mapped_column(String(64))
    # Available batches contain only validated proposals.
    status: Mapped[str] = mapped_column(String(16))
    error_json: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, default=utc_now
    )


class ProposalItemRecord(Base):
    __tablename__ = "proposal_items"
    __table_args__ = (
        UniqueConstraint("batch_id", "ordinal", name="uq_item_ordinal"),
        UniqueConstraint("batch_id", "fingerprint", name="uq_item_fingerprint"),
        UniqueConstraint(
            "workspace_id", "session_id", "batch_id", "id", name="uq_item_scope"
        ),
        ForeignKeyConstraint(
            ["workspace_id", "session_id", "batch_id"],
            [
                "proposal_batches.workspace_id",
                "proposal_batches.session_id",
                "proposal_batches.id",
            ],
            name="fk_item_batch",
        ),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    batch_id: Mapped[str] = mapped_column(String(36), index=True)
    workspace_id: Mapped[str] = mapped_column(String(36), index=True)
    session_id: Mapped[str] = mapped_column(String(36), index=True)
    ordinal: Mapped[int] = mapped_column(Integer)
    client_ref: Mapped[str | None] = mapped_column(String(80), nullable=True)
    atomic_group_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    fingerprint: Mapped[str] = mapped_column(String(64))
    operation: Mapped[str] = mapped_column(String(8))
    target_kind: Mapped[str] = mapped_column(String(24))
    target_id: Mapped[str] = mapped_column(String(36), index=True)
    expected_instance_revision: Mapped[int | None] = mapped_column(Integer, nullable=True)
    accepted_instance_revision: Mapped[int | None] = mapped_column(Integer, nullable=True)
    expected_target_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    before_json: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    after_json: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    field_changes_json: Mapped[list | None] = mapped_column(
        JSON, nullable=True, default=list
    )
    evidence_json: Mapped[list | None] = mapped_column(JSON, nullable=True, default=list)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True, default="")
    # Stored decision state: pending | accepted | rejected.
    status_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(String(16), default="pending")
    decided_by: Mapped[str | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    decided_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    accepted_revision: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, default=utc_now
    )


class ProposalItemDependencyRecord(Base):
    __tablename__ = "proposal_item_dependencies"
    __table_args__ = (
        PrimaryKeyConstraint("item_id", "depends_on_item_id"),
        ForeignKeyConstraint(
            ["workspace_id", "session_id", "batch_id", "item_id"],
            [
                "proposal_items.workspace_id",
                "proposal_items.session_id",
                "proposal_items.batch_id",
                "proposal_items.id",
            ],
            name="fk_dependency_item",
        ),
        # Both ends in the same batch, enforced by the database.
        ForeignKeyConstraint(
            ["workspace_id", "session_id", "batch_id", "depends_on_item_id"],
            [
                "proposal_items.workspace_id",
                "proposal_items.session_id",
                "proposal_items.batch_id",
                "proposal_items.id",
            ],
            name="fk_dependency_target",
        ),
        CheckConstraint("item_id <> depends_on_item_id", name="ck_dependency_not_self"),
    )
    workspace_id: Mapped[str] = mapped_column(String(36))
    session_id: Mapped[str] = mapped_column(String(36))
    batch_id: Mapped[str] = mapped_column(String(36))
    item_id: Mapped[str] = mapped_column(String(36))
    depends_on_item_id: Mapped[str] = mapped_column(String(36))


class ProposalDecisionRequestRecord(Base):
    """One successful decision request; replays return `response_json`."""

    __tablename__ = "proposal_decision_requests"
    __table_args__ = (
        UniqueConstraint(
            "workspace_id", "session_id", "idempotency_key", name="uq_decision_idempotency"
        ),
        UniqueConstraint("workspace_id", "session_id", "id", name="uq_decision_scope"),
        ForeignKeyConstraint(
            ["workspace_id", "session_id"],
            ["modeling_sessions.workspace_id", "modeling_sessions.id"],
            name="fk_decision_session",
        ),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    workspace_id: Mapped[str] = mapped_column(String(36), index=True)
    session_id: Mapped[str] = mapped_column(String(36), index=True)
    idempotency_key: Mapped[str] = mapped_column(String(64))
    request_sha256: Mapped[str] = mapped_column(String(64))
    expected_session_revision: Mapped[int] = mapped_column(Integer)
    result_session_revision: Mapped[int] = mapped_column(Integer)
    response_json: Mapped[dict] = mapped_column(JSON)
    actor_id: Mapped[str] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, default=utc_now
    )


class ProposalDecisionItemRecord(Base):
    __tablename__ = "proposal_decision_items"
    __table_args__ = (
        PrimaryKeyConstraint("request_id", "item_id"),
        ForeignKeyConstraint(
            ["workspace_id", "session_id", "request_id"],
            [
                "proposal_decision_requests.workspace_id",
                "proposal_decision_requests.session_id",
                "proposal_decision_requests.id",
            ],
            name="fk_decision_item_request",
        ),
        ForeignKeyConstraint(
            ["workspace_id", "session_id", "batch_id", "item_id"],
            [
                "proposal_items.workspace_id",
                "proposal_items.session_id",
                "proposal_items.batch_id",
                "proposal_items.id",
            ],
            name="fk_decision_item_target",
        ),
    )
    workspace_id: Mapped[str] = mapped_column(String(36))
    session_id: Mapped[str] = mapped_column(String(36))
    request_id: Mapped[str] = mapped_column(String(36))
    batch_id: Mapped[str] = mapped_column(String(36))
    item_id: Mapped[str] = mapped_column(String(36))
    decision: Mapped[str] = mapped_column(String(8))


class ImportRecord(Base):
    """Immutable import preview; confirmation and completion history are separate."""

    __tablename__ = "ontology_imports"
    __table_args__ = (
        ForeignKeyConstraint(
            ["workspace_id", "session_id"],
            ["modeling_sessions.workspace_id", "modeling_sessions.id"],
        ),
        UniqueConstraint("session_id", name="uq_import_session"),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    workspace_id: Mapped[str] = mapped_column(ForeignKey("workspaces.id"), index=True)
    created_by: Mapped[str] = mapped_column(ForeignKey("users.id"))
    adapter: Mapped[str] = mapped_column(String(64))
    filename: Mapped[str] = mapped_column(String(240))
    raw_sha256: Mapped[str] = mapped_column(String(64))
    raw_artifact: Mapped[str] = mapped_column(Text)
    material_id: Mapped[str | None] = mapped_column(
        ForeignKey("materials.id"), nullable=True
    )
    formatted_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    report_json: Mapped[dict] = mapped_column(JSON)
    converted_json: Mapped[dict] = mapped_column(JSON)
    preview_json: Mapped[dict] = mapped_column(JSON)
    content_sha256: Mapped[str] = mapped_column(String(64))
    base_version_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    base_version_sha256: Mapped[str] = mapped_column(String(64))
    session_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    batch_id: Mapped[str | None] = mapped_column(
        ForeignKey("proposal_batches.id"), nullable=True
    )
    confirmation_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    completions_json: Mapped[list] = mapped_column(JSON, default=list)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class SessionMaterialImportRecord(Base):
    """A modeling session's pre-run conversion of one material digest."""

    __tablename__ = "session_material_imports"
    __table_args__ = (
        UniqueConstraint("session_id", "material_sha256", name="uq_session_material_import"),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    session_id: Mapped[str] = mapped_column(ForeignKey("modeling_sessions.id", ondelete="CASCADE"))
    material_sha256: Mapped[str] = mapped_column(String(64))
    report_json: Mapped[dict] = mapped_column(JSON)
    batch_id: Mapped[str | None] = mapped_column(
        ForeignKey("proposal_batches.id", ondelete="SET NULL")
    )


class MetadataSyncJobRecord(Base):
    __tablename__ = "metadata_sync_jobs"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    workspace_id: Mapped[str] = mapped_column(ForeignKey("workspaces.id"), index=True)
    connection_id: Mapped[str] = mapped_column(ForeignKey("data_connections.id"), index=True)
    schema_name: Mapped[str] = mapped_column(String(240), default="")
    scope: Mapped[str] = mapped_column(String(16))
    selected_json: Mapped[list] = mapped_column(JSON, default=list)
    inventory_json: Mapped[list | None] = mapped_column(JSON, nullable=True)
    state: Mapped[str] = mapped_column(String(24), default="queued", index=True)
    created_by: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    duration_ms: Mapped[int] = mapped_column(Integer, default=0)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)


class MetadataSyncBatchRecord(Base):
    __tablename__ = "metadata_sync_batches"
    __table_args__ = (UniqueConstraint("job_id", "ordinal", name="uq_metadata_sync_batch_ordinal"),)
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    job_id: Mapped[str] = mapped_column(ForeignKey("metadata_sync_jobs.id"), index=True)
    ordinal: Mapped[int] = mapped_column(Integer)
    table_names_json: Mapped[list] = mapped_column(JSON)
    state: Mapped[str] = mapped_column(String(24), default="queued")
    attempt: Mapped[int] = mapped_column(Integer, default=0)
    results_json: Mapped[list] = mapped_column(JSON, default=list)
    history_json: Mapped[list] = mapped_column(JSON, default=list)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    duration_ms: Mapped[int] = mapped_column(Integer, default=0)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)


class InstanceLifecycle:
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    workspace_id: Mapped[str] = mapped_column(ForeignKey("workspaces.id"), index=True)
    state: Mapped[str] = mapped_column(String(8), nullable=False)
    session_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    revision: Mapped[int] = mapped_column(Integer, nullable=False)
    created_by: Mapped[str] = mapped_column(String(36))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_by: Mapped[str] = mapped_column(String(36))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class DocumentInstanceRecord(InstanceLifecycle, Base):
    __tablename__ = "document_instances"
    __table_args__ = (
        UniqueConstraint("workspace_id", "id", name="uq_document_instance_scope"),
        ForeignKeyConstraint(["workspace_id", "session_id"],
            ["modeling_sessions.workspace_id", "modeling_sessions.id"]),
        CheckConstraint("state IN ('staged', 'active', 'deleted')", name="ck_document_instance_state"),
        CheckConstraint("state <> 'staged' OR session_id IS NOT NULL", name="ck_document_instance_session"),
        CheckConstraint("revision > 0", name="ck_document_instance_revision"),
    )
    type_id: Mapped[str] = mapped_column(String(36), index=True)
    values: Mapped[dict] = mapped_column(JSON)


class InstanceLinkRecord(InstanceLifecycle, Base):
    __tablename__ = "instance_links"
    __table_args__ = (
        UniqueConstraint("workspace_id", "id", name="uq_instance_link_scope"),
        ForeignKeyConstraint(["workspace_id", "session_id"],
            ["modeling_sessions.workspace_id", "modeling_sessions.id"]),
        ForeignKeyConstraint(["workspace_id", "source_instance_id"],
            ["document_instances.workspace_id", "document_instances.id"]),
        ForeignKeyConstraint(["workspace_id", "target_instance_id"],
            ["document_instances.workspace_id", "document_instances.id"]),
        CheckConstraint("state IN ('staged', 'active', 'deleted')", name="ck_instance_link_state"),
        CheckConstraint("state <> 'staged' OR session_id IS NOT NULL", name="ck_instance_link_session"),
        CheckConstraint("revision > 0", name="ck_instance_link_revision"),
    )
    link_type_id: Mapped[str] = mapped_column(String(36), index=True)
    source_instance_id: Mapped[str] = mapped_column(String(36), index=True)
    target_instance_id: Mapped[str] = mapped_column(String(36), index=True)


class InstanceEvidenceRecord(Base):
    __tablename__ = "instance_evidence"
    __table_args__ = (
        CheckConstraint("owner_kind IN ('instance', 'link')", name="ck_instance_evidence_owner"),
        CheckConstraint("kind IN ('material', 'manual')", name="ck_instance_evidence_kind"),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    workspace_id: Mapped[str] = mapped_column(ForeignKey("workspaces.id"), index=True)
    owner_kind: Mapped[str] = mapped_column(String(8), index=True)
    owner_id: Mapped[str] = mapped_column(String(36), index=True)
    kind: Mapped[str] = mapped_column(String(8))
    material_id: Mapped[str | None] = mapped_column(ForeignKey("materials.id"), nullable=True, index=True)
    material_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    line_start: Mapped[int | None] = mapped_column(Integer, nullable=True)
    line_end: Mapped[int | None] = mapped_column(Integer, nullable=True)
    heading: Mapped[str | None] = mapped_column(String(240), nullable=True)
    quote: Mapped[str | None] = mapped_column(Text, nullable=True)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_by: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class InstanceDraftRecord(Base):
    """A session's pending change to a published instance (AI-11).

    The published row keeps what everyone reads; the session's accepted change
    waits here (content, or null for a delete) and is applied when the session
    publishes. One pending change per instance at a time."""

    __tablename__ = "instance_drafts"
    __table_args__ = (
        UniqueConstraint("workspace_id", "kind", "target_id", name="uq_instance_draft_target"),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    workspace_id: Mapped[str] = mapped_column(ForeignKey("workspaces.id"), index=True)
    session_id: Mapped[str] = mapped_column(String(36), index=True)
    kind: Mapped[str] = mapped_column(String(24))
    target_id: Mapped[str] = mapped_column(String(36))
    revision: Mapped[int] = mapped_column(Integer)
    content_json: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class InstanceHistoryRecord(Base):
    __tablename__ = "instance_history"
    __table_args__ = (
        PrimaryKeyConstraint("owner_kind", "owner_id", "revision"),
        CheckConstraint("owner_kind IN ('instance', 'link')", name="ck_instance_history_owner"),
    )
    workspace_id: Mapped[str] = mapped_column(ForeignKey("workspaces.id"), index=True)
    owner_kind: Mapped[str] = mapped_column(String(8))
    owner_id: Mapped[str] = mapped_column(String(36))
    revision: Mapped[int] = mapped_column(Integer)
    operation: Mapped[str] = mapped_column(String(24))
    before: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    after: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    proposal_item_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    actor: Mapped[str] = mapped_column(String(36))
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class PersonalAccessTokenRecord(Base):
    __tablename__ = "personal_access_tokens"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    user_id: Mapped[str] = mapped_column(String(36), ForeignKey("users.id"), index=True)
    name: Mapped[str] = mapped_column(String(100))
    permissions: Mapped[list] = mapped_column(JSON)
    token_sha256: Mapped[str] = mapped_column(String(64), unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class OntologyGatewayCallRecord(Base):
    __tablename__ = "ontology_gateway_calls"
    __table_args__ = (
        Index("ix_gateway_calls_user_created", "user_id", "created_at"),
        Index("ix_gateway_calls_created", "created_at"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    user_id: Mapped[str] = mapped_column(String(36), ForeignKey("users.id"))
    token_id: Mapped[str] = mapped_column(String(36), ForeignKey("personal_access_tokens.id"))
    request_id: Mapped[str] = mapped_column(String(100))
    tool: Mapped[str] = mapped_column(String(64))
    arguments: Mapped[dict] = mapped_column(JSON)
    response: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    extra: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    outcome: Mapped[str] = mapped_column(String(16))
    error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class OntologyGatewayCallWorkspaceRecord(Base):
    __tablename__ = "ontology_gateway_call_workspaces"
    __table_args__ = (Index("ix_gateway_call_workspaces_space_created", "workspace_id", "created_at"),)

    call_id: Mapped[str] = mapped_column(String(36), ForeignKey("ontology_gateway_calls.id"), primary_key=True)
    workspace_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    version_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    version_number: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class OntologyFeedbackRecord(Base):
    __tablename__ = "ontology_feedback"
    __table_args__ = (Index("ix_ontology_feedback_space_created", "workspace_id", "created_at"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    workspace_id: Mapped[str] = mapped_column(String(36), ForeignKey("workspaces.id"))
    user_id: Mapped[str] = mapped_column(String(36), ForeignKey("users.id"))
    token_id: Mapped[str] = mapped_column(String(36), ForeignKey("personal_access_tokens.id"))
    kind: Mapped[str] = mapped_column(String(16))
    user_text: Mapped[str] = mapped_column(Text)
    agent_text: Mapped[str] = mapped_column(Text)
    element_ids: Mapped[list] = mapped_column(JSON)
    version_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    extra: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class ElementSaveRequestRecord(Base):
    __tablename__ = "element_save_requests"
    __table_args__ = (
        UniqueConstraint("workspace_id", "session_id", "idempotency_key", name="uq_element_save_key"),
        ForeignKeyConstraint(
            ["workspace_id", "session_id"],
            ["modeling_sessions.workspace_id", "modeling_sessions.id"],
            name="fk_element_save_session",
        ),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    workspace_id: Mapped[str] = mapped_column(String(36))
    session_id: Mapped[str] = mapped_column(String(36))
    idempotency_key: Mapped[str] = mapped_column(String(64))
    request_sha256: Mapped[str] = mapped_column(String(64))
    response_json: Mapped[dict] = mapped_column(JSON)
    actor_id: Mapped[str] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class ChangeEventRecord(Base):
    """Append-only change log across proposal, draft and version layers (AI-07, AI-12)."""

    __tablename__ = "change_events"
    __table_args__ = (
        ForeignKeyConstraint(
            ["workspace_id", "session_id"],
            ["modeling_sessions.workspace_id", "modeling_sessions.id"],
            name="fk_change_event_session",
        ),
        CheckConstraint(
            "actor_kind IN ('human', 'agent', 'import')",
            name="ck_change_event_actor_kind",
        ),
        CheckConstraint(
            "subject IN ('proposal', 'draft', 'version')",
            name="ck_change_event_subject",
        ),
        CheckConstraint(
            "(subject = 'proposal' AND action IN ('created','revised','superseded','accepted','rejected','restored','back_to_pending'))"
            " OR (subject = 'draft' AND action IN ('added','updated','removed'))"
            " OR (subject = 'version' AND action = 'published')",
            name="ck_change_event_action",
        ),
        CheckConstraint(
            "(subject = 'version' AND target_kind IS NULL AND target_id IS NULL AND version_id IS NOT NULL)"
            " OR (subject IN ('proposal', 'draft') AND target_kind IS NOT NULL AND target_id IS NOT NULL)",
            name="ck_change_event_target",
        ),
        Index(
            "ix_change_events_session_target_at",
            "workspace_id",
            "session_id",
            "target_id",
            "at",
            "seq",
        ),
        Index("ix_change_events_session_at", "workspace_id", "session_id", "at", "seq"),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    workspace_id: Mapped[str] = mapped_column(ForeignKey("workspaces.id"), nullable=False, index=True)
    session_id: Mapped[str] = mapped_column(String(36), nullable=False, index=True)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, nullable=False)
    seq: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    actor_id: Mapped[str] = mapped_column(ForeignKey("users.id"), nullable=False)
    actor_kind: Mapped[str] = mapped_column(String(16), nullable=False)
    run_token: Mapped[str | None] = mapped_column(String(128), nullable=True)
    subject: Mapped[str] = mapped_column(String(16), nullable=False)
    action: Mapped[str] = mapped_column(String(24), nullable=False)
    target_kind: Mapped[str | None] = mapped_column(String(24), nullable=True)
    target_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    proposal_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    batch_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    version_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    before: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    after: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    cause_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    atomic_group_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    undone_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class ChangeLogCutoffRecord(Base):
    """Persisted undo cutoff boundaries (global upgrade and per-session merge-resolve, MM-15)."""

    __tablename__ = "change_log_cutoffs"

    name: Mapped[str] = mapped_column(String(64), primary_key=True)
    cutoff_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    cutoff_seq: Mapped[int | None] = mapped_column(Integer, nullable=True)
