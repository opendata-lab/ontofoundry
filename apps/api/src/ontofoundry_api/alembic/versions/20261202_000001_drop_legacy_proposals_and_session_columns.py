"""Drop legacy proposal tables, run/selection session columns, and import batch FK (MM-15).

Revision ID: 20261202_000001
Revises: 20261201_000001
"""

import sqlalchemy as sa
from alembic import op

revision = "20261202_000001"
down_revision = "20261201_000001"
branch_labels = None
depends_on = None

LEGACY_SESSION_COLUMNS = (
    "human_batch_id",
    "published_revision",
    "run_manifest_json",
    "candidates_json",
    "material_ids",
    "table_scope",
    "linked_tables",
    "mode",
    "task_status",
    "task_detail",
    "dataagent_task_id",
    "dataagent_task_mode",
    "dataagent_run_token",
    "uploaded_material_ids",
    "last_result_task_id",
    "result_state",
    "result_warnings",
    "result_claimed_at",
)

LEGACY_TABLES_DROP_ORDER = (
    "session_material_imports",
    "proposal_decision_items",
    "proposal_decision_requests",
    "proposal_item_dependencies",
    "proposal_items",
    "proposal_batches",
    "element_save_requests",
)


def _assert_no_pending_proposal_batches(bind) -> None:
    inspector = sa.inspect(bind)
    existing = set(inspector.get_table_names())
    if "proposal_items" not in existing or "modeling_sessions" not in existing:
        return
    rows = bind.execute(
        sa.text(
            """
            SELECT w.name AS workspace_name, ms.id AS session_id, ms.title AS session_title,
                   u.username AS creator, COUNT(DISTINCT pi.batch_id) AS batch_count,
                   COUNT(*) AS pending_count
            FROM proposal_items pi
            JOIN modeling_sessions ms
              ON ms.workspace_id = pi.workspace_id AND ms.id = pi.session_id
            LEFT JOIN workspaces w ON w.id = pi.workspace_id
            LEFT JOIN users u ON u.id = ms.created_by
            WHERE pi.status = 'pending'
              AND ms.abandoned_at IS NULL
            GROUP BY w.name, ms.id, ms.title, u.username
            ORDER BY w.name, ms.title, ms.id
            """
        )
    ).mappings().all()
    if not rows:
        return
    batch_count = sum(int(row["batch_count"]) for row in rows)
    item_count = sum(int(row["pending_count"]) for row in rows)
    lines = [
        f"  - 空间「{row['workspace_name'] or '?'}」会话「{row['session_title'] or '?'}」"
        f"（创建人 {row['creator'] or '?'}，{row['pending_count']} 条待审，会话 id {row['session_id']}）"
        for row in rows[:20]
    ]
    if len(rows) > 20:
        lines.append(f"  - 另有 {len(rows) - 20} 个会话未列出")
    raise RuntimeError(
        f"存在 {batch_count} 个待审提案批次（共 {item_count} 条待审提案），已拒绝升级。"
        "新版本不再有提案审批，升级会删除所有提案。涉及的会话：\n"
        + "\n".join(lines)
        + "\n处理方式二选一，之后重新执行升级：\n"
        "  1. 需要保留的：用旧版本打开这些会话，接受或拒绝全部待审提案，并发布已接受的修改；\n"
        "  2. 都不需要的：在数据库执行 "
        "UPDATE proposal_items SET status = 'rejected' WHERE status = 'pending'。"
    )


def _drop_import_batch_fk(bind) -> None:
    inspector = sa.inspect(bind)
    if "ontology_imports" not in inspector.get_table_names():
        return
    fks = [
        fk
        for fk in inspector.get_foreign_keys("ontology_imports")
        if fk.get("referred_table") == "proposal_batches"
    ]
    if not fks:
        return
    if bind.dialect.name == "sqlite":
        naming = {"fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s"}
        with op.batch_alter_table("ontology_imports", naming_convention=naming) as batch:
            for fk in fks:
                name = fk["name"] or "fk_ontology_imports_batch_id_proposal_batches"
                batch.drop_constraint(name, type_="foreignkey")
    else:
        for fk in fks:
            if fk["name"]:
                op.drop_constraint(fk["name"], "ontology_imports", type_="foreignkey")


def upgrade() -> None:
    bind = op.get_bind()
    _assert_no_pending_proposal_batches(bind)
    _drop_import_batch_fk(bind)

    for table in LEGACY_TABLES_DROP_ORDER:
        op.drop_table(table)

    existing_cols = {c["name"] for c in sa.inspect(bind).get_columns("modeling_sessions")}
    for column in LEGACY_SESSION_COLUMNS:
        if column in existing_cols:
            op.drop_column("modeling_sessions", column)


def downgrade() -> None:
    bind = op.get_bind()

    op.add_column("modeling_sessions", sa.Column("human_batch_id", sa.String(36), nullable=True))
    op.add_column("modeling_sessions", sa.Column("published_revision", sa.Integer(), nullable=True))
    op.add_column("modeling_sessions", sa.Column("run_manifest_json", sa.JSON(), nullable=True))
    op.add_column(
        "modeling_sessions",
        sa.Column("candidates_json", sa.JSON(), nullable=False, server_default="[]"),
    )
    op.add_column(
        "modeling_sessions",
        sa.Column("material_ids", sa.JSON(), nullable=False, server_default="[]"),
    )
    op.add_column(
        "modeling_sessions",
        sa.Column("table_scope", sa.String(16), nullable=False, server_default="all"),
    )
    op.add_column(
        "modeling_sessions",
        sa.Column("linked_tables", sa.JSON(), nullable=False, server_default="[]"),
    )
    op.add_column(
        "modeling_sessions",
        sa.Column("mode", sa.String(8), nullable=False, server_default="model"),
    )
    op.add_column(
        "modeling_sessions",
        sa.Column("task_status", sa.String(24), nullable=False, server_default="idle"),
    )
    op.add_column(
        "modeling_sessions",
        sa.Column("task_detail", sa.Text(), nullable=False, server_default=""),
    )
    op.add_column(
        "modeling_sessions", sa.Column("dataagent_task_id", sa.String(64), nullable=True)
    )
    op.add_column(
        "modeling_sessions",
        sa.Column("dataagent_task_mode", sa.String(8), nullable=False, server_default=""),
    )
    op.add_column(
        "modeling_sessions", sa.Column("dataagent_run_token", sa.String(32), nullable=True)
    )
    op.add_column(
        "modeling_sessions",
        sa.Column("uploaded_material_ids", sa.JSON(), nullable=False, server_default="[]"),
    )
    op.add_column(
        "modeling_sessions", sa.Column("last_result_task_id", sa.String(64), nullable=True)
    )
    op.add_column(
        "modeling_sessions",
        sa.Column("result_state", sa.String(20), nullable=False, server_default=""),
    )
    op.add_column(
        "modeling_sessions",
        sa.Column("result_warnings", sa.JSON(), nullable=False, server_default="[]"),
    )
    op.add_column(
        "modeling_sessions",
        sa.Column("result_claimed_at", sa.DateTime(timezone=True), nullable=True),
    )

    op.create_table(
        "element_save_requests",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("workspace_id", sa.String(36), nullable=False),
        sa.Column("session_id", sa.String(36), nullable=False),
        sa.Column("idempotency_key", sa.String(64), nullable=False),
        sa.Column("request_sha256", sa.String(64), nullable=False),
        sa.Column("response_json", sa.JSON(), nullable=False),
        sa.Column("actor_id", sa.String(36), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint(
            "workspace_id", "session_id", "idempotency_key", name="uq_element_save_key"
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "session_id"],
            ["modeling_sessions.workspace_id", "modeling_sessions.id"],
            name="fk_element_save_session",
        ),
    )

    op.create_table(
        "proposal_batches",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("workspace_id", sa.String(36), sa.ForeignKey("workspaces.id"), nullable=False),
        sa.Column("session_id", sa.String(36), nullable=False),
        sa.Column("dataagent_task_id", sa.String(64), nullable=True),
        sa.Column("run_token", sa.String(128), nullable=False),
        sa.Column("schema_version", sa.String(64), nullable=False),
        sa.Column("base_version_id", sa.String(36), nullable=True),
        sa.Column("base_version_sha256", sa.String(64), nullable=False),
        sa.Column("source_session_revision", sa.Integer(), nullable=False),
        sa.Column("source_draft_sha256", sa.String(64), nullable=False),
        sa.Column("material_manifest_json", sa.JSON(), nullable=True),
        sa.Column("producer_json", sa.JSON(), nullable=True),
        sa.Column("result_sha256", sa.String(64), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("error_json", sa.JSON(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint("workspace_id", "session_id", "run_token", name="uq_batch_run"),
        sa.UniqueConstraint(
            "workspace_id", "session_id", "result_sha256", name="uq_batch_result"
        ),
        sa.UniqueConstraint("workspace_id", "session_id", "id", name="uq_batch_scope"),
        sa.ForeignKeyConstraint(
            ["workspace_id", "session_id"],
            ["modeling_sessions.workspace_id", "modeling_sessions.id"],
            name="fk_batch_session",
        ),
    )
    op.create_index("ix_proposal_batches_session", "proposal_batches", ["session_id"])

    op.create_table(
        "proposal_items",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("batch_id", sa.String(36), nullable=False),
        sa.Column("workspace_id", sa.String(36), nullable=False),
        sa.Column("session_id", sa.String(36), nullable=False),
        sa.Column("ordinal", sa.Integer(), nullable=False),
        sa.Column("client_ref", sa.String(80), nullable=True),
        sa.Column("atomic_group_id", sa.String(36), nullable=True),
        sa.Column("fingerprint", sa.String(64), nullable=False),
        sa.Column("operation", sa.String(8), nullable=False),
        sa.Column("target_kind", sa.String(24), nullable=False),
        sa.Column("target_id", sa.String(36), nullable=False),
        sa.Column("expected_instance_revision", sa.Integer(), nullable=True),
        sa.Column("accepted_instance_revision", sa.Integer(), nullable=True),
        sa.Column("expected_target_hash", sa.String(64), nullable=True),
        sa.Column("before_json", sa.JSON(), nullable=True),
        sa.Column("after_json", sa.JSON(), nullable=True),
        sa.Column("field_changes_json", sa.JSON(), nullable=True),
        sa.Column("evidence_json", sa.JSON(), nullable=True),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("status_reason", sa.Text(), nullable=True),
        sa.Column("status", sa.String(16), nullable=False, server_default="pending"),
        sa.Column("decided_by", sa.String(36), sa.ForeignKey("users.id"), nullable=True),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("accepted_revision", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint("batch_id", "ordinal", name="uq_item_ordinal"),
        sa.UniqueConstraint("batch_id", "fingerprint", name="uq_item_fingerprint"),
        sa.UniqueConstraint(
            "workspace_id", "session_id", "batch_id", "id", name="uq_item_scope"
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "session_id", "batch_id"],
            [
                "proposal_batches.workspace_id",
                "proposal_batches.session_id",
                "proposal_batches.id",
            ],
            name="fk_item_batch",
        ),
    )
    op.create_index("ix_proposal_items_batch", "proposal_items", ["batch_id"])
    op.create_index("ix_proposal_items_target", "proposal_items", ["target_id"])

    op.create_table(
        "proposal_item_dependencies",
        sa.Column("workspace_id", sa.String(36), nullable=False),
        sa.Column("session_id", sa.String(36), nullable=False),
        sa.Column("batch_id", sa.String(36), nullable=False),
        sa.Column("item_id", sa.String(36), nullable=False),
        sa.Column("depends_on_item_id", sa.String(36), nullable=False),
        sa.PrimaryKeyConstraint("item_id", "depends_on_item_id"),
        sa.ForeignKeyConstraint(
            ["workspace_id", "session_id", "batch_id", "item_id"],
            [
                "proposal_items.workspace_id",
                "proposal_items.session_id",
                "proposal_items.batch_id",
                "proposal_items.id",
            ],
            name="fk_dependency_item",
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "session_id", "batch_id", "depends_on_item_id"],
            [
                "proposal_items.workspace_id",
                "proposal_items.session_id",
                "proposal_items.batch_id",
                "proposal_items.id",
            ],
            name="fk_dependency_target",
        ),
        sa.CheckConstraint("item_id <> depends_on_item_id", name="ck_dependency_not_self"),
    )

    op.create_table(
        "proposal_decision_requests",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("workspace_id", sa.String(36), nullable=False),
        sa.Column("session_id", sa.String(36), nullable=False),
        sa.Column("idempotency_key", sa.String(64), nullable=False),
        sa.Column("request_sha256", sa.String(64), nullable=False),
        sa.Column("expected_session_revision", sa.Integer(), nullable=False),
        sa.Column("result_session_revision", sa.Integer(), nullable=False),
        sa.Column("response_json", sa.JSON(), nullable=False),
        sa.Column("actor_id", sa.String(36), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint(
            "workspace_id", "session_id", "idempotency_key", name="uq_decision_idempotency"
        ),
        sa.UniqueConstraint("workspace_id", "session_id", "id", name="uq_decision_scope"),
        sa.ForeignKeyConstraint(
            ["workspace_id", "session_id"],
            ["modeling_sessions.workspace_id", "modeling_sessions.id"],
            name="fk_decision_session",
        ),
    )

    op.create_table(
        "proposal_decision_items",
        sa.Column("workspace_id", sa.String(36), nullable=False),
        sa.Column("session_id", sa.String(36), nullable=False),
        sa.Column("request_id", sa.String(36), nullable=False),
        sa.Column("batch_id", sa.String(36), nullable=False),
        sa.Column("item_id", sa.String(36), nullable=False),
        sa.Column("decision", sa.String(8), nullable=False),
        sa.PrimaryKeyConstraint("request_id", "item_id"),
        sa.ForeignKeyConstraint(
            ["workspace_id", "session_id", "request_id"],
            [
                "proposal_decision_requests.workspace_id",
                "proposal_decision_requests.session_id",
                "proposal_decision_requests.id",
            ],
            name="fk_decision_item_request",
        ),
        sa.ForeignKeyConstraint(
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

    op.create_table(
        "session_material_imports",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column(
            "session_id",
            sa.String(36),
            sa.ForeignKey("modeling_sessions.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("material_sha256", sa.String(64), nullable=False),
        sa.Column("report_json", sa.JSON(), nullable=False),
        sa.Column(
            "batch_id",
            sa.String(36),
            sa.ForeignKey("proposal_batches.id", ondelete="SET NULL"),
        ),
        sa.UniqueConstraint(
            "session_id", "material_sha256", name="uq_session_material_import"
        ),
    )

    # Drop orphaned historical batch_id references before restoring the FK.
    op.execute(sa.text("UPDATE ontology_imports SET batch_id = NULL WHERE batch_id IS NOT NULL"))

    if bind.dialect.name == "sqlite":
        with op.batch_alter_table("ontology_imports") as batch:
            batch.create_foreign_key(
                "ontology_imports_batch_id_fkey",
                "proposal_batches",
                ["batch_id"],
                ["id"],
            )
    else:
        op.create_foreign_key(
            "ontology_imports_batch_id_fkey",
            "ontology_imports",
            "proposal_batches",
            ["batch_id"],
            ["id"],
        )
